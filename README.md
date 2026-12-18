# SlidePulse Offline

**SlidePulse Offline** is a 100% local, offline-capable classroom quiz platform powered by **IBM Docling**, **local IBM Granite models via Ollama**, and **FastAPI**. Upload `.pdf` or `.pptx` slides to automatically generate multiple-choice questions—or import a ready-made `.csv` question bank—and host a live, full-screen session where students join via QR code over your local Wi-Fi or hotspot.

Works cross-platform on **Windows**, **macOS**, and **Linux**.

---

## Key Features

- **100% Offline & Private:** Runs completely locally over LAN. No cloud APIs or student internet required during class.
- **Multiple Input Modes:**
  - **Fast Slide Parser:** Extracts digital PDF text instantly with zero model downloads.
  - **IBM Docling (Deep Mode):** Handles complex tables, scanned PDFs (with OCR), and optional chart/diagram descriptions using a local vision model.
  - **Direct CSV Import:** Load ready-made question banks immediately without needing Ollama running.
- **Live Host & Student Views:** Full-screen animated presentation stage (`host.html`) with a QR code join lobby, countdown timer bar, live answer counters, vote distribution bars, top-5 mini leaderboard, and final podium—paired with a mobile-friendly student view (`student.html`).
- **Speed-Multiplier Scoring:** Correct answers earn $\text{Question Marks} \times \text{Speed Multiplier}$ (ranging from $1.0\times$ right before timeout up to your configured max multiplier for faster responses).
- **Results Export:** Download the final leaderboard and accuracy stats as `slidepulse_results.csv`.

---

## Prerequisites

- **Anaconda** or **Miniconda** installed ([Download](https://www.anaconda.com/download))
- **Ollama** installed locally ([Download](https://ollama.com))
- A **Wi-Fi router or mobile hotspot** so student phones can connect on the same LAN as the host machine

---

## Repository Structure

```text
SlidePulse/
├── README.md
└── slidepulse_offline/
    ├── app.py
    ├── requirements.txt
    ├── static/
    │   ├── host.html
    │   └── student.html
    └── docling_models/   # (Optional) Created locally in Step 5; do not commit to Git
```

---

## Installation Guide

### 1. Clone the Repository

```bash
git clone https://github.com/jovidsilva/SlidePulse.git
cd SlidePulse/slidepulse_offline
```

### 2. Create & Activate an Anaconda Environment

Open **Anaconda Prompt** (Windows) or your terminal (macOS / Linux) inside `SlidePulse/slidepulse_offline/`:

```bash
conda create -n slidepulse python=3.11 -y
conda activate slidepulse
```

### 3. Install Python Dependencies

Inside the active `slidepulse` environment, run:

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

### 4. Pull Local Ollama Models (While Online)

Make sure Ollama is running (`ollama serve` on Linux/Windows, or launch the Ollama app on macOS), then pull the recommended local IBM Granite text model (and optional vision model for charts/diagrams):

```bash
ollama pull granite4:3b

# Optional (only needed if you check "Describe PDF charts & diagrams"):
ollama pull granite3.2-vision:2b
```

Verify your installed models:

```bash
ollama list
```

### 5. Optional: Pre-Cache IBM Docling Models for 100% Offline Use

Fast mode parses digital PDFs immediately with zero downloads. If you plan to use **Deep Docling Parser** or **Enable OCR** offline, download the weights once while connected to the internet (from inside `SlidePulse/slidepulse_offline/`):

```bash
docling-tools models download -o ./docling_models
```

---

## Running the Application (Fully Offline)

1. Ensure Ollama is running in the background:
   - **macOS:** Launch the Ollama app (menu bar icon).
   - **Windows / Linux:** Run `ollama serve` in a separate terminal if it isn't already running as a background service.
2. Navigate to `slidepulse_offline/`, activate your Conda environment, and start the server:
   ```bash
   cd SlidePulse/slidepulse_offline
   conda activate slidepulse
   python app.py
   ```
3. Open the **Host / Projector** screen in your browser (restricted to the presenter's computer):
   ```text
   http://localhost:8000
   ```
4. Have students connect to the same Wi-Fi/hotspot and scan the **QR code on Slide 1**, or open:
   ```text
   http://<YOUR_LAN_IP>:8000/student
   ```

---

## Presenter Controls

During the full-screen presentation stage:

- **`Space` or `→`:** Reveal answer / advance to the next slide
- **`F`:** Toggle full-screen mode

---

## Direct CSV Quiz Format

If you want to import questions directly without using Ollama, upload a `.csv` file with the following header columns:

| Column | Required | Description |
| :--- | :---: | :--- |
| `question` | Yes | The question text (at least 5 characters) |
| `option_a`, `option_b`, `option_c`, `option_d` | Yes | The 4 answer choices |
| `correct_ans` | Yes | Correct option (`A`–`D`, `1`–`4`, `0`–`3`, or exact option text) |
| `marks` | No | Points for this question (defaults to UI setting) |
| `duration` | No | Seconds allowed (defaults to UI setting) |
| `source_hint` | No | Optional note/citation shown when the answer is revealed |

Example:

```csv
question,option_a,option_b,option_c,option_d,correct_ans,marks,duration,source_hint
"What is 2 + 2?",3,4,5,6,B,100,20,"Slide 1 - Math"
```

---

## Cross-Platform Notes & Troubleshooting

### General
- **"Ollama: Off" badge on the host page:** Start Ollama (`ollama serve` or the macOS desktop app) and refresh the page. (CSV quiz imports still work without Ollama.)
- **Students cannot load the QR code URL on their phones:** Ensure **AP/Client Isolation** is disabled on your Wi-Fi router or hotspot, and allow Port `8000` through your firewall.
- **Scanned PDF extracts 0 characters:** Check **Deep Docling Parser** and **Enable OCR** before clicking **Load Questions & Prepare Quiz**.

### Windows
- **`conda: command not found`:** Use **Anaconda Prompt** from the Start Menu instead of standard Command Prompt or PowerShell.
- **Firewall:** When running `python app.py` for the first time, allow Python through **Windows Defender Firewall** on Private/Public networks (Port `8000`).
- **Pre-cached models:** Run `docling-tools models download -o ./docling_models` natively on Windows rather than copying weights from macOS/Linux.

### macOS
- **Local network access:** If macOS prompts to allow Python or your browser to find devices on the local network, click **Allow**.

### Linux
- **Firewall (`ufw`):** Open port `8000` if student phones can't connect:
  ```bash
  sudo ufw allow 8000/tcp
  ```

---

## Note for Contributors (`.gitignore`)

The `slidepulse_offline/docling_models/` folder contains large pre-cached model weights. Add a `.gitignore` file at the root of `SlidePulse/` so you don't push it to GitHub:

```gitignore
slidepulse_offline/docling_models/
__pycache__/
*.pyc
.DS_Store
```
