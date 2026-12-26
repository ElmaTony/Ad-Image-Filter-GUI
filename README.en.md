<div align="center">

<img src="assets/icon.png" alt="Ad Image Filter GUI Icon" width="96" height="96">

# Ad Image Filter GUI · 广告图过滤

**Fully offline Windows workbench for detecting, reviewing, and safely isolating promotional and QR-code clutter in local image folders**

[![Release](https://img.shields.io/github/v/release/ElmaTony/Ad-Image-Filter-GUI?color=D97757&label=Release)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)](requirements.txt)
[![License](https://img.shields.io/badge/License-CC%20BY--NC%204.0-4B8B3B)](LICENSE)

[简体中文](README.md) · **English**

[Key Highlights](#key-highlights) · [Detection Pipeline](#detection-pipeline) · [Quick Start](#quick-start) · [Workbench and Shortcuts](#workbench-and-shortcuts) · [Privacy and Portable Data](#privacy-and-portable-data) · [Development and Build](#development-and-build)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/workbench-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/workbench-light.png">
  <img src="docs/screenshots/workbench-light.png" alt="Ad Image Filter GUI Workbench Preview" width="960">
</picture>

</div>

---

Image archives and download batches often contain unwanted QR-code promos, social-channel banners, header/footer watermarks, and tiny decorative icons. **Ad Image Filter GUI** pairs a **local multi-channel detection engine** with a **two-pane review workbench**: all analysis runs offline on your PC, every flagged image shows transparent rule scores and evidence, and you review items before moving them to a reversible quarantine folder.

## Key Highlights

- **100% Offline Multi-Channel Detection**: Combines QR decoding, local RapidOCR (ONNX Runtime) text recognition (with bright-stroke enhancement for semi-transparent watermarks), tall-image edge strip sampling, animated GIF/WebP frame sampling, dimension/aspect-ratio heuristics, and optional dHash similarity clustering—no cloud APIs or GPU required.
- **Scan Records Center**: Dual-view history dialog (**Scan Batches** master-detail view + **Scanned Folders Ledger**) tracking full paths, per-folder counts, active channels, and disposal results across the latest 300 runs, with hit-status filters, multi-select / `Delete`-key batch deletion, ledger context menu and `Enter`-to-open shortcut, filtered CSV export, and one-click send to scanning or quality comparison.
- **Multi-Folder Quality & Content Compare**: Compare 2 or more image folders holding different quality editions of the same set (automatically blocking nested parent/child folder pairs) using vectorized multi-fingerprint matching, multi-scale aligned sharpness scoring, on-demand fake-upscale forensics, and missing-page/color/ad warnings; features a fast binary isolated compare-feature cache, Fast Sample & Full Accurate evaluation modes, an overview decision table (with right-click **Restore Recommended Plan**), a two-row responsive side-by-side sync-zoom PK canvas with **Swap**, **Keep Zoom**, `Esc`-to-reset-zoom, automatic full-resolution upgrade at high zoom, smooth mixed-aspect panning, smart slot deduplication, internal-duplicate preview, and arrow-key navigation, background unique-image copy completion with optional subfolder preservation, background HTML / Markdown / CSV report exports, and reversible quarantine disposal with non-image file warnings and parent/child protection.
- **Explainable Evidence & Review-First Workflow**: Inspect image size and resolution, exact triggered rules, composite score, decoded QR/URL details, and OCR excerpts right in the detail pane, or filter by verdict (`Ad` / `Suspect` / `Error`) and specific reason.
- **Safe & Reversible Actions**: Defaults to **Quarantine** instead of permanent deletion—cross-drive moves target `_广告隔离` on the drive root with a JSON manifest, write-ahead journal (`.ad-filter-journal.jsonl`), directory locking, one-click undo, and a dedicated Quarantine manager with keyword search, missing-entry cleanup, visible-only `Ctrl+A` selection, quick directory access, and selective restore.
- **High-Throughput Scanning & Smart Caching**: Uses `os.scandir` directory traversal, bounded low-memory RGB decoding with EXIF orientation alignment, single-decode mid-section reuse on tall images, fast blank/solid-color short-circuiting, targeted dark-background inverted QR detection, bright-background suppression for watermark checks, fast banner QR routing, and batched SQLite cache writes keyed by `(path, cfg_hash)` to speed up large albums without sacrificing accuracy.
- **Apple Liquid Glass Workbench**: Redesigned on PySide6 and QFluentWidgets with optical backdrop blur & refraction, lightweight four-source ambient lighting, top specular hairlines, global cursor-following highlights that track smoothly across child controls, unified translucent glass menus, tooltips, and dialogs with full edge/corner drag resizing and maximize/restore controls, dual-specular sliding pill indicators, 4 WCAG 2.1 AA high-contrast palettes (**Liquid Porcelain** `atelier`, **Crystal Sky** `slate`, **Misty Jade** `sage`, **Interstellar Obsidian** `obsidian`), crisp multi-size anti-aliased icons, 3 card densities, an enhanced `Ctrl+K` command palette, and a zoomable Lightbox viewer.

## Detection Pipeline

For every discovered image, `ad_filter.py` evaluates rule channels in parallel, applies whitelist suppression, and produces a verdict (`ad`, `suspect`, `clean`, or `error`):

```mermaid
flowchart LR
    A["Directory Scan (os.scandir)"] --> B{"Cache Hit? (path + cfg_hash)"}
    B -- Hit --> H["Return Cached Verdict"]
    B -- Miss --> C["EXIF Align & Bounded RGB Decode"]
    C --> D1["QR Channel (OpenCV / pyzbar / sliding ROI)"]
    C --> D2["OCR Channel (RapidOCR line-isolated scoring)"]
    C --> D3["Size/Ratio & Tall-Edge / Multi-Frame Sampling"]
    C --> D4["dHash Similarity Clustering (optional)"]
    D1 --> E["Whitelist Filter & Score Aggregation"]
    D2 --> E
    D3 --> E
    D4 --> E
    E --> F["Persist SQLite Cache & Scan History"]
    F --> G["Review Workbench (Ad / Suspect / Error)"]
```

| Channel | What It Catches | Key Behavior |
| --- | --- | --- |
| **QR Recognition** | Promotional QR codes, referral links, and mini-program codes | Combines OpenCV, pyzbar, and multi-scale sliding-window ROIs, including inverted white-on-dark QR codes; extracts both URL/naked-domain links and text QR details |
| **Local OCR** | Chinese, English, and Japanese promo text and call-to-action banners | Powered by offline RapidOCR (ONNX Runtime); evaluates keywords and regex weights per line to prevent cross-line false positives; bright-stroke pass catches semi-transparent watermarks using tight text-area crops and samples head/tail edges plus clear mid-sections on ultra-tall images |
| **Animated & Size Rules** | Hidden promo frames in GIF/WebP files and extreme banner/icon sizes | Samples multiple frames across animated images; scores tiny icons, extreme banner aspect ratios, and stitched long posters |
| **dHash Clustering (Optional)** | Duplicate promotional flyers distributed across multiple folders | Computes perceptual dHash distances and groups related candidates (`⟲N`) for rapid batch review |
| **Whitelist Protection** | Legitimate photos or assets matching known safe naming patterns | Suppresses promo scoring when filename matches user-defined whitelist keywords/regexes |

## Quick Start

### Option 1: Portable Windows EXE (Recommended)

Download the latest **`AdImageFilter-Windows-x64.exe`** (local builds produce **`广告图过滤.exe`**) from [GitHub Releases](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest), place it in any writable folder, and double-click to launch—no Python runtime or setup wizard required.

> [!TIP]
> **Offline by Design & On-Demand Update Check**: Image scanning never touches the network. Only when you explicitly trigger an update check inside the **About** dialog does the app query the GitHub Releases API for version metadata (`ADFILTER_GITHUB_TOKEN` and the local Git credential helper are supported if needed).

### Option 2: Run from Source (Windows 10 / 11 + Python 3.10+)

```powershell
git clone https://github.com/ElmaTony/Ad-Image-Filter-GUI.git
cd Ad-Image-Filter-GUI
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python ad_filter.py  # or python ad_filter_gui.py
```

### Four-Step Cleanup Workflow

| Step | Action in Workbench | Details |
| --- | --- | --- |
| **1. Add Folders** | Click **Add Folder** or drag and drop folders onto the window | Review multiple directories together; manage individual sources from the top folder chip bar |
| **2. Scan** | Click **Start Scan** | Displays live progress and status, with immediate pause/cancel even during large folder enumeration; unchanged files under identical rules return instantly from SQLite cache |
| **3. Inspect Evidence** | Filter by **All Review / Ad / Suspect / Error** or reason dropdown | View preview, file size & dimensions, rule score, triggered evidence, and OCR snippet on the right; open Lightbox for full-resolution inspection |
| **4. Act Safely** | Choose **Quarantine / Recycle Bin / Delete** and execute | **Quarantine** is recommended; use **Undo** in the footer or the **Quarantine** dialog to restore files at any time |

## Workbench and Shortcuts

### Palettes, Density & Rules Management

- **Themes & Palettes**: Toggle light/dark mode from the title toolbar and pick between **`atelier`** (Liquid Porcelain), **`slate`** (Crystal Sky), **`sage`** (Misty Jade), and **`obsidian`** (Interstellar Obsidian) in Settings; on Windows 11 native glass window attributes are applied automatically alongside floating translucent panels and sliding track indicators.
- **Card Density**: Switch grid sizing inline between **Compact**, **Standard**, and **Large** views.
- **Portable Rule Profiles & Folder Shortcuts**: Customize keywords, regex patterns, whitelists, and thresholds in the Rule Editor (with one-click reset per rule tab and JSON export/import), and fine-tune shape/OCR thresholds or manage folder lists via keyboard shortcuts in Settings.

### Keyboard Shortcuts

| Shortcut | Scope | Action |
| --- | --- | --- |
| `Ctrl+K` | Main Workbench | Open the Command Palette (`CDSCommandPalette`) with space-separated fuzzy matching, shortcut badges, and automatic focus restore |
| `Esc` | Search Box / Dialogs | Clear active search text and refresh immediately; when empty, return focus to the review grid or close the dialog |
| `Ctrl+Z` | Workbench / Search Box | Undo the latest **Quarantine** batch operation in the workbench; performs normal text undo inside the search box |
| `Ctrl+C` | Scan History | Copy the summary of the selected scan history entry |
| `Space` | Workbench / Lightbox | Check or uncheck the focused image for batch action |
| `Arrow Keys` | Main Workbench | Navigate cards in the review grid and update the detail inspector |
| `Enter` / `Double Click` | Main Workbench | Open the focused image in the Lightbox full-screen viewer |
| `A` / `K` | Workbench / Lightbox | Mark current image as **Ad** or **Keep This Time** |
| `Delete` | Workbench / Quarantine | Execute disposal action in Workbench; delete selected row(s) in Quarantine or Rule Editor |
| `Ctrl+A` | Workbench / Quarantine | Select or deselect all currently visible entries |
| `Double Click` / `F5` | Quarantine / History | Preview quarantined items, open context menu, or refresh with `F5`; double-click or right-click history rows to copy summary |
| `←` / `→` / `PageUp` / `PageDown` / `Home` / `End` / `Esc` | Lightbox | Step to previous/next/first/last image or close the Lightbox |
| `+` / `-` / `0` / `F` | Lightbox | Zoom in/out, reset zoom to 100% fit, or toggle clean view |
| `Mouse Wheel` / `Drag` | Lightbox | Zoom and pan freely to inspect small QR codes and edge text (with grab hand cursor while zoomed) |

## Privacy and Portable Data

- **Zero Image Uploads**: Decoding, QR extraction, RapidOCR recognition, and dHash clustering run 100% locally. No images or folder names ever leave your machine.
- **Portable Local State**: User state is stored alongside the working/executable directory in 4 local files (excluded from Git version control):
  - `ad_filter_config.json` — Theme, palette, density, scan concurrency, and custom rules
  - `ad_filter_cache.db` — SQLite cache keyed by `(path, cfg_hash)` with automatic stale-entry pruning
  - `ad_filter_history.json` — Past scan summaries and folder metrics
  - `ad_filter_log.jsonl` — Operation log for quarantine, restore, recycle, and delete actions (JSON Lines)
- **Traceable Quarantine**: Choosing **Quarantine** moves files into `_广告隔离` at the root of the target drive alongside `manifest.json` under a lock file and write-ahead recovery journal (`.ad-filter-journal.jsonl`) so interrupted batches remain recoverable.

## Development and Build

### Tests & Verification Commands

```powershell
# 1. Built-in engine self-test and smoke test
python ad_filter.py --selftest
python ad_filter.py --smoke

# 2. Full unit test suite
python -m unittest discover -s tests -p "test_*.py" -v

# 3. Headless GUI test, UI pixel audit, accuracy & performance benchmarks
python ad_filter.py --gui-test
python tests/audit_ui.py
python tests/test_accuracy.py
python tests/test_e2e.py
python tests/benchmark_scan.py
```

Supported CLI flags in `ad_filter.py`: `--selftest`, `--gui-test`, `--smoke`, `--bench`, and `--make-fixtures`. See [tests/README.md](tests/README.md) for details on synthetic fixtures and test isolation.

### Build Standalone Windows EXE

Install build dependencies and run the packaging script (version metadata is sourced from [VERSION](VERSION)):

```powershell
pip install -r requirements-build.txt
.\scripts\build.ps1
```

This produces the single-file executable `广告图过滤.exe` in the repository root with embedded version properties and `assets/icon.ico`. Release automation helpers live in `scripts/version.ps1` and `scripts/publish.ps1`.

### Repository Structure

```text
ad-filter-gui/
├── ad_filter.py           # Scan engine: 4 detection channels, whitelist, edge/animated sampling, SQLite cache, quarantine & journal
├── ad_filter_gui.py       # Main GUI controller: thumbnail/display loaders, grid cards, Lightbox, Config/Rule/History/Quarantine dialogs
├── folder_compare.py      # Folder compare engine: multi-fingerprint matching, scale-aligned sharpness, fake-upscale forensics, exports & disposal
├── compare_ui.py          # Quality compare dialog: decision overview, synchronized side-by-side zoom PK canvas & unique-image review
├── workbench_ui.py        # Workbench layout & responsive adaptation: review filters, density switcher, typography setup
├── dialog_ui.py           # Dialog framework & dynamic theme sync: WorkbenchDialog, AboutDialog, NoticeDialog
├── glass_engine.py        # Optical glass engine: backdrop blur/refraction, ambient canvas, dynamic specular & native window styling
├── cds_tokens.py          # Design tokens: 4 liquid glass palettes × light/dark themes and 3 card density presets
├── cds_widgets.py         # Reusable UI components: frosted empty state, glass Toast, enhanced Ctrl+K command palette
├── cds_layouts.py         # Workbench layout manager (LayoutManager)
├── icon_embed.py          # Embedded Base64 PNG app icon data
├── update_check.py        # On-demand GitHub Releases update checker
├── assets/                # Application icons (icon.png / icon.ico)
├── scripts/               # Versioning, PyInstaller packaging, and GitHub release scripts
├── tests/                 # Unit tests, accuracy/speed benchmarks, E2E tests, and UI pixel audit
├── docs/                  # Screenshots, workbench spec, and review/benchmark reports
├── VERSION                # Current SemVer version string (e.g., 1.17.0)
├── FEATURE_INVENTORY.md   # Detailed feature inventory and module map
├── RELEASE_NOTES.md       # User-facing release notes
└── AGENTS.md              # Repository packaging, test-isolation, and delivery rules
```

---

<div align="center">

Licensed under **[CC BY-NC 4.0](LICENSE)** (Attribution-NonCommercial 4.0 International) · Report false positives or suggestions via [GitHub Issues](https://github.com/ElmaTony/Ad-Image-Filter-GUI/issues)

</div>
