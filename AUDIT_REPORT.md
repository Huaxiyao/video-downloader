# video-downloader 工业级代码审计报告

审计范围：`downloader.py`、`server.py`、`static/`（index.html / app.js / styles.css）、`tests/`（4 模块 126 用例）。
基线：pytest 126 用例 125 通过 / 1 失败（时序相关 flaky）；覆盖率 downloader.py 85% / server.py 73% / 合计 81%。

严重级别定义：
- **高**：可稳定复现的缺陷、安全风险或数据损坏路径
- **中**：特定条件下的功能缺陷、竞态、误导性行为或可利用的输入面
- **低**：健壮性 / 性能 / 可维护性问题

---

## 一、并发锁与竞态条件

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| C1 | 高 | `server.py:283`（对应 `test_api.py::test_oversized_body_413`） | 请求体超过 `MAX_BODY_BYTES` 时不读取请求体直接响应 413 并断开连接；客户端仍在发送请求体，收到 RST 后读不到响应（WinError 10053）。是否失败取决于时序，实测 flaky | 已修复：响应前先排空（drain）请求体，超过硬上限（32MB）才直接断连 |
| C2 | 中 | `server.py:474-479` + `server.py:163-174` | `main()` 先用 `find_available_port` 探测端口再交给 `create_server`，两次绑定之间存在 TOCTOU 竞态；且 `create_server` 失败回退时再次调用 `find_available_port` 可能又选回同一端口 | 已修复：`create_server` 自行从首选端口起连续尝试绑定；`main()` 直接使用 server 实际端口 |
| C3 | 中 | `downloader.py:990-1007` | 取消/暂停与完成收尾的竞态：worker 捕获 `DownloadCancelled` 后无条件调用 `_cleanup_part_files` 并标记 cancelled——一旦新增"暂停"语义（保留 .part 断点），会把暂停任务当取消处理、删除已下载数据 | 已修复：收尾时按任务当前状态区分 cancelled / paused |
| C4 | 中 | `downloader.py:1013-1015` | `list_tasks()` 在持锁状态下对每个任务做 `os.path.isfile` 磁盘 I/O（`to_dict` 内）。任务接近内存上限（300）时，每 650ms 轮询都持锁做数百次 stat，放大进度回调的锁争用 | 已修复：锁内快照，锁外计算 `file_exists` |
| C5 | 低 | `downloader.py:880-905` | `progress_hook` 每次进度回调都抢全局 RLock（与并发槽位条件变量共用）。yt-dlp 分片下载时回调频率极高，属可接受的争用点，非死锁（RLock + Condition 设计正确） | 保留，注释说明 |
| C6 | 低 | `downloader.py:759-772` | 内存任务超限清理循环在持锁下遍历 `task_order`，最坏 O(n)；n≤300 可接受 | 保留 |

## 二、异常处理

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| E1 | 高 | `server.py:318-322 / 355-359` | `do_GET`/`do_POST` 只捕获 `ConnectionError`。静态文件读取、文件下载流、SSE（新增）等路径中的任何其他异常（PermissionError、UnicodeDecodeError 等）都会未捕获逃逸，BaseHTTPRequestHandler 打印堆栈且连接悬死 | 已修复：加兜底异常处理，响应未发出时回 500，堆栈记录到 stderr |
| E2 | 中 | `server.py:471` | 500 响应把内部异常原文 `f"服务器内部错误：{exc}"` 透给前端，可能泄漏本机路径等敏感信息 | 已修复：堆栈写 stderr，对外返回通用文案 + 错误码 `ERR_INTERNAL` |
| E3 | 中 | `downloader.py:599-604` | `_persist_history` 吞掉所有异常（磁盘满/权限错误时历史静默丢失，用户无感知） | 已修复：失败时向 stderr 输出警告 |
| E4 | 中 | `server.py:196-208` | `reveal_in_explorer` 在 Linux 上 `xdg-open` 不存在时 `Popen` 抛 `FileNotFoundError` 未捕获，路由返回 500 | 已修复：捕获 OSError 并向上抛出可读错误 |
| E5 | 低 | `downloader.py:811-813` | `.ytdl` 清理与 `.part` unlink 的 OSError 已静默处理，合理 | 保留 |

## 三、路径安全与非法文件名

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| P1 | 中 | `downloader.py:749-756` + `server.py:396-402` | `/api/download` 的 `meta` 字段未净化：`title`/`uploader`/`thumbnail`/`duration_text` 长度无上限、`thumbnail` 无协议校验，恶意/超长字符串会进入任务列表、`history.json` 与 UI | 已修复：`_sanitize_prefetched_meta` 截断长度并校验 thumbnail 为 http(s) |
| P2 | 中 | `downloader.py:550-567` | `save_settings` 对任意键执行 `str(value).strip()`，`cookie_mode`/`cookie_browser` 无白名单校验（非法值写入后到 yt-dlp 运行时才报错，报错难定位），raw cookie 无长度上限 | 已修复：枚举白名单校验 + 长度上限（cookie 2 万字符、路径 500 字符），非法值抛 ValueError → API 400 |
| P3 | 低 | `downloader.py:919` | 输出模板 `%(title).80B [%(id)s].%(ext)s` + `windowsfilenames: True` 已正确处理超长/非法文件名（`.80B` 按字节截断） | 已确认安全 |
| P4 | 低 | `server.py:238-264` | 静态服务用 `resolve() + is_relative_to` 防穿越，测试已覆盖 5 种绕过姿势 | 已确认安全 |
| P5 | 低 | `downloader.py:1038-1057` | `delete_task(delete_file=True)` 只删 `output_path` 与 `output_path + ".part"`，不清理 `.part-Frag001` 等分片残留与 `.ytdl` 文件 | 已修复：按 output_path 做同前缀 glob 清理 |
| P6 | 低 | `downloader.py:719-725` | 画质档位白名单 + `FORMAT_ID_REGEX` 校验完整；`build_format_selector("id:...")` 若被绕过上游直接调用无校验（format 表达式注入不构成路径风险） | 记录在案 |

## 四、断点续传

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| R1 | 中 | `downloader.py` 全局 | 只有"取消"（删除 `.part`）与"重试"（新建任务）：用户临时让出带宽必须取消，丢失已下载进度。缺"暂停（保留断点）/继续（断点续传重下）"状态机 | 已修复：新增 `paused` 状态 + `pause_task` + `/api/tasks/<id>/pause`，暂停保留 `.part`，重试/继续借助 `continuedl=True` 从断点续传 |
| R2 | 低 | `downloader.py:617` | `continuedl=True` 已显式开启，失败重试从 `.part` 继续；取消才清理临时文件——语义正确 | 已确认 |
| R3 | 低 | `downloader.py:585-587` | 重启后未完成任务标记 failed（"程序上次关闭时任务未完成"），重试可续传；新增 paused 状态重启后保留（属有意暂停，可续传） | 已确认并补充测试 |

## 五、资源句柄泄漏

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| L1 | 低 | `server.py:125-160` | `fetch_image_safe` 中 `resp.read()` 抛异常时 `resp` 未 close（连接泄漏） | 已修复：try/finally 关闭 |
| L2 | 低 | `server.py:306-314` | `_serve_downloaded_file` 写流出错（`ConnectionError`）后连接可能残留脏状态影响 keep-alive | 已修复：出错时置 `close_connection = True` |
| L3 | 低 | `downloader.py` worker 线程 | 全部 daemon 线程 + 槽位条件变量等待退出，进程退出不悬挂 | 已确认 |

## 六、前后端状态不同步

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| S1 | 中 | `server.py` / `static/app.js` | 纯 650ms 高频轮询：状态更新延迟最高 650ms，多标签页/长任务时请求量大；且后台标签页仍全速轮询 | 已修复：新增 SSE `/api/events` 推送（状态变化即推、12s 心跳），前端 EventSource 接入 + 自动降级回轮询；页面隐藏时降频 |
| S2 | 中 | `static/app.js:400-412` | 任务签名不含 `error` 文本与 `error_code`，错误信息变化时（重试后再次失败）DOM 不重建，错误卡片显示旧文案 | 已修复：签名纳入 `error_code` 与错误文本 |
| S3 | 低 | `static/app.js:3-13` | `state.slowPollTimer` 未在初始 state 声明（动态挂载属性） | 已修复 |
| S4 | 低 | `static/app.js:34-46` | Toast 无数量上限，批量失败时无限堆积遮挡界面 | 已修复：上限 5 条 |

## 七、错误码与用户可读报错

| # | 级别 | 位置 | 问题 | 处理 |
|---|------|------|------|------|
| X1 | 高 | `downloader.py:259` | `translate_error_message` 布尔优先级 bug：`"login" in low or "cookies" in low and "douyin" in low` 中 `and` 优先——任何含 "login" 的错误（含 B站登录提示）都会被翻译成抖音风控文案，误导用户 | 已修复：加括号，并重构为 `translate_error()` 返回 (文案, 错误码)，`translate_error_message` 保留兼容 |
| X2 | 中 | 全局 | 错误只有自由文本，无结构化错误码；前端只能靠正则猜测（`/cookie|风控|412|登录/`）决定是否展示「去配置 Cookie」 | 已修复：定义 `ERR_*` 错误码体系（见 `downloader.py` 顶部注释），任务携带 `error_code`，API 错误响应带 `code` 字段（保持 `error` 文本向后兼容） |
| X3 | 中 | `server.py` | API 错误响应无 code 字段，前端无法程序化区分错误类别 | 已修复：所有错误响应 `{"ok": false, "error": "...", "code": "ERR_..."}` |

## 八、其余确认项（无需改动）

- 并发槽位 `RLock + Condition` 结构正确，`notify_all` 唤醒点完整（取消/删除均会广播）。
- 图片代理：域名白名单 + IP 字面量拒绝 + DNS 解析结果内网校验（SSRF）+ 逐跳重定向校验 + 大小/类型限制，链条完整。
- `_load_history` 对损坏文件备份后空启动、`_load_settings` 同；均已有测试。
- 历史持久化 `HISTORY_KEEP_LIMIT=200` 与内存上限 300 清理逻辑正确。
- Cookie 四种模式构造 yt-dlp opts 的分支正确（测试已覆盖 file/raw 生成的 cookiefile）。

## 九、修复实施清单

**downloader.py**
1. 错误码体系 `ERR_*` + `translate_error()`（修复 X1 布尔优先级）
2. `paused` 状态机：`pause_task`、`cancel_task(keep_part=)`、worker 收尾按状态区分（C3、R1）
3. `_sanitize_prefetched_meta` 元数据净化（P1）
4. `save_settings` 白名单校验 + 长度上限（P2）
5. `list_tasks` 锁外计算 `file_exists`（C4）
6. 删除死代码 `_mark_task_finished`
7. `delete_task` 分片残留清理（P5）
8. `_persist_history` 失败告警（E3）
9. `DownloadTask.error_code` 字段

**server.py**
1. 请求体 drain 后再 413（C1）
2. do_GET/do_POST 全量兜底 + 500 通用文案（E1、E2）
3. 错误响应带 `code`（X3）
4. SSE `/api/events`（S1）
5. `create_server` 端口迭代绑定（C2）
6. `fetch_image_safe` try/finally（L1）
7. `reveal_in_explorer` OSError 保护（E4）
8. 文件下载流出错断连（L2）

**static/**
1. SSE 接入 + 轮询降级 + 页面隐藏降频（S1）
2. 暂停/继续按钮与状态展示（R1）
3. 批量粘贴解析面板（逐链接勾选）
4. 速度曲线 sparkline + 可视化进度
5. 错误卡片带错误码与分类引导（X2）
6. 快捷键（Ctrl+Enter/P/F/U、Esc、?）与帮助弹窗
7. Toast 上限、签名修复（S2/S4）
