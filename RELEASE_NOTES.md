- 修复隔离区存在未决冲突时继续操作可能丢失恢复记录的问题，修复扫描磁盘根目录系统保护文件夹出错及无效图片链接进入待审列表的问题。
- 修复带拍摄方向（EXIF）信息的图片在大图预览和相似图聚类中方向不一致的问题，并降低高分辨率普通照片的内存占用。
- 修复含普通 `HTTP` 文本的二维码被误判为引流链接，以及动图抽帧时后续空白帧覆盖首帧 OCR 识别文本的问题。
- 修复命令面板点击窗口其他区域无法关闭、主题切换渐变未显示、批量处置全部失败时状态指示仍显示绿色，以及拖动分割线或展开日志后列表边缘遮罩错位的问题。
- 修复列表右键「打开大图」与当前焦点不一致、仅看已选模式下在大图取消标记未即时同步、连续翻页动画闪烁及图片加载失败未显示原因的问题。
- 新增主工作台 `A` / `K` / `Ctrl+Z` 快捷操作、大图 `+` / `-` / `0` 键盘缩放与复位、扫描历史筛选统计与「清空历史」、常用隔离目录自动记忆以及规则校验错误自动定位。

---

- Fixed an issue where unresolved quarantine recovery records could be lost during subsequent operations, and prevented errors when scanning drive roots containing protected system folders or directory symlinks.
- Fixed EXIF orientation consistency in perceptual similarity clustering and reduced memory usage when decoding high-resolution non-strip photos.
- Fixed plain-text QR codes containing `HTTP` text being misclassified as promotional links, and prevented blank sampled frames in animated images from overwriting previously extracted OCR text.
- Fixed the Command Palette failing to close on outside clicks inside sub-widgets, the theme cross-fade overlay not appearing, misleading success status color when all batch items fail, and viewport gradient/empty-state overlays lagging behind splitter or log resizes.
- Fixed right-click **Open Lightbox** opening the wrong item, **View Selected** failing to sync when unmarking inside the Lightbox, rapid navigation animation flicker, and missing error details on failed image loads.
- Added `A` / `K` / `Ctrl+Z` shortcuts on the workbench grid, `+` / `-` / `0` keyboard zoom controls in Lightbox, dynamic filtered counts and **Clear History** in Scan History, automatic remembering of used quarantine folders, and auto-navigation to invalid rule rows on save.
