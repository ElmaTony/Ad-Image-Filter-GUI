- 开源协议正式变更为 **CC BY-NC 4.0（署名-非商业性使用）**，同步更新「关于」窗口与软件版本属性中的协议说明。
- 新增隔离区管理关键词搜索（按文件名或原位置实时筛选），自动记住并切回通过浏览打开过的外部隔离目录，并在「全部还原」时自动跳过已丢失文件与给出明确提示。
- 优化大目录扫描控制：在枚举与去重文件阶段即可即时响应暂停与取消，并在取消扫描后立即锁定操作按钮，防止重复点击。
- 优化预览与查看大图体验：切换图片时立即清除上一张图残留（或使用已缓存缩略图瞬时占位），缩略图加载失败显示「无法预览」提示，大图窗口不再全局置顶、顶栏显示页码并避让按钮重叠、扩大并统一边缘翻页热区。
- 修复扫描完成或出错瞬间工作线程尚未退出导致按钮短暂锁死、批处理处置后剩余未处置图片的相似组被误清空、多通道复合命中（极端横条或无链接二维码叠加 OCR 弱词）分值偏低、非 UTF-8 编码二维码被忽略，以及命令面板点击禁用项、Toast 弹窗并发堆叠与 GitHub API 403 限流提示不准确的问题。
- 强化数据与配置健壮性：拦截空白正则与无效隔离目录配置、防跨盘移动同名冲突误删、支持自动创建缺失的日志目录，并防止对不存在的隔离目录建空文件夹。

---

- Changed the open-source license to **CC BY-NC 4.0 (Attribution-NonCommercial 4.0 International)**, updated across the About dialog and Windows executable metadata.
- Added real-time keyword search (by filename or original path) in Quarantine Management, persistent remembering of browsed external quarantine folders, and smart skipping of missing files during **Restore All**.
- Improved large-folder scan responsiveness with immediate pause and cancel support during directory enumeration and deduplication, plus instant cancel-button locking.
- Enhanced preview and Lightbox UX: switching items clears stale previews immediately (or shows cached thumbnails while decoding), failed thumbnails display a clear placeholder, and Lightbox no longer forces global always-on-top, shows page numbers without top-bar overlap, and aligns side navigation hit zones.
- Fixed a scan-completion race condition that could lock controls, preserved remaining similarity groups after partial disposal, fixed combined scoring when long banners or plain QR codes also match weak OCR keywords, prevented non-UTF-8 QR codes from being dropped, and fixed disabled Command Palette clicks, Toast stack caps, and GitHub 403 rate-limit error messages.
- Improved configuration and file-operation safety: rejected blank regex patterns, prevented accidental deletion on cross-volume move size collisions, ensured log parent directories are created automatically, and avoided creating empty quarantine directories when no records exist.
