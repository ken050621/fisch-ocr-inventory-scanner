# Fisch OCR Inventory Scanner

A lightweight, dark-mode Windows desktop app that automatically scans your **Roblox Fisch** *Sell Item* inventory across all 8 cosmetic/equipment categories using local in-memory **RapidOCR** (`rapidocr-onnxruntime`) and **RapidFuzz** item matching.

## Features

- **8-Tab Automated Scanning:** Automatically clicks and scrolls through **Boats, Bobbers, Rod Skins, Halos, Lantern, Glider, Booth, and Companion Skins**.
- **Local In-Memory OCR:** Uses `rapidocr-onnxruntime` + `mss` screen capture — fast, offline OCR with zero external API keys required.
- **Fuzzy Item Matching (`known_items.json`):** Matches OCR output against 1,490+ known Fisch items with optional one-click dictionary sync from the public Fisch value list (`game.guide/fisch-value-list`).
- **Visual Position Calibration Overlay:** Click-through fullscreen transparent overlay (`PositionEditorOverlay`) to drag tab markers, scrollbar position, and the OCR grid box for any monitor resolution or Windows DPI scaling (arrow keys nudge 1px; `Shift` + arrows nudge 5px).
- **Safe Abort Controls:** Stop an active scan at any time via the **Stop** button, **`F8` hotkey**, or slamming the mouse to any screen corner (`pyautogui.FAILSAFE`).
- **Export & Clipboard:** Automatically writes `fisch_inventory.txt` next to the app and supports one-click copy to clipboard.
- **Standalone `.exe` Builder:** Includes `build.py` and `FischScanner.spec` for packaging a standalone Windows executable via PyInstaller.

---

## Requirements

- **OS:** Windows 10 / 11 (uses Win32 `SendInput`, DPI awareness, and transparent overlay APIs)
- **Python:** Python 3.10+ (64-bit recommended)
- **Packages:** Listed in [`requirements.txt`](requirements.txt):
  - `customtkinter>=5.2.0`
  - `mss>=9.0.1`
  - `numpy>=1.26.0`
  - `pillow>=10.0.0`
  - `rapidocr-onnxruntime>=1.3.0`
  - `pyautogui>=0.9.54`
  - `pynput>=1.7.6`
  - `pyperclip>=1.8.2`
  - `rapidfuzz>=3.6.0`
  - `pyinstaller>=6.0.0` *(optional, for building `FischScanner.exe`)*

---

## Installation

```powershell
# 1. Clone the repository
git clone https://github.com/ken050621/fisch-ocr-inventory-scanner.git
cd fisch-ocr-inventory-scanner

# 2. Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. Install dependencies
pip install -r requirements.txt
```

---

## Usage

### Run from Source

```powershell
python app.py
```

1. Open **Roblox → Fisch** and open the **Sell Item** inventory UI on your primary monitor.
2. *(First run or custom resolution)* Click **Edit Positions** in the app to open the transparent overlay, drag the markers and OCR grid corners to align with your Roblox window, and click **Save**. Your custom coordinates are saved locally to `fisch_calibration.json`.
3. Click **Start Scan** and switch focus to the Roblox window before the countdown finishes.
4. Press **`F8`** (or move the cursor to a screen corner) at any time to abort.
5. View, copy, or open the generated `fisch_inventory.txt` once the scan completes.

### Build Standalone Windows `.exe`

```powershell
python build.py
```

This runs PyInstaller with `FischScanner.spec`, strips incompatible stale VC++ runtime DLLs so `onnxruntime` uses the system runtime cleanly, removes temporary `build/` artifacts, and outputs `dist/FischScanner.exe`.

---

## Project Structure

```text
fisch-ocr-inventory-scanner/
├── app.py               # CustomTkinter desktop GUI & fullscreen calibration overlay
├── scanner.py           # Win32 SendInput auto-click/scroll & mss capture engine
├── ocr_parser.py        # RapidOCR engine, 6-column card parser & RapidFuzz matcher
├── layout.py            # Resolution-independent Sell Item panel geometry & calibration I/O
├── known_items.json     # Offline dictionary of known Fisch items for OCR normalization
├── build.py             # Automated PyInstaller build & cleanup script
├── FischScanner.spec    # PyInstaller spec for standalone Windows executable
├── requirements.txt     # Python dependencies
└── .gitignore           # Excludes .venv, dist/, screenshots, logs, and personal outputs
```

---

## Privacy & Local Files

- All screen capture and OCR processing runs **100% locally** on your machine.
- Generated files (`fisch_calibration.json`, `fisch_inventory.txt`, `screenshots/`, `dist/`) are excluded from Git via `.gitignore` and never uploaded.
