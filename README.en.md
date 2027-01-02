<div align="center">

<img src="assets/icon.png" alt="Ad Image Filter GUI Icon" width="96" height="96">

# Ad Image Filter GUI · 广告图过滤

**Fully offline Windows app for filtering promo clutter and comparing image folder quality**

[![Release](https://img.shields.io/github/v/release/ElmaTony/Ad-Image-Filter-GUI?color=D97757&label=Release)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)](requirements.txt)
[![License](https://img.shields.io/badge/License-CC%20BY--NC%204.0-4B8B3B)](LICENSE)

[简体中文](README.md) · **English**

[Features](#features) · [Quick Start](#quick-start) · [Shortcuts](#shortcuts) · [Privacy & Local Data](#privacy--local-data) · [Development & Build](#development--build)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/workbench-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/workbench-light.png">
  <img src="docs/screenshots/workbench-light.png" alt="Ad Image Filter GUI Workbench Preview" width="960">
</picture>

</div>

---

Downloaded photo packs, manga archives, and image folders are often cluttered with QR promos, referral banners, semi-transparent watermarks, or duplicate compressed editions of the same album.

**Ad Image Filter GUI** combines a local multi-channel detection engine with a review-first desktop workbench: everything runs offline on your PC, every flagged image comes with transparent evidence, and files move to a reversible quarantine folder by default.

## Features

- **Offline Multi-Channel Detection**
  Detects QR codes (including white-on-dark inverted codes), promotional text and semi-transparent watermarks via local OCR, extreme banners, ultra-tall image strips, animated GIF/WebP frames, and similar promo clusters—no cloud APIs or GPU needed, with customizable rules and whitelists.
- **Review-First Workflow with Clear Evidence**
  Browse flagged items in a clean thumbnail grid while inspecting file size, dimensions, score, triggered rules, decoded QR content, and OCR text in the detail pane, or double-click for a zoomable full-screen Lightbox view.
- **Safe Quarantine & Instant Undo**
  Defaults to moving selected files into `_广告隔离` at the target drive root with a manifest so you can undo the last batch in one click or search and restore individual files anytime. Recycle Bin and permanent delete modes are also available.
- **Multi-Folder Quality & Content Compare**
  Compare 2 or more editions of the same image folder to tell true high-res apart from fake upscales and spot missing pages, corrupt files, or ad clutter; inspect side-by-side with synchronized zoom, copy missing unique images in the background, export HTML / Markdown / CSV reports, and safely quarantine lower-quality copies.
- **Scan Records & Customizable Look**
  Includes a **Scan Records** center (batch history and folder ledger) to resend past folders to scanning or quality comparison; supports 4 light/dark theme palettes, 3 card grid densities, and a `Ctrl+K` Command Palette.

## Quick Start

### Portable Windows EXE (Recommended)

Download the latest **`AdImageFilter-Windows-x64.exe`** from [GitHub Releases](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest), place it in any writable folder, and double-click to launch—no Python or runtime installation required.

### Four-Step Cleanup

| Step | Action | Details |
| --- | --- | --- |
| **1. Add Folders** | Click **Add Folder** or drag folders into the window | Scan multiple folders at once and remove any source anytime |
| **2. Scan** | Click **Start Scan** | Pause or cancel anytime; unchanged images reuse the local cache on repeat scans |
| **3. Review** | Filter by **All / Ad / Suspect / Error** or reason | Check scores and OCR/QR details on the right, or double-click to zoom in Lightbox |
| **4. Act Safely** | Select images and execute disposal | **Quarantine** is recommended so you can undo or restore files whenever needed |

### Run from Source (Windows 10 / 11 + Python 3.10+)

```powershell
git clone https://github.com/ElmaTony/Ad-Image-Filter-GUI.git
cd Ad-Image-Filter-GUI
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python ad_filter.py
```

## Shortcuts

| Shortcut | Scope | Action |
| --- | --- | --- |
| `Ctrl+K` | Main Workbench | Open the Command Palette |
| `Space` | Workbench / Lightbox | Check or uncheck the current image |
| `A` / `K` | Workbench / Lightbox | Mark current image as **Ad** or **Keep This Time** |
| `Enter` / `Double Click` | Main Workbench | Open full-screen Lightbox viewer |
| `Arrows` / `PageUp` / `PageDown` | Workbench / Lightbox | Navigate images and pages |
| `Ctrl+A` / `Delete` / `Ctrl+Z` | Main Workbench | Select all visible / Execute disposal / Undo last quarantine |
| `+` / `-` / `0` / `F` / `Esc` | Lightbox | Zoom / Reset / Clean view / Close |
| `0` / `1` / `2` / `4` / `[` / `]` | Quality Compare PK | Switch zoom levels and previous/next pair (`Esc` resets zoom first) |

## Privacy & Local Data

- **Zero Image Uploads**: Decoding, QR/OCR detection, and quality comparison all run strictly on your device. No images or folder names ever leave your PC.
- **On-Demand Update Checks**: The app makes no network requests on launch or during scans. It only queries GitHub Releases when you manually click **Check for Updates** in **About**.
- **Portable Local Files**: State is saved alongside the executable in 4 local files:
  - `ad_filter_config.json` — Theme, scan options, and custom rules
  - `ad_filter_cache.db` — Local scan and folder comparison cache
  - `ad_filter_history.json` — Latest 300 scan records and folder stats
  - `ad_filter_log.jsonl` — Operation log for quarantine, restore, and delete actions

## Development & Build

### Build Standalone Windows EXE

```powershell
pip install -r requirements-build.txt
.\scripts\build.ps1
```

This creates `广告图过滤.exe` in the project root using the version in [VERSION](VERSION) and cleans temporary build directories automatically.

### Tests

```powershell
python ad_filter.py --selftest
python ad_filter.py --gui-test
python -m unittest discover -s tests -p "test_*.py" -v
python tests/audit_ui.py
```

<details>
<summary>Project Structure</summary>

```text
ad-filter-gui/
├── ad_filter.py        # Offline scan engine, rule scoring, SQLite cache & safe quarantine
├── ad_filter_gui.py    # Main workbench GUI, Lightbox & companion dialogs
├── folder_compare.py   # Multi-folder quality & content comparison engine and exports
├── compare_ui.py       # Quality compare UI and synchronized side-by-side PK canvas
├── workbench_ui.py     # Workbench layout and responsive adaptation
├── dialog_ui.py        # Shared dialog framework and About dialog
├── glass_engine.py     # Liquid glass renderer and native window styling
├── cds_tokens.py       # Color palettes and spacing/typography tokens
├── cds_widgets.py      # Empty state, glass toasts, and Command Palette widgets
├── update_check.py     # On-demand GitHub Release update checker
├── scripts/            # Build and release scripts (build.ps1 / publish.ps1 / version.ps1)
├── tests/              # Unit, accuracy, E2E, and UI pixel/contrast audit suites
└── VERSION             # Current SemVer version
```

</details>

---

<div align="center">

Licensed under **[CC BY-NC 4.0](LICENSE)** (Attribution-NonCommercial 4.0 International) · Report issues or suggestions via [GitHub Issues](https://github.com/ElmaTony/Ad-Image-Filter-GUI/issues)

</div>
