# B站 & 抖音视频下载器（本地网页版 & Android APK）

<p align="center">
  <a href="https://github.com/Huaxiyao/video-downloader/actions/workflows/test.yml">
    <img src="https://github.com/Huaxiyao/video-downloader/actions/workflows/test.yml/badge.svg" alt="Tests" />
  </a>
  <a href="https://github.com/Huaxiyao/video-downloader/actions/workflows/build-apk.yml">
    <img src="https://github.com/Huaxiyao/video-downloader/actions/workflows/build-apk.yml/badge.svg" alt="Build APK" />
  </a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Android-APK_9.0%2B-3DDC84?logo=android&logoColor=white" alt="Android APK" />
  <a href="./LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-orange" alt="License: MIT" />
  </a>
</p>

基于 `Python` + `yt-dlp` + `ffmpeg` 构建的轻量级跨端本地视频下载工具（桌面浏览器 / Android 独立 APK / Termux），**零额外第三方 Web 依赖**，双击即可在浏览器中使用。

## 系统架构

```mermaid
flowchart LR
    CLIENT["Web UI / Android WebView (static/)"] -->|"REST & Range"| SRV["ThreadingHTTPServer (server.py)"]
    SRV -->|"SSE Real-time Progress"| CLIENT
    SRV --> MGR["Task Queue & State Machine (downloader.py)"]
    MGR -->|"Pause / Resume (.part) / Retry"| CORE["yt-dlp + ffmpeg"]
    MGR --> STORE["JSON Persistence (data/)"]
```

## 功能亮点

- **智能链接提取与剪贴板自动识别**：支持直接粘贴整段抖音/B站 App 分享口令、短链（`v.douyin.com` / `b23.tv`）、网页链接（含抖音 `modal_id` 链接）以及单独的 B站 `BV` / `av` 号；Android App 切回前台自动识别剪贴板链接并弹出「一键解析 / 一键下载」快捷条。
- **多P分集 / 合集解析与批量勾选**：支持「解析多P / 合集」展开完整分集列表，一键全选/反选批量下载；同时支持一次粘贴多条不同链接自动去重批量下单。
- **实时状态推送（SSE）与通知栏进度条**：任务状态通过 Server-Sent Events 实时推送到页面；Android 独立 APK 后台下载时在系统通知栏实时展示下载百分比、速度、剩余时间及合并状态，完成后点击通知直接调用播放器播放。
- **画质自由选择、字幕与高清封面下载**：支持先解析查看视频封面、时长与可选画质（最高画质 / 4K / 1080P / 720P / 480P），支持提取 `MP3` / `M4A` 音频、勾选同时下载中英文字幕（`.srt`）以及一键保存原图高清封面。
- **可视化进度与速度曲线**：进度百分比、已下载大小、实时速度、剩余时间一目了然；下载中的任务内联展示实时**速度曲线 sparkline**；ffmpeg 合并阶段有专属的动态进度条。
- **暂停 / 继续 / 重试状态机**：下载中可「暂停」——**保留 `.part` 断点**，点「继续下载」从断点续传；取消任务自动清理 `.part` 临时文件；失败任务一键重试。
- **内置 yt-dlp 热更新、存储清理与代理配置**：支持在设置面板一键在线检测并热更新 `yt-dlp` 纯 Python 内核（带域名白名单 + SHA256 校验 + 原子替换，无需重装 APK）；支持查看下载目录占用、一键清理残留分片/已存相册的私有缓存；支持自定义 `1~5` 并发数与 `HTTP / HTTPS / SOCKS5` 代理。
- **结构化错误码与可读报错**：所有失败原因翻译为中文并携带 `ERR_*` 错误码（如 `ERR_COOKIE_REQUIRED` / `ERR_NETWORK`），错误卡片按类别给出引导按钮（Android 端 Cookie 类错误一键弹出内置验证页并在导入后自动重试）。
- **历史记录搜索与筛选**：任务列表支持按标题 / 作者 / 文件名 / 链接关键词搜索，并按「进行中 / 已暂停 / 已完成 / 失败 / 已取消」状态筛选；计数徽章实时显示「匹配数 / 总数」。
- **键盘快捷键**：`Ctrl+Enter` 快速下载、`Ctrl+P` 解析、`Ctrl+F` 搜索、`Ctrl+U` 聚焦输入框、`Esc` 关闭面板、`?` 查看全部快捷键（带帮助弹窗）。
- **深浅色主题**：一键切换深色 / 浅色主题，本地记忆偏好。
- **灵活的 Cookie 配置**：手机 APK 支持内置页面「一键验证抖音 / 登录 B站」自动导入；电脑端支持无 Cookie、读取浏览器（Edge/Chrome/Firefox/Brave）、粘贴原始 Cookie 文本、导入 `cookies.txt`。
- **安全加固**：静态文件服务严格限定在 `static/` 目录内；封面图代理带图床域名白名单 + 内网地址（SSRF）防护 + 大小限制；`yt-dlp` 热更新强制 HTTPS + `files.pythonhosted.org` 白名单 + SHA256 + Zip Slip 防护；下载画质、代理协议、并发数与设置项均做白名单校验。

## 使用方法

### 电脑端（Windows / macOS / Linux）

1. 双击运行目录中的 `启动下载器.bat`（或在终端执行 `python server.py`）。
2. 浏览器会自动打开本地页面（默认 `http://127.0.0.1:8765`，端口被占用时会自动顺延）。
3. 粘贴单条视频链接 / 整段分享口令，或一次粘贴多条链接后使用「批量解析详情」勾选下载。
4. 下载文件默认保存在 `downloads/` 目录，可在页面右上角「设置 / Cookie」中修改保存文件夹。
5. 任务列表可用搜索框与状态下拉筛选历史记录；「清理已完成」一键移除已结束任务的记录。

### 安卓手机独立 APK（直接安装，无需 Termux）

1. 在手机浏览器打开仓库的 **GitHub Releases** 页面（`https://github.com/Huaxiyao/video-downloader/releases`），下载最新构建的 `video-downloader-arm64.apk` 并安装（支持 Android 9.0+ / 64 位设备）。
2. APK 内置 `Python 3.12` + `yt-dlp` + `ffmpeg`，支持 **剪贴板自动识别**、**B站 / 抖音「分享 → 更多 → 视频下载器」直达**、**内置网页一键验证抖音/登录B站 Cookie**、**后台通知栏实时进度条**与**点击通知直接播放**。
3. 视频下载完成后会自动同步到手机相册（`Movies/VideoDownloader`），音频同步到 `Music/VideoDownloader`，封面保存到 `Pictures/VideoDownloader`，字幕保存到 `Download/VideoDownloader`，并在 Android 10+ 上默认自动释放 App 私有副本，避免双倍占空间。
4. 若某天平台规则更新导致解析失败，直接在 App 右上角 **「设置 → 在线更新 yt-dlp 内核」** 即可热更新并重启生效，无需重新打包或重装 APK。

### 安卓手机本地运行（Termux，免装 APK / 随时热更新）

1. **安装 Termux**：请从 [F-Droid](https://f-droid.org/packages/com.termux/) 或 [Termux GitHub Releases](https://github.com/termux/termux-app/releases) 下载最新版（不要使用 Google Play 旧版本）。
2. **一键安装**：打开 Termux，粘贴以下任一命令回车执行（弹出存储权限时点「允许」）：

   ```bash
   pkg install -y curl && curl -fsSL https://raw.githubusercontent.com/Huaxiyao/video-downloader/main/termux/install.sh | bash
   ```

   如果已经手动克隆了仓库，也可以直接运行：

   ```bash
   bash termux/install.sh
   ```

3. **日常使用**：
   - 在 Termux 里输入 `vd` 即可后台启动下载器（自动申请防休眠锁）并拉起手机浏览器。
   - **分享直达**：在 **B站 / 抖音 App** 里看到想下载的视频，直接点 **「分享 → 更多 → Termux」**，会自动唤醒下载器并把链接填好（如需分享后直接自动开下，可在 `~/.bashrc` 加入 `export VD_SHARE_AUTO=download`）。
   - **添加到主屏幕**：在手机 Chrome 打开页面后点菜单 → **「添加到主屏幕」**，即可像原生 App 一样打开。
   - **保存位置**：授权存储后默认保存到 `手机存储 / Movies / VideoDownloader`（可在设置中一键切换为 `Download` 目录），也支持在网页内直接「在线播放」或「保存到手机」。
   - **可选相册自动刷新**：安装 `Termux:API` App 并在 Termux 运行 `pkg install -y termux-api`，视频下载完成后会自动通知安卓系统相册立即显示。
   - **常用命令**：`vd` 启动并打开网页 / `vd stop` 停止服务 / `vd status` 查看状态 / `vd update` 一键更新代码与 `yt-dlp` / `vd log` 查看日志。

## 运行测试

```bash
pip install pytest pytest-cov
python -m pytest tests/
```

测试全部使用 Mock 替身（`tests/fakes.py` 中的 `FakeYoutubeDL`）替代 yt-dlp，不访问真实外网、不写入真实下载数据。覆盖：非法输入边界、网络超时回退、重试与错误码翻译、并发队列上限、任务取消/暂停竞态、断点续传清理、文件持久化恢复、图片代理 SSRF 防护、SSE 推送与轮询状态一致性、批量并发压力、原始 socket 边界、HTTP `Range` 分片播放/续传、Termux / Android APK 环境适配以及全部 HTTP API 错误码。

运行覆盖率报告：

```bash
python -m pytest tests/ --cov=downloader --cov=server --cov-report=term-missing
```

## 工程审计

`AUDIT_REPORT.md` 记录了一次完整的工业级代码审计：并发锁与竞态、异常处理、路径安全、断点续传、资源句柄泄漏、前后端状态同步共 30+ 项逐条核查，中高风险项已全部修复（含进度回调覆盖暂停状态的竞态、413 响应导致的客户端连接中断、布尔优先级导致的错误提示错乱等真实缺陷）。

## Cookie 小贴士

- **B站 1080P/4K**：B站未登录最高通常只提供 480P/720P，配置 B站 Cookie 后可解锁 1080P / 高码率 / 4K（取决于账号权限）。
- **抖音防风控**：抖音网页端常要求有效 Cookie；在 Windows 下若「读取浏览器」提示 Cookie 数据库被占用，或在安卓手机（APK / Termux）上使用，建议改用「粘贴 Cookie 文本」或导入 `cookies.txt` 方式。

## 目录结构

```
video-downloader/
├── downloader.py        # 核心引擎：链接提取、yt-dlp 调用、任务队列（取消/暂停/重试状态机）、移动端适配、持久化
├── server.py            # 本地 Web 服务（标准库 ThreadingHTTPServer + SSE 实时推送 + Range 续传，零额外依赖）
├── static/              # 前端页面（index.html / app.js / styles.css / manifest.webmanifest / icon.svg）
├── android/             # 独立 Android APK 工程（Kotlin + WebView + Chaquopy 内置 Python/yt-dlp + arm64 ffmpeg）
├── termux/              # 安卓 Termux 一键安装、后台控制（vd）与「分享 → Termux」直达脚本
├── .github/workflows/   # GitHub Actions 云端自动构建 Android APK 并发布到 Releases
├── tests/               # pytest 自动化测试（9 个测试模块，Mock yt-dlp 零外网依赖）
├── data/                # 运行时生成的设置与历史记录（settings.json / history.json）
├── downloads/           # 电脑端默认下载保存目录
├── requirements.txt     # Python 运行依赖清单
├── AUDIT_REPORT.md      # 工业级代码审计报告（问题清单与修复记录）
└── 启动下载器.bat        # Windows 双击启动（自动打开浏览器）
```

## 开源许可

本项目采用 [MIT License](./LICENSE) 开源。仅限个人学习与合法用途，请遵守对应平台服务条款与版权规范。
