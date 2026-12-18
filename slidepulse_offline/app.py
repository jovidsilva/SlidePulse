import asyncio
import base64
import csv
import io
import json
import math
import random
import re
import socket
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ollama
import qrcode
from docling.datamodel.base_models import DocumentStream, InputFormat
from docling.datamodel.pipeline_options import (
    PdfPipelineOptions,
    PictureDescriptionApiOptions,
)
from docling.document_converter import DocumentConverter, PdfFormatOption
from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None

BASE_DIR = Path(__file__).parent.resolve()
STATIC_DIR = BASE_DIR / "static"
DOCLING_MODELS_DIR = (BASE_DIR / "docling_models").resolve()

PORT = 8000
LOCAL_HOSTS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
TIGHT_TIMER_MAX_SECONDS = 12
MIN_ANSWER_DELAY_SECONDS = 0.40

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/v1/chat/completions"
PREFERRED_LLM_MODELS = ["granite4.1:3b", "granite4:3b", "ibm/granite4:3b", "granite4:tiny-h"]
PREFERRED_VISION_MODELS = ["granite3.2-vision:2b", "granite3.2-vision"]
VISION_KEYWORDS = ("vision", "gemma4", "llava", "vl", "minicpm-v")

app = FastAPI(
    title="SlidePulse Offline (Docling + Granite)",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


# ---------------------------------------------------------------------------
# 1. Pydantic Schemas
# ---------------------------------------------------------------------------
class QuizQuestion(BaseModel):
    question: str = Field(min_length=5)
    options: List[str] = Field(min_length=4, max_length=4)
    correct_index: int = Field(ge=0, le=3)
    duration: int = Field(default=20, ge=5, le=120)
    marks: int = Field(default=100, ge=1, le=10000)
    slide_number: Optional[int] = Field(default=None)
    source_hint: str = Field(default="")


class QuizDeck(BaseModel):
    title: str = Field(default="Interactive Slide Quiz")
    speed_multiplier: float = Field(default=2.0, ge=1.0, le=5.0)
    projector_only: bool = Field(default=False)
    shuffle_options: bool = Field(default=False)
    tab_detection: bool = Field(default=False)
    tight_timer: bool = Field(default=False)
    questions: List[QuizQuestion]


# ---------------------------------------------------------------------------
# 2. Local Ollama Model Auto-Detection
# ---------------------------------------------------------------------------
def list_installed_ollama_models() -> List[str]:
    try:
        resp = ollama.list()
        raw_models = getattr(resp, "models", None)
        if raw_models is None and isinstance(resp, dict):
            raw_models = resp.get("models", [])
        names: List[str] = []
        for m in raw_models or []:
            name = (
                getattr(m, "model", None)
                or (m.get("model") if isinstance(m, dict) else None)
                or (m.get("name") if isinstance(m, dict) else None)
            )
            if name:
                names.append(str(name))
        return names
    except Exception:
        return []


def is_vision_model_name(name: str) -> bool:
    low = name.lower()
    return any(k in low for k in VISION_KEYWORDS)


def resolve_local_model(requested: str, vision: bool = False) -> str:
    installed = list_installed_ollama_models()
    if not installed:
        return "" if vision else requested.strip()

    req = requested.strip()

    if vision:
        if req in installed and is_vision_model_name(req):
            return req
        for pref in PREFERRED_VISION_MODELS:
            for inst in installed:
                if inst == pref or inst.startswith(pref.split(":")[0]):
                    return inst
        for inst in installed:
            if is_vision_model_name(inst):
                return inst
        return ""

    if req in installed and not is_vision_model_name(req):
        return req
    if f"{req}:latest" in installed and not is_vision_model_name(req):
        return f"{req}:latest"

    for pref in PREFERRED_LLM_MODELS:
        for inst in installed:
            if inst == pref or inst.startswith(pref.split(":")[0]):
                return inst

    for inst in installed:
        low = inst.lower()
        if "embed" in low or "docling" in low or is_vision_model_name(inst):
            continue
        return inst

    return installed[0]


# ---------------------------------------------------------------------------
# 3. Direct CSV Quiz Parser
# ---------------------------------------------------------------------------
def clean_option_text(text: str) -> str:
    return re.sub(r"^[A-Da-d][\.\)\:\-]\s+", "", text.strip())


def _pick_field(row: Dict[str, str], candidates: Tuple[str, ...]) -> str:
    for key in candidates:
        if key in row and row[key] is not None and str(row[key]).strip() != "":
            return str(row[key]).strip()
    return ""


def parse_quiz_csv(
    filename: str,
    raw_bytes: bytes,
    default_duration: int,
    default_marks: int,
) -> Tuple[str, List[QuizQuestion]]:
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        raise ValueError("The uploaded CSV file is empty.")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV file must include a header row.")

    normalized_rows: List[Dict[str, str]] = []
    for raw_row in reader:
        norm = {
            re.sub(r"[^a-z0-9]+", "_", k.strip().lower()).strip("_"): (v or "").strip()
            for k, v in raw_row.items()
            if k is not None
        }
        if any(norm.values()):
            normalized_rows.append(norm)

    if not normalized_rows:
        raise ValueError("No question rows were found in the CSV file.")

    ans_candidates = ("correct_ans", "correct_answer", "correct", "answer", "ans")
    raw_answers = [_pick_field(r, ans_candidates) for r in normalized_rows]
    zero_indexed = any(a == "0" for a in raw_answers)

    questions: List[QuizQuestion] = []
    for row_num, row in enumerate(normalized_rows, start=2):
        q_text = _pick_field(row, ("question", "q", "prompt", "question_text"))
        if len(q_text) < 5:
            raise ValueError(f"Row {row_num}: 'question' is missing or shorter than 5 characters.")

        opt_a = clean_option_text(_pick_field(row, ("option_a", "option_1", "option1", "opt_a", "opt1", "a")))
        opt_b = clean_option_text(_pick_field(row, ("option_b", "option_2", "option2", "opt_b", "opt2", "b")))
        opt_c = clean_option_text(_pick_field(row, ("option_c", "option_3", "option3", "opt_c", "opt3", "c")))
        opt_d = clean_option_text(_pick_field(row, ("option_d", "option_4", "option4", "opt_d", "opt4", "d")))
        options = [opt_a, opt_b, opt_c, opt_d]
        if any(not o for o in options):
            raise ValueError(f"Row {row_num}: All 4 options (option_a, option_b, option_c, option_d) are required.")

        raw_ans = _pick_field(row, ans_candidates)
        if not raw_ans:
            raise ValueError(f"Row {row_num}: Missing 'correct_ans' column value.")

        ans_clean = raw_ans.strip()
        ans_upper = ans_clean.upper()
        letter_map = {"A": 0, "B": 1, "C": 2, "D": 3}

        if ans_upper in letter_map:
            correct_idx = letter_map[ans_upper]
        elif ans_clean.isdigit():
            num = int(ans_clean)
            if zero_indexed and 0 <= num <= 3:
                correct_idx = num
            elif 1 <= num <= 4:
                correct_idx = num - 1
            elif 0 <= num <= 3:
                correct_idx = num
            else:
                raise ValueError(f"Row {row_num}: Invalid numeric answer '{raw_ans}'. Use A-D or 1-4.")
        else:
            cleaned_target = clean_option_text(ans_clean).lower()
            matches = [i for i, opt in enumerate(options) if opt.lower() == cleaned_target]
            if not matches:
                raise ValueError(
                    f"Row {row_num}: 'correct_ans' ('{raw_ans}') did not match A-D or any of the 4 options."
                )
            correct_idx = matches[0]

        marks_str = _pick_field(row, ("marks", "points", "score"))
        dur_str = _pick_field(row, ("duration", "seconds", "time"))
        hint_str = _pick_field(row, ("source_hint", "hint", "explanation", "note"))

        marks_val = max(1, min(int(marks_str), 10000)) if marks_str.isdigit() else default_marks
        dur_val = max(5, min(int(dur_str), 120)) if dur_str.isdigit() else default_duration

        questions.append(
            QuizQuestion(
                question=q_text,
                options=options,
                correct_index=correct_idx,
                duration=dur_val,
                marks=marks_val,
                slide_number=None,
                source_hint=hint_str,
            )
        )

    deck_title = Path(filename).stem.replace("_", " ").replace("-", " ").strip() or "CSV Quiz"
    return deck_title, questions


# ---------------------------------------------------------------------------
# 4. Fast Text Parser + Offline IBM Docling Converter
# ---------------------------------------------------------------------------
_converters: Dict[tuple, DocumentConverter] = {}


def extract_deck_title(markdown_text: str, filename: str) -> str:
    for line in markdown_text.splitlines():
        cleaned = line.strip().lstrip("#").strip("* ").strip()
        if not cleaned or cleaned.lower().startswith("slide ") or cleaned.startswith("<!--"):
            continue
        if len(cleaned) >= 4:
            return cleaned[:120]
    return Path(filename).stem.replace("_", " ").replace("-", " ").strip() or "Interactive Slide Quiz"


def parse_slides_fast_pdf(filename: str, raw_bytes: bytes) -> Tuple[str, str, int]:
    t_start = time.time()
    pdf = pdfium.PdfDocument(raw_bytes)
    total_pages = len(pdf)
    page_chunks: List[str] = []

    for idx in range(total_pages):
        page_no = idx + 1
        textpage = pdf[idx].get_textpage()
        raw_text = textpage.get_text_range() or ""
        cleaned_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        if cleaned_lines:
            page_chunks.append(f"## Slide {page_no}\n" + "\n".join(cleaned_lines))

    markdown_text = "\n\n".join(page_chunks)
    deck_title = extract_deck_title(markdown_text, filename)
    print(f"[FastPDF] Extracted text from {total_pages} slides in {time.time() - t_start:.2f}s.", flush=True)
    return deck_title, markdown_text, total_pages


def get_docling_converter(
    enable_ocr: bool,
    describe_images: bool,
    vision_model: str,
) -> DocumentConverter:
    resolved_vision = resolve_local_model(vision_model, vision=True) if describe_images else ""
    effective_describe = bool(describe_images and resolved_vision)

    key = (enable_ocr, effective_describe, resolved_vision)
    if key in _converters:
        return _converters[key]

    pdf_kwargs: dict = {
        "do_ocr": enable_ocr,
        "do_table_structure": True,
        "generate_page_images": False,
    }

    if DOCLING_MODELS_DIR.exists():
        pdf_kwargs["artifacts_path"] = str(DOCLING_MODELS_DIR)

    if effective_describe:
        pic_opts = PictureDescriptionApiOptions(
            url=OLLAMA_CHAT_URL,
            params={
                "model": resolved_vision,
                "seed": 1,
                "max_tokens": 160,
            },
            prompt=(
                "Describe this slide diagram, chart, or figure accurately in 2 sentences. "
                "Include visible labels, numbers, or trends useful for a student quiz."
            ),
            timeout=60,
        )
        pic_opts.picture_area_threshold = 0.04
        pdf_kwargs["do_picture_description"] = True
        pdf_kwargs["picture_description_options"] = pic_opts
        pdf_kwargs["enable_remote_services"] = True

    print(
        f"[Docling] Initializing converter (ocr={enable_ocr}, vision={resolved_vision or 'off'})...",
        flush=True,
    )
    pdf_options = PdfPipelineOptions(**pdf_kwargs)
    conv = DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options)}
    )
    _converters[key] = conv
    return conv


def parse_slides_with_docling(
    filename: str,
    raw_bytes: bytes,
    deep_docling: bool,
    enable_ocr: bool,
    describe_images: bool,
    vision_model: str,
) -> Tuple[str, str, int]:
    lower = filename.lower()
    if not (lower.endswith(".pdf") or lower.endswith(".pptx")):
        raise ValueError("Only .pdf, .pptx, and .csv files are supported.")

    use_fast = (
        lower.endswith(".pdf")
        and pdfium is not None
        and not deep_docling
        and not enable_ocr
        and not describe_images
    )
    if use_fast:
        return parse_slides_fast_pdf(filename, raw_bytes)

    t_start = time.time()
    converter = get_docling_converter(enable_ocr, describe_images, vision_model)
    print(f"[Docling] Converting '{filename}' ({len(raw_bytes) / 1024:.1f} KB)...", flush=True)

    stream = DocumentStream(name=filename, stream=io.BytesIO(raw_bytes))
    result = converter.convert(stream)
    print(f"[Docling] Conversion finished in {time.time() - t_start:.1f}s.", flush=True)

    pages = getattr(result.document, "pages", None)
    total_pages = len(pages) if pages else 0

    page_chunks: List[str] = []
    if pages:
        for page_no in sorted(pages.keys()):
            try:
                chunk = result.document.export_to_markdown(
                    page_no=page_no,
                    image_mode="placeholder",
                    include_annotations=True,
                )
            except TypeError:
                chunk = ""
            if chunk.strip():
                page_chunks.append(f"## Slide {page_no}\n{chunk.strip()}")

    if page_chunks:
        markdown_text = "\n\n".join(page_chunks)
    else:
        try:
            markdown_text = result.document.export_to_markdown(
                image_mode="placeholder",
                include_annotations=True,
            )
        except TypeError:
            markdown_text = result.document.export_to_markdown()

    deck_title = extract_deck_title(markdown_text, filename)
    return deck_title, markdown_text, total_pages


# ---------------------------------------------------------------------------
# 5. Local Granite Question Generator
# ---------------------------------------------------------------------------
def generate_questions_with_granite(
    markdown_content: str,
    count: int,
    llm_model: str,
    duration: int,
    default_marks: int,
    total_slides: int,
) -> Tuple[str, List[QuizQuestion]]:
    installed = list_installed_ollama_models()
    if not installed:
        raise RuntimeError(
            "Ollama is not running or has no models installed. "
            "Start Ollama ('ollama serve') and verify with 'ollama list'."
        )

    active_model = resolve_local_model(llm_model, vision=False)
    excerpt = markdown_content[:12000].strip()
    if not excerpt:
        raise ValueError(
            "No text was extracted. If this is a scanned PDF, check 'Deep Docling Parser' + 'Enable OCR' and try again."
        )

    slide_rule = (
        f"5. Set slide_number to the matching integer slide number (1 to {total_slides}).\n"
        if total_slides > 0
        else "5. Set slide_number to null.\n"
    )

    prompt = (
        f"You are a classroom teaching assistant. Create exactly {count} multiple-choice "
        f"quiz questions based ONLY on the slide content below.\n\n"
        f"Rules:\n"
        f"1. Use ONLY facts explicitly stated in the provided slides. Do not invent outside facts.\n"
        f"2. Each question must have 4 concise, distinct options (without 'A.' or 'B.' prefixes) and 1 clearly correct answer (correct_index 0..3).\n"
        f"3. Order questions sequentially across the slides.\n"
        f"4. Set duration to {duration} and marks to {default_marks}.\n"
        f"{slide_rule}"
        f"6. Put a brief slide/section citation in source_hint (e.g. 'Slide 3 - Linear Regression').\n\n"
        f"SLIDE CONTENT:\n{excerpt}"
    )

    class GeneratedQuestions(BaseModel):
        questions: List[QuizQuestion]

    t_start = time.time()
    print(f"[Ollama] Generating {count} questions with '{active_model}'...", flush=True)
    response = ollama.chat(
        model=active_model,
        messages=[{"role": "user", "content": prompt}],
        format=GeneratedQuestions.model_json_schema(),
        options={"temperature": 0, "num_ctx": 4096},
        keep_alive="5m",
    )
    print(f"[Ollama] Quiz JSON generated in {time.time() - t_start:.1f}s.", flush=True)

    parsed = GeneratedQuestions.model_validate_json(response.message.content)
    questions = parsed.questions[:count]
    if not questions:
        raise RuntimeError(f"Model '{active_model}' returned 0 questions. Try clicking Generate again.")

    for idx, q in enumerate(questions):
        q.duration = duration
        q.marks = default_marks
        q.options = [clean_option_text(o) or f"Option {i + 1}" for i, o in enumerate(q.options)]
        if total_slides > 0 and (q.slide_number is None or q.slide_number < 1 or q.slide_number > total_slides):
            q.slide_number = min(idx + 1, total_slides)

    return active_model, questions


# ---------------------------------------------------------------------------
# 6. Live Quiz State & WebSocket Helpers
# ---------------------------------------------------------------------------
class QuizState:
    def __init__(self):
        self.deck_title: str = "Interactive Slide Quiz"
        self.speed_multiplier: float = 2.0
        self.projector_only: bool = False
        self.shuffle_options: bool = False
        self.tab_detection: bool = False
        self.tight_timer: bool = False
        self.questions: List[QuizQuestion] = []
        self.current_idx: int = -1
        self.phase: str = "lobby"
        self.question_started_at: float = 0.0
        self.end_time: float = 0.0
        self.votes: List[int] = [0, 0, 0, 0]
        self.timer_task: Optional[asyncio.Task] = None
        self.hosts: set[WebSocket] = set()
        self.players: Dict[WebSocket, dict] = {}

    def effective_duration(self, q: QuizQuestion) -> int:
        return min(q.duration, TIGHT_TIMER_MAX_SECONDS) if self.tight_timer else q.duration

    def build_student_question_payload(self, player: dict, idx: int, remaining: Optional[int] = None) -> dict:
        q = self.questions[idx]
        eff_dur = self.effective_duration(q)
        disp_dur = remaining if remaining is not None else eff_dur

        if self.projector_only:
            perm = [0, 1, 2, 3]
            s_question = "Look at the projector screen for the question"
            s_options = ["Option A", "Option B", "Option C", "Option D"]
        elif self.shuffle_options:
            perm = random.sample([0, 1, 2, 3], 4)
            s_question = q.question
            s_options = [q.options[i] for i in perm]
        else:
            perm = [0, 1, 2, 3]
            s_question = q.question
            s_options = q.options

        player["option_perm"] = perm
        return {
            "type": "question",
            "index": idx,
            "total": len(self.questions),
            "question": s_question,
            "options": s_options,
            "duration": disp_dur,
            "marks": q.marks,
            "max_multiplier": self.speed_multiplier,
            "projector_only": self.projector_only,
            "tab_detection": self.tab_detection,
        }

    def ranked_players(self) -> list[tuple[WebSocket, dict]]:
        return sorted(
            self.players.items(),
            key=lambda item: (-item[1]["score"], -item[1]["correct_total"], item[1]["name"].lower()),
        )

    def leaderboard(self, limit: int = 10) -> list[dict]:
        return [
            {
                "rank": i + 1,
                "name": p["name"],
                "score": p["score"],
                "delta": p["last_points"],
                "multiplier": p["last_multiplier"],
                "correct_total": p["correct_total"],
                "tab_switches": p["tab_switches"],
            }
            for i, (_, p) in enumerate(self.ranked_players()[:limit])
        ]

    def reset_session(self):
        if self.timer_task:
            self.timer_task.cancel()
        self.current_idx = -1
        self.phase = "lobby"
        self.votes = [0, 0, 0, 0]
        for p in self.players.values():
            p.update(
                score=0,
                answered=False,
                last_choice=None,
                last_points=0,
                last_multiplier=1.0,
                correct_total=0,
                tab_switches=0,
                option_perm=[0, 1, 2, 3],
            )


state = QuizState()


def get_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def make_qr_data_url(url: str) -> str:
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def send_safe(ws: WebSocket, payload: dict):
    try:
        await ws.send_json(payload)
    except Exception:
        pass


async def broadcast_hosts(payload: dict):
    await asyncio.gather(*(send_safe(ws, payload) for ws in list(state.hosts)))


async def broadcast_students(payload: dict):
    await asyncio.gather(*(send_safe(ws, payload) for ws in list(state.players.keys())))


async def send_lobby_update():
    names = [p["name"] for p in state.players.values()]
    await broadcast_hosts(
        {
            "type": "lobby",
            "title": state.deck_title,
            "count": len(state.players),
            "names": names,
            "leaderboard": state.leaderboard(),
            "security": {
                "projector_only": state.projector_only,
                "shuffle_options": state.shuffle_options and not state.projector_only,
                "tab_detection": state.tab_detection,
                "tight_timer": state.tight_timer,
            },
        }
    )


async def reveal_current_question():
    if state.phase != "question":
        return
    state.phase = "reveal"
    q = state.questions[state.current_idx]
    board = state.leaderboard(limit=10)
    is_last = (state.current_idx + 1) >= len(state.questions)

    await broadcast_hosts(
        {
            "type": "timeout",
            "correct_index": q.correct_index,
            "source_hint": q.source_hint,
            "votes": state.votes,
            "leaderboard": board,
            "is_last": is_last,
        }
    )

    for rank, (ws, p) in enumerate(state.ranked_players(), start=1):
        perm = p.get("option_perm", [0, 1, 2, 3])
        display_correct_idx = perm.index(q.correct_index) if q.correct_index in perm else q.correct_index
        display_choice = (
            perm.index(p["last_choice"])
            if (p["last_choice"] is not None and p["last_choice"] in perm)
            else p["last_choice"]
        )
        await send_safe(
            ws,
            {
                "type": "timeout",
                "correct_index": display_correct_idx,
                "correct_text": q.options[q.correct_index],
                "your_choice": display_choice,
                "base_marks": q.marks,
                "points_earned": p["last_points"],
                "speed_multiplier": p["last_multiplier"],
                "total_score": p["score"],
                "rank": rank,
                "is_last": is_last,
                "tab_switches": p["tab_switches"],
            },
        )


async def finish_quiz():
    state.phase = "finished"
    total_q = len(state.questions)
    ranked = state.ranked_players()
    total_players = len(ranked)

    await broadcast_hosts(
        {
            "type": "finished",
            "title": state.deck_title,
            "leaderboard": state.leaderboard(limit=50),
            "total_questions": total_q,
            "total_players": total_players,
            "tab_detection": state.tab_detection,
        }
    )

    for rank, (ws, p) in enumerate(ranked, start=1):
        await send_safe(
            ws,
            {
                "type": "finished",
                "title": state.deck_title,
                "name": p["name"],
                "total_score": p["score"],
                "rank": rank,
                "total_players": total_players,
                "correct_total": p["correct_total"],
                "total_questions": total_q,
            },
        )


async def run_timer(expected_idx: int, duration: int):
    await asyncio.sleep(duration)
    if state.current_idx == expected_idx and state.phase == "question":
        await reveal_current_question()


# ---------------------------------------------------------------------------
# 7. Host Access Guard & HTTP Endpoints
# ---------------------------------------------------------------------------
def is_localhost(client) -> bool:
    return bool(client and client.host in LOCAL_HOSTS)


def require_host(request: Request):
    if not is_localhost(request.client):
        raise HTTPException(
            status_code=403,
            detail="Host access is restricted to the presenter's computer.",
        )


@app.get("/")
async def host_page(request: Request):
    if not is_localhost(request.client):
        return RedirectResponse(url="/student", status_code=302)
    return FileResponse(STATIC_DIR / "host.html")


@app.get("/student")
async def student_page():
    return FileResponse(STATIC_DIR / "student.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


@app.get("/api/join-info")
async def join_info(request: Request):
    require_host(request)
    url = f"http://{get_lan_ip()}:{PORT}/student"
    installed = list_installed_ollama_models()
    vision_found = resolve_local_model(PREFERRED_VISION_MODELS[0], vision=True)
    return {
        "url": url,
        "qr": make_qr_data_url(url),
        "default_llm": resolve_local_model(PREFERRED_LLM_MODELS[0], vision=False),
        "default_vision": vision_found or PREFERRED_VISION_MODELS[0],
        "has_vision_model": bool(vision_found),
        "installed_models": installed,
        "ollama_running": len(installed) > 0,
        "offline_models_ready": DOCLING_MODELS_DIR.exists(),
    }


@app.post("/api/upload")
async def upload_slides(
    request: Request,
    file: UploadFile = File(...),
    count: int = Form(5),
    duration: int = Form(20),
    default_marks: int = Form(100),
    speed_multiplier: float = Form(2.0),
    llm_model: str = Form("granite4:3b"),
    vision_model: str = Form("granite3.2-vision:2b"),
    deep_docling: bool = Form(False),
    enable_ocr: bool = Form(False),
    describe_images: bool = Form(False),
):
    require_host(request)
    raw = await file.read()
    safe_name = file.filename or "slides.pdf"
    q_count = max(1, min(count, 25))
    q_duration = max(5, min(duration, 120))
    q_marks = max(1, min(default_marks, 10000))
    q_mult = max(1.0, min(speed_multiplier, 5.0))

    def event_line(payload: dict) -> str:
        return json.dumps(payload) + "\n"

    async def progress_stream():
        try:
            if safe_name.lower().endswith(".csv"):
                yield event_line(
                    {
                        "type": "progress",
                        "percent": 40,
                        "stage": "Reading CSV Quiz",
                        "detail": f"Importing questions from {safe_name}...",
                    }
                )
                deck_title, questions = parse_quiz_csv(safe_name, raw, q_duration, q_marks)
                state.deck_title = deck_title
                state.speed_multiplier = q_mult
                state.questions = questions
                state.reset_session()

                yield event_line(
                    {
                        "type": "progress",
                        "percent": 100,
                        "stage": "CSV Loaded",
                        "detail": f"Imported {len(questions)} questions directly from CSV.",
                    }
                )
                yield event_line(
                    {
                        "type": "complete",
                        "data": {
                            "title": deck_title,
                            "speed_multiplier": q_mult,
                            "used_model": "CSV Import (Direct)",
                            "count": len(questions),
                            "slide_count": 0,
                            "extracted_chars": len(raw),
                            "questions": [q.model_dump() for q in questions],
                        },
                    }
                )
                return

            parser_label = (
                "IBM Docling (Deep Mode)"
                if (deep_docling or enable_ocr or describe_images)
                else "Fast Slide Parser"
            )
            yield event_line(
                {
                    "type": "progress",
                    "percent": 15,
                    "stage": f"Parsing Slides ({parser_label})",
                    "detail": f"Extracting text from {safe_name}...",
                }
            )

            parse_task = asyncio.create_task(
                asyncio.to_thread(
                    parse_slides_with_docling,
                    safe_name,
                    raw,
                    deep_docling,
                    enable_ocr,
                    describe_images,
                    vision_model,
                )
            )
            t0 = time.time()
            while not parse_task.done():
                done, _ = await asyncio.wait({parse_task}, timeout=0.6)
                if done:
                    break
                elapsed = int(time.time() - t0)
                pct = 18 + int(38 * (1.0 - math.exp(-elapsed / 8.0)))
                yield event_line(
                    {
                        "type": "progress",
                        "percent": pct,
                        "stage": f"Parsing Slides ({parser_label})",
                        "detail": f"Extracting slide content... ({elapsed}s elapsed)",
                    }
                )

            deck_title, markdown_text, total_pages = await parse_task

            yield event_line(
                {
                    "type": "progress",
                    "percent": 58,
                    "stage": "Slides Parsed",
                    "detail": f"Extracted {len(markdown_text):,} chars across {total_pages} slide(s).",
                }
            )

            resolved_llm = resolve_local_model(llm_model, vision=False)
            gen_task = asyncio.create_task(
                asyncio.to_thread(
                    generate_questions_with_granite,
                    markdown_text,
                    q_count,
                    llm_model,
                    q_duration,
                    q_marks,
                    total_pages,
                )
            )
            t1 = time.time()
            while not gen_task.done():
                done, _ = await asyncio.wait({gen_task}, timeout=0.6)
                if done:
                    break
                elapsed = int(time.time() - t1)
                pct = 60 + int(35 * (1.0 - math.exp(-elapsed / 8.0)))
                yield event_line(
                    {
                        "type": "progress",
                        "percent": pct,
                        "stage": f"Generating Questions ({resolved_llm})",
                        "detail": f"Creating {q_count} multiple-choice questions... ({elapsed}s elapsed)",
                    }
                )

            used_model, questions = await gen_task

            state.deck_title = deck_title
            state.speed_multiplier = q_mult
            state.questions = questions
            state.reset_session()

            yield event_line(
                {
                    "type": "progress",
                    "percent": 100,
                    "stage": "Ready for Review",
                    "detail": f"Generated {len(questions)} questions using '{used_model}'.",
                }
            )
            yield event_line(
                {
                    "type": "complete",
                    "data": {
                        "title": deck_title,
                        "speed_multiplier": q_mult,
                        "used_model": used_model,
                        "count": len(questions),
                        "slide_count": total_pages,
                        "extracted_chars": len(markdown_text),
                        "questions": [q.model_dump() for q in questions],
                    },
                }
            )
        except Exception as exc:
            print(f"[Error] {exc}", flush=True)
            yield event_line({"type": "error", "detail": str(exc)})

    return StreamingResponse(progress_stream(), media_type="application/x-ndjson")


@app.put("/api/questions")
async def save_edited_questions(request: Request, payload: QuizDeck):
    require_host(request)
    if not payload.questions:
        raise HTTPException(status_code=400, detail="Quiz must contain at least 1 question.")
    state.deck_title = payload.title.strip() or state.deck_title
    state.speed_multiplier = payload.speed_multiplier
    state.projector_only = payload.projector_only
    state.shuffle_options = payload.shuffle_options and not payload.projector_only
    state.tab_detection = payload.tab_detection
    state.tight_timer = payload.tight_timer
    state.questions = payload.questions
    state.reset_session()
    await broadcast_students({"type": "reset", "title": state.deck_title})
    await send_lobby_update()
    return {
        "saved": len(state.questions),
        "title": state.deck_title,
        "speed_multiplier": state.speed_multiplier,
    }


@app.get("/api/export-csv")
async def export_csv(request: Request):
    require_host(request)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Rank", "Student Name", "Total Score", "Correct Answers", "Tab Switches"])
    for row in state.leaderboard(limit=500):
        writer.writerow([row["rank"], row["name"], row["score"], row["correct_total"], row["tab_switches"]])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=slidepulse_results.csv"},
    )


# ---------------------------------------------------------------------------
# 8. WebSocket Endpoints
# ---------------------------------------------------------------------------
@app.websocket("/ws/host")
async def ws_host(ws: WebSocket):
    if not is_localhost(ws.client):
        await ws.close(code=1008)
        return
    await ws.accept()
    state.hosts.add(ws)
    await send_lobby_update()
    try:
        while True:
            msg = await ws.receive_json()
            action = msg.get("type")

            if action == "next":
                if state.timer_task:
                    state.timer_task.cancel()

                state.current_idx += 1
                if state.current_idx >= len(state.questions):
                    await finish_quiz()
                    continue

                q = state.questions[state.current_idx]
                eff_dur = state.effective_duration(q)
                now = time.time()
                state.phase = "question"
                state.votes = [0, 0, 0, 0]
                state.question_started_at = now
                state.end_time = now + eff_dur

                host_payload = {
                    "type": "question",
                    "index": state.current_idx,
                    "total": len(state.questions),
                    "question": q.question,
                    "options": q.options,
                    "duration": eff_dur,
                    "marks": q.marks,
                    "max_multiplier": state.speed_multiplier,
                    "tab_detection": state.tab_detection,
                }
                await broadcast_hosts(host_payload)

                student_tasks = []
                for s_ws, p in list(state.players.items()):
                    p.update(answered=False, last_choice=None, last_points=0, last_multiplier=1.0)
                    s_payload = state.build_student_question_payload(p, state.current_idx)
                    student_tasks.append(send_safe(s_ws, s_payload))
                if student_tasks:
                    await asyncio.gather(*student_tasks)

                state.timer_task = asyncio.create_task(run_timer(state.current_idx, eff_dur))

            elif action == "reveal_now":
                if state.timer_task:
                    state.timer_task.cancel()
                await reveal_current_question()

            elif action == "reset":
                state.reset_session()
                await broadcast_students({"type": "reset", "title": state.deck_title})
                await send_lobby_update()

    except WebSocketDisconnect:
        state.hosts.discard(ws)


@app.websocket("/ws/student")
async def ws_student(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            msg = await ws.receive_json()
            action = msg.get("type")

            if action == "join":
                name = str(msg.get("name", "Student")).strip()[:20] or "Student"
                state.players[ws] = {
                    "name": name,
                    "score": 0,
                    "answered": False,
                    "last_choice": None,
                    "last_points": 0,
                    "last_multiplier": 1.0,
                    "correct_total": 0,
                    "tab_switches": 0,
                    "option_perm": [0, 1, 2, 3],
                }
                await send_safe(ws, {"type": "joined", "name": name, "title": state.deck_title})
                await send_lobby_update()

                if state.phase == "question" and 0 <= state.current_idx < len(state.questions):
                    remaining = max(1, int(state.end_time - time.time()))
                    s_payload = state.build_student_question_payload(
                        state.players[ws], state.current_idx, remaining=remaining
                    )
                    await send_safe(ws, s_payload)

            elif action == "answer":
                player = state.players.get(ws)
                btn_idx = msg.get("option")
                if not player or player["answered"] or state.phase != "question":
                    continue
                if not isinstance(btn_idx, int) or btn_idx < 0 or btn_idx > 3:
                    continue

                if state.tight_timer and (time.time() - state.question_started_at) < MIN_ANSWER_DELAY_SECONDS:
                    await send_safe(ws, {"type": "too_fast"})
                    continue

                perm = player.get("option_perm", [0, 1, 2, 3])
                canonical_idx = perm[btn_idx]

                player["answered"] = True
                player["last_choice"] = canonical_idx
                state.votes[canonical_idx] += 1

                q = state.questions[state.current_idx]
                eff_dur = state.effective_duration(q)
                if canonical_idx == q.correct_index:
                    remaining = max(0.0, state.end_time - time.time())
                    speed_ratio = min(1.0, remaining / max(1, eff_dur))
                    mult = round(1.0 + (state.speed_multiplier - 1.0) * speed_ratio, 2)
                    points = max(1, int(round(q.marks * mult)))
                    player["last_points"] = points
                    player["last_multiplier"] = mult
                    player["score"] += points
                    player["correct_total"] += 1

                await send_safe(ws, {"type": "answer_accepted", "option": btn_idx})
                await broadcast_hosts(
                    {
                        "type": "vote_update",
                        "answered": sum(state.votes),
                        "total_players": len(state.players),
                    }
                )

            elif action == "tab_switch":
                player = state.players.get(ws)
                if not player or not state.tab_detection or state.phase != "question":
                    continue
                player["tab_switches"] += 1
                total_alerts = sum(pl["tab_switches"] for pl in state.players.values())
                await broadcast_hosts(
                    {
                        "type": "cheat_alert",
                        "name": player["name"],
                        "player_switches": player["tab_switches"],
                        "total_alerts": total_alerts,
                    }
                )

    except WebSocketDisconnect:
        state.players.pop(ws, None)
        await send_lobby_update()


if __name__ == "__main__":
    import uvicorn

    lan = get_lan_ip()
    models = list_installed_ollama_models()
    print("\n==========================================")
    print(f" Host screen:   http://localhost:{PORT}  (this computer only)")
    print(f" Student join:  http://{lan}:{PORT}/student")
    print(f" Ollama models: {', '.join(models) if models else 'NONE DETECTED (run ollama serve)'}")
    print(f" Docling cache: {'READY' if DOCLING_MODELS_DIR.exists() else 'NOT FOUND'}")
    print("==========================================\n")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
