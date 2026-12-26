<div align="center">

<img src="assets/icon.png" alt="广告图过滤图标" width="96" height="96">

# 广告图过滤 · Ad Image Filter GUI

**完全离线的 Windows 本地相册广告图与引流图筛查工作台**

[![Release](https://img.shields.io/github/v/release/ElmaTony/Ad-Image-Filter-GUI?color=D97757&label=Release)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)](requirements.txt)
[![License](https://img.shields.io/badge/License-CC%20BY--NC%204.0-4B8B3B)](LICENSE)

**简体中文** · [English](README.en.md)

[核心亮点](#核心亮点) · [识别与判定机制](#识别与判定机制) · [快速上手](#快速上手) · [工作台与快捷键](#工作台与快捷键) · [隐私与本地数据](#隐私与本地数据) · [开发与构建指南](#开发与构建指南)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/workbench-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/workbench-light.png">
  <img src="docs/screenshots/workbench-light.png" alt="广告图过滤审查工作台预览" width="960">
</picture>

</div>

---

下载打包资源或批量整理图片目录时，文件夹里常常混入大量二维码推广图、免费分享引流横幅、长图页眉页脚水印以及低清装饰图标。**广告图过滤**将**本地多通道识别引擎**与**双栏审查工作台**结合在一起：所有识别都在本机离线完成，每张命中图片都会列出清晰的得分与证据摘要，先审后处，支持一键隔离并随时撤销。

## 核心亮点

- **全离线多通道判定**：融合二维码解码、本地 RapidOCR（ONNX Runtime）离线文字识别（含提亮笔画增强半透明水印）、长图头尾边缘条带采样、动图抽帧、尺寸比例检测与相似图 dHash 聚类，无需任何云端 API 或 GPU。
- **广告扫描记录中心**：升级双视图记录窗口（「扫描批次记录」左表右详抽屉 + 「已扫描文件夹台账」去重聚合），保留最近 300 次扫描的完整路径、识别通道、命中样本与处置回写，支持按命中状态筛选、多选或 `Delete` 键批量删除、台账右键菜单与回车打开目录、仅导出当前筛选结果 CSV，并可一键将历史目录加入扫描或送去画质对比。
- **多文件夹图片画质与内容对比**：支持添加 2 个或多个同内容不同画质的图片文件夹（自动拦截父子包含目录），执行多重指纹向量化匹配、多档对齐清晰度评估、疑似假高清放大按需取证及缺页/色差/广告污染预警；内置高速二进制独立对比特征缓存、快速抽样与全量精算双模式，提供综合保留决策（支持右键恢复推荐方案）、双行自适应工具栏的逐图 PK 画布（支持「互换」「保持缩放」、放大态 `Esc` 优先复位、高倍自动加载原图细节、异画幅平滑平移、目录内重复图并排对比与方向键切组）、后台独有图按子目录结构补全复制，支持后台导出含独有/异常/重复图清单的 HTML / Markdown / CSV 报告及带非图片文件警示和父子防线的可恢复隔离处置。
- **证据可解释、先审后处**：在工作台右侧实时查看预览图、文件大小与分辨率、命中原因、规则总分、二维码/链接详情与 OCR 原文摘录，支持按结论（广告 / 疑似 / 异常）与具体原因快速过滤。
- **安全可逆的处置链路**：默认采用「隔离」而非直接删除，跨盘安全迁移至目标盘根目录 `_广告隔离`，写入清单与前置操作日志，并支持一键撤销最近一次隔离，或在隔离区管理中按关键词搜索、快捷打开隔离目录、清理失效记录、仅全选可见项并批量恢复。
- **面向大相册的性能与内存优化**：采用 `os.scandir` 快速枚举文件、大图低内存受限解码与 EXIF 方向对齐；超长图单次解码复用居中段、纯色图快速跳过、暗底反色二维码定向区域检测、水印检测剔除大块亮底背景、短高横条优先快速通道与批量 SQLite 缓存写入，在保持识别精度的同时显著提升扫描速度与界面响应；缓存按 `(文件路径, 配置哈希)` 隔离，调整规则后自动重算并清理过期记录。
- **Apple 液态玻璃双栏工作台**：基于 PySide6 与 QFluentWidgets 全新重构，融合真实背景模糊折射、轻量化四光源环境漫射光网、顶部镜面高光线与穿透子控件的全局光标动态高光，统一右键菜单、悬浮提示与支持四边/四角拖拽缩放及最大化的弹窗体系；提供深浅主题切换、4 套全 WCAG 2.1 AA 高对比度色板（液态暖瓷 `atelier`、冰晶晴空 `slate`、清岚玉露 `sage`、星际曜黑 `obsidian`）、3 档卡片密度、多尺寸抗锯齿应用图标、平滑滑动双层高光指示器、增强命令面板（`Ctrl+K`）以及 Lightbox 全屏大图审阅。

## 识别与判定机制

扫描引擎在 `ad_filter.py` 中对每张图片按预设与自定义规则并行评分，再与白名单和阈值核对，最终输出「广告」「疑似」「正常」或「异常」结论：

```mermaid
flowchart LR
    A["图片遍历 (os.scandir)"] --> B{"多配置缓存命中? (path + cfg_hash)"}
    B -- 命中 --> H["输出缓存结论"]
    B -- 未命中 --> C["EXIF 对齐 & 受限 RGB 解码"]
    C --> D1["二维码通道 (OpenCV / pyzbar / 滑窗)"]
    C --> D2["OCR 通道 (RapidOCR 逐行独立评分)"]
    C --> D3["尺寸比例 & 长图边缘条带 / 动图抽帧"]
    C --> D4["相似图 dHash 聚类 (可选)"]
    D1 --> E["白名单过滤 & 规则总分汇总"]
    D2 --> E
    D3 --> E
    D4 --> E
    E --> F["写入 SQLite 缓存 & 历史记录"]
    F --> G["进入审查工作台 (广告 / 疑似 / 异常)"]
```

| 识别通道 | 覆盖场景与能力说明 | 关键策略 |
| --- | --- | --- |
| **二维码识别** | 识别画面中的推广二维码、导流链接与小程序码 | 结合 OpenCV、pyzbar 与多尺度滑窗 ROI，新增暗底反色白码识别；支持提取含链接与裸域名二维码细节，区分有效引流与纯文本码 |
| **本地文字 OCR** | 识别中文、英文、日文推广文案与引流口令 | 基于 RapidOCR (ONNX Runtime) 离线推理；按单行独立匹配关键词与正则权重，防止跨行误拼接；提亮笔画专治半透明水印并仅识别有效文字区域，超长竖图自动补采头尾边缘与中段清晰片段 |
| **动图与尺寸规则** | 捕获 GIF / WebP 动图夹带广告及极端尺寸贴片 | 动图多帧采样检测；支持小图标、极端长宽比横幅/竖幅与超长拼接图权重规则 |
| **相似图聚类（可选）** | 收拢批量下载中重复出现的多份同款推广图 | 基于 dHash 计算感知距离并标记相似组（`⟲N`），方便一键整组勾选复核 |
| **白名单放行** | 保护特定命名规则或目录中的正常素材 | 命中白名单关键词或正则时直接抑制广告加分，降低特定图集误报 |

## 快速上手

### 方式一：直接下载便携版 EXE（推荐）

前往 [GitHub Releases](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest) 下载最新的 **`AdImageFilter-Windows-x64.exe`**（本地源码打包产物为 **`广告图过滤.exe`**），放到任意可写目录后双击即可运行，无需安装 Python 或额外运行库。

> [!TIP]
> **离线与按需检查更新**：软件启动和扫描全程不连网。仅当你在「关于」窗口主动点击检查更新时，才会向 GitHub Release API 请求版本号与发行说明摘要（私有环境或限流时可通过环境变量 `ADFILTER_GITHUB_TOKEN` 或系统 Git 凭据辅助访问）。

### 方式二：从源码运行（Windows 10 / 11 + Python 3.10+）

```powershell
git clone https://github.com/ElmaTony/Ad-Image-Filter-GUI.git
cd Ad-Image-Filter-GUI
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python ad_filter.py  # 或 python ad_filter_gui.py
```

### 四步完成一次批量清理

| 步骤 | 在工作台中的操作 | 说明 |
| --- | --- | --- |
| **1. 添加目录** | 点击左上角「添加文件夹」或直接拖拽文件夹到窗口 | 支持多目录同时纳入审查；顶部文件夹标签栏支持单项移除或折叠收纳 |
| **2. 开始扫描** | 点击「开始扫描」 | 实时展示扫描进度与阶段状态，大目录收集阶段也可即时暂停或取消；已有缓存的文件在配置未变更时直接秒出结果 |
| **3. 复核证据** | 切换「全部待审 / 广告 / 疑似 / 异常」与原因下拉框 | 右侧栏展示预览图、文件大小与分辨率、规则得分、具体命中项与 OCR 文本；可双击或点击「大图」进入 Lightbox 核验 |
| **4. 安全处置** | 确认勾选列表后选择「隔离 / 回收站 / 删除」并执行 | 推荐优先使用「隔离」；如发现误判，可在底部栏点击「撤销处置」或前往「隔离区」恢复 |

## 工作台与快捷键

### 主题色板、密度与全局命令

- **外观与主题**：通过顶部「主题」按钮即时切换浅色 / 深色模式，在「设置」中可选 **`atelier`**（液态暖瓷）、**`slate`**（冰晶晴空）、**`sage`**（清岚玉露）、**`obsidian`**（星际曜黑）四套液态玻璃色板；在 Windows 11 原生环境中自动启用圆角与沉浸式窗体材质，配套悬浮玻璃面板与滑动指示器。
- **卡片密度**：筛查栏支持一键切换 **`密`**（`compact`）、**`中`**（`standard`）、**`大`**（`large`）三种网格尺度，适配不同分辨率显示器。
- **规则、目录与跨机配置**：在「规则」编辑器中可增删关键词、正则表达式、白名单与各维度阈值，各页支持一键恢复默认并导出 / 导入 JSON；在「设置」中可直接微调尺寸比例、OCR 判定线与使用键盘管理待扫目录。

### 常用快捷键

| 快捷键 | 适用界面 | 功能说明 |
| --- | --- | --- |
| `Ctrl+K` | 主工作台 | 打开命令面板（`CDSCommandPalette`），支持空格分词检索命令与快捷键提示，关闭后自动归还焦点 |
| `Esc` | 搜索框 / 弹窗 | 有输入时一键清空并立即刷新；搜索框为空时在工作台交还焦点给网格，在弹窗内再关闭窗口 |
| `Ctrl+Z` | 主工作台 / 搜索框 | 主工作台撤销最近一次「隔离」批量处置；搜索框聚焦时正常执行文本撤销 |
| `Ctrl+C` | 扫描历史 | 复制当前选中扫描记录的摘要信息 |
| `Space` | 主工作台 / 大图 | 勾选或取消勾选当前选中的图片 |
| `←` / `→` / `↑` / `↓` | 主工作台 | 在审查网格卡片间移动焦点并同步刷新右侧详情 |
| `Enter` / `Double Click` | 主工作台 | 打开当前选中图片的 Lightbox 全屏大图预览 |
| `A` / `K` | 主工作台 / 大图 | 快速将当前图片标记为「广告」或「本次保留」 |
| `Delete` | 主工作台 / 隔离区 | 主工作台执行处置；隔离区或规则编辑器中删除当前选中项 |
| `Ctrl+A` | 主工作台 / 隔离区 | 全选 / 取消全选当前可见条目 |
| `Double Click` / `F5` | 隔离区 / 扫描历史 | 隔离区支持双击预览、右键菜单与 `F5` 刷新；扫描历史支持双击或右键复制摘要 |
| `←` / `→` / `PageUp` / `PageDown` / `Home` / `End` / `Esc` | Lightbox 大图 | 切换上一张 / 下一张、跳转首尾图片，或退出全屏预览 |
| `+` / `-` / `0` / `F` | Lightbox 大图 | 键盘放大、缩小、重置 100% 适配，或切换纯净查看 |
| `鼠标滚轮` / `拖拽` | Lightbox 大图 | 自由缩放与平移查看图片细节与角落小二维码（缩放态显示抓手光标） |

## 隐私与本地数据

- **零图片上传**：所有图像解码、二维码识别、RapidOCR 识别与相似度哈希全部在本地内存和磁盘完成，不向外部服务器上传任何图片内容或文件路径。
- **便携式数据落盘**：应用默认在当前工作目录（或便携版可执行文件同级目录）读写以下 4 个本地文件，**不会被包含在 Git 仓库版本控制中**：
  - `ad_filter_config.json`：主题、色板、密度、扫描性能与自定义规则配置
  - `ad_filter_cache.db`：SQLite 扫描缓存数据库，按 `(path, cfg_hash)` 存储判定结果，支持自动清理陈旧条目
  - `ad_filter_history.json`：历史扫描摘要与目录统计记录
  - `ad_filter_log.jsonl`：处置与恢复操作记录日志（JSON Lines）
- **可追溯隔离区**：选择「隔离」时，文件会连同原始目录结构与清单（`manifest.json`）写入目标磁盘根目录的 `_广告隔离`，并在写入前加锁及记录前置恢复日志（`.ad-filter-journal.jsonl`），确保断电或并发操作下仍具备恢复依据。

## 开发与构建指南

### 常用测试与验证命令

```powershell
# 1. 引擎自检与冒烟验证
python ad_filter.py --selftest
python ad_filter.py --smoke

# 2. 完整单元测试套件
python -m unittest discover -s tests -p "test_*.py" -v

# 3. 无头 GUI 功能、UI 像素审计与识别准确率基准测试
python ad_filter.py --gui-test
python tests/audit_ui.py
python tests/test_accuracy.py
python tests/test_e2e.py
python tests/benchmark_scan.py
```

引擎内置参数说明（`ad_filter.py`）：`--selftest`（单元测试自检）、`--gui-test`（GUI 烟雾与交互测试）、`--smoke`（扫描管线冒烟测试）、`--bench`（扫描性能基准）、`--make-fixtures`（生成临时合成测试图集）。测试与预览详情可参阅 [tests/README.md](tests/README.md)。

### 打包 Windows 单文件 EXE

安装打包依赖并执行内置构建脚本（版本号统一由根目录 [VERSION](VERSION) 驱动）：

```powershell
pip install -r requirements-build.txt
.\scripts\build.ps1
```

脚本会通过 PyInstaller 生成单文件可执行程序 `广告图过滤.exe` 到项目根目录，并自动注入版本信息与 `assets/icon.ico` 图标。版本管理与发布脚本位于 `scripts/version.ps1` 与 `scripts/publish.ps1`。

### 仓库核心结构

```text
ad-filter-gui/
├── ad_filter.py           # 扫描引擎：4 通道识别、白名单、边缘/动图采样、SQLite 多配置缓存、隔离与日志
├── ad_filter_gui.py       # 主应用控制器：缩略图加载、网格列表、LightBox 大图、规则/设置/扫描记录/隔离弹窗
├── folder_compare.py      # 多文件夹对比引擎：多重指纹配对、对齐尺度清晰度评估、假高清取证、报告导出与安全处置
├── compare_ui.py          # 画质对比窗口：综合保留决策、同步缩放逐图 PK 画布、独有与异常图核查界面
├── workbench_ui.py        # 工作台主结构与响应式适配：分类筛选、密度切换、双栏布局与字体配置
├── dialog_ui.py           # 弹窗体系与主题刷新：WorkbenchDialog、AboutDialog、NoticeDialog
├── glass_engine.py        # Apple 光学玻璃渲染引擎：模糊折射、环境光网、动态高光与原生窗体属性
├── cds_tokens.py          # 设计系统 Token：4 套液态玻璃色板 × 深浅双主题与 3 档卡片密度规格
├── cds_widgets.py         # 通用组件：磨砂空状态视图、玻璃折射 Toast 提示、增强 Ctrl+K 命令面板
├── cds_layouts.py         # 固定工作台布局管理器（LayoutManager）
├── icon_embed.py          # 内嵌 Base64 应用图标资源
├── update_check.py        # GitHub Release 按需检查更新模块
├── assets/                # 应用图标资源（icon.png / icon.ico）
├── scripts/               # 版本、PyInstaller 打包与 GitHub 发布脚本（build.ps1 / publish.ps1 / version.ps1）
├── tests/                 # 单元测试、准确率基准、端到端与 UI 审查脚本
├── docs/                  # 预览截图、工作台规范与各阶段审查/基准报告
├── VERSION                # 当前语义化版本号（如 1.17.0）
├── FEATURE_INVENTORY.md   # 功能清单与模块职责对照
├── RELEASE_NOTES.md       # 面向用户的版本发行说明
└── AGENTS.md              # 项目构建、测试隔离与交付规范
```

---

<div align="center">

基于 **[CC BY-NC 4.0](LICENSE)** 开源发布（署名-非商业性使用） · 欢迎通过 [Issues](https://github.com/ElmaTony/Ad-Image-Filter-GUI/issues) 反馈误判样本或优化建议

</div>
