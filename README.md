<div align="center">

<img src="assets/icon.png" alt="广告图过滤图标" width="96" height="96">

# 广告图过滤 · Ad Image Filter GUI

**完全离线的 Windows 图片广告筛查与多文件夹画质对比工具**

[![Release](https://img.shields.io/github/v/release/ElmaTony/Ad-Image-Filter-GUI?color=D97757&label=Release)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4)](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)](requirements.txt)
[![License](https://img.shields.io/badge/License-CC%20BY--NC%204.0-4B8B3B)](LICENSE)

**简体中文** · [English](README.en.md)

[主要功能](#主要功能) · [快速开始](#快速开始) · [快捷键](#快捷键) · [隐私与数据](#隐私与数据) · [开发与打包](#开发与打包)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/workbench-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/workbench-light.png">
  <img src="docs/screenshots/workbench-light.png" alt="广告图过滤工作台预览" width="960">
</picture>

</div>

---

批量下载图包、漫画或相册时，文件夹里常常混入二维码引流图、推广横幅、半透明水印，或是同时留着好几套画质不一的压缩版本。

**广告图过滤**将本地识别引擎与直观的审查工作台结合在一起：所有分析都在本机离线完成，筛出的每一张图都附带清晰证据，先确认再隔离，随时可一键撤销。

## 主要功能

- **多通道离线识别**
  自动检测二维码（含深色背景反色白码）、本地 OCR 推广文案与半透明水印、极端尺寸横幅、超长竖图头尾与中段、动图多帧以及相似推广图聚类；无需云端接口或独立显卡，并支持自定义规则与白名单。
- **证据透明，先审后处**
  待审图片以网格墙集中展示，右侧栏同步显示缩略图、分辨率与体积、判定得分、具体命中原因、二维码内容及 OCR 原文，双击可进入全屏大图缩放核验。
- **默认隔离，随时撤销**
  处置默认将图片安全移入目标盘根目录 `_广告隔离` 并记录清单，支持底部一键撤销或打开「隔离区」搜索还原；也可按需切换为系统回收站或永久删除。
- **多文件夹画质与内容对比**
  放入 2 个及以上同内容相册，自动完成图片配对、真高清与假放大识别，以及缺页、损坏和广告污染检测；支持左右同步缩放逐图 PK、后台补全独有图、导出 HTML / Markdown / CSV 报告，并可安全隔离低画质目录。
- **扫描记录与个性化外观**
  内置「扫描记录」中心（批次明细与已扫描目录台账），一键将历史目录再次加入扫描或送去画质对比；提供 4 套浅色/深色主题色盘、3 档卡片密度与 `Ctrl+K` 快捷命令面板。

## 快速开始

### 下载便携版（推荐）

前往 [GitHub Releases](https://github.com/ElmaTony/Ad-Image-Filter-GUI/releases/latest) 下载最新的 **`AdImageFilter-Windows-x64.exe`**，放入任意可写文件夹双击即可运行，无需安装 Python 或额外依赖。

### 四步完成清理

| 步骤 | 操作 | 说明 |
| --- | --- | --- |
| **1. 添加目录** | 点击「添加文件夹」或直接将文件夹拖入窗口 | 支持同时添加多个目录，可随时移除 |
| **2. 开始扫描** | 点击「开始扫描」 | 支持随时暂停与取消；未改动的图片二次扫描直接命中本地缓存 |
| **3. 复核结果** | 切换「全部待审 / 广告 / 疑似 / 异常」与筛选条件 | 在右侧详情栏核对证据，或双击打开全屏大图放大查看 |
| **4. 安全处置** | 勾选需要处理的图片并点击执行 | 推荐默认使用「隔离」，误判可一键撤销或从隔离区恢复 |

### 从源码运行（Windows 10 / 11 + Python 3.10+）

```powershell
git clone https://github.com/ElmaTony/Ad-Image-Filter-GUI.git
cd Ad-Image-Filter-GUI
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python ad_filter.py
```

## 快捷键

| 快捷键 | 场景 | 说明 |
| --- | --- | --- |
| `Ctrl+K` | 主工作台 | 打开快捷命令面板 |
| `Space` | 主工作台 / 大图 | 勾选或取消勾选当前图片 |
| `A` / `K` | 主工作台 / 大图 | 快速标记为「广告」或「本次保留」 |
| `Enter` / `双击` | 主工作台 | 打开全屏大图查看器 |
| `方向键` / `PageUp` / `PageDown` | 主工作台 / 大图 | 切换图片与快速翻页 |
| `Ctrl+A` / `Delete` / `Ctrl+Z` | 主工作台 | 全选当前可见项 / 执行处置 / 撤销上次隔离 |
| `+` / `-` / `0` / `F` / `Esc` | 全屏大图 | 缩放 / 复位 / 纯净查看 / 关闭大图 |
| `0` / `1` / `2` / `4` / `[` / `]` | 画质对比 PK | 切换缩放倍率与上一组/下一组对比图（放大时按 `Esc` 先还原缩放） |

## 隐私与数据

- **零图片上传**：所有图像解码、二维码识别、文字识别与画质对比均在本地完成，不会向任何服务器发送图片或目录信息。
- **按需检查更新**：软件启动和扫描全程不连网，仅当你在「关于」中主动点击检查更新时，才会请求 GitHub Releases 获取最新版本号。
- **便携本地数据**：程序仅在同级目录生成以下 4 个文件，方便备份或随文件夹迁移：
  - `ad_filter_config.json`：界面主题、扫描选项与自定义规则
  - `ad_filter_cache.db`：本地扫描与画质对比缓存
  - `ad_filter_history.json`：最近 300 次扫描记录与目录统计
  - `ad_filter_log.jsonl`：隔离、恢复与删除操作日志

## 开发与打包

### 打包单文件 EXE

```powershell
pip install -r requirements-build.txt
.\scripts\build.ps1
```

打包完成后会在根目录生成 `广告图过滤.exe`（版本号读取自 [VERSION](VERSION)），并自动清理构建临时目录。

### 常用测试命令

```powershell
python ad_filter.py --selftest
python ad_filter.py --gui-test
python -m unittest discover -s tests -p "test_*.py" -v
python tests/audit_ui.py
```

<details>
<summary>查看项目主要文件结构</summary>

```text
ad-filter-gui/
├── ad_filter.py        # 离线扫描引擎、规则判定、SQLite 缓存与安全隔离
├── ad_filter_gui.py    # 主窗口工作台、大图查看器及设置/规则/记录/隔离区弹窗
├── folder_compare.py   # 多文件夹画质与内容对比引擎及报告导出
├── compare_ui.py       # 画质对比界面与同步缩放逐图 PK 画布
├── workbench_ui.py     # 工作台布局与响应式适配
├── dialog_ui.py        # 弹窗框架与关于窗口
├── glass_engine.py     # 液态玻璃渲染与窗体外观引擎
├── cds_tokens.py       # 主题色盘与排版尺寸规范
├── cds_widgets.py      # 空状态、轻提示与快捷命令面板组件
├── update_check.py     # GitHub Release 按需更新检查
├── scripts/            # 打包与发布脚本（build.ps1 / publish.ps1 / version.ps1）
├── tests/              # 单元测试、准确率基准、端到端与 UI 审计脚本
└── VERSION             # 当前版本号
```

</details>

---

<div align="center">

基于 **[CC BY-NC 4.0](LICENSE)** 开源发布（署名-非商业性使用） · 欢迎在 [Issues](https://github.com/ElmaTony/Ad-Image-Filter-GUI/issues) 反馈问题或建议

</div>
