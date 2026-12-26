# -*- coding: utf-8 -*-
"""
B站 & 抖音视频下载器本地 Web 服务。
基于 Python 标准库 ThreadingHTTPServer，零额外依赖，双击启动脚本自动打开浏览器。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from downloader import (
    BASE_DIR,
    DownloadManager,
    detect_platform,
    extract_all_urls,
    extract_url_from_text,
    is_termux,
)


STATIC_DIR = Path(os.environ["VD_STATIC_DIR"]) if os.environ.get("VD_STATIC_DIR") else BASE_DIR / "static"
manager = DownloadManager()

# 请求体大小上限（防止超大请求占满内存）
MAX_BODY_BYTES = 2 * 1024 * 1024
# 超限请求体的排空上限：超过则不再读取，直接断开连接
MAX_DRAIN_BYTES = 32 * 1024 * 1024
# 图片代理响应大小上限
MAX_IMAGE_BYTES = 10 * 1024 * 1024
# SSE 推送参数：内部状态采样间隔与无变化时的心跳间隔
SSE_POLL_INTERVAL = 0.35
SSE_HEARTBEAT_SECONDS = 12.0
# 图片代理允许的图床域名后缀白名单（B站 / 抖音系）
IMAGE_HOST_SUFFIXES = (
    "hdslb.com",
    "biliimg.com",
    "bilibili.com",
    "douyinpic.com",
    "douyinstatic.com",
    "byteimg.com",
    "bytedance.com",
    "douyin.com",
    "amemv.com",
    "snssdk.com",
    "iesdouyin.com",
    "toutiao.com",
    "zjcdn.com",
)


class BodyTooLarge(Exception):
    """请求体超过大小限制。"""


class ApiError(Exception):
    """携带结构化错误码与 HTTP 状态码的业务异常。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁用 urllib 自动重定向，以便逐跳校验重定向目标域名。"""

    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> None:
        return None


def ensure_public_host(host: str) -> None:
    """校验域名不会解析到内网 / 环回地址（防 SSRF 探测内网）。"""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        raise ValueError(f"无法解析图片主机：{host}") from None
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            continue
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"图片主机解析到非公网地址：{ip}")


def validate_image_host(host: str) -> None:
    """图片域名必须在白名单内，且不允许直接使用 IP 地址。"""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("图片链接缺少主机名")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass  # 是普通域名，继续白名单校验
    else:
        raise ValueError("不允许直接使用 IP 地址加载图片")
    if not any(host == s or host.endswith("." + s) for s in IMAGE_HOST_SUFFIXES):
        raise ValueError(f"图片域名 {host} 不在允许列表内")


def _image_request_headers(parsed: urllib.parse.ParseResult) -> dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    }
    host = (parsed.hostname or "").lower()
    if "hdslb.com" in host or "bilibili.com" in host:
        headers["Referer"] = "https://www.bilibili.com/"
    elif "douyin" in host or "byteimg" in host or "bytedance" in host or "amemv" in host or "zjcdn" in host:
        headers["Referer"] = "https://www.douyin.com/"
    return headers


def fetch_image_safe(image_url: str, timeout: int = 10) -> tuple[bytes, str]:
    """
    带安全校验地拉取远程封面图：
    逐跳校验重定向目标（域名白名单 + 非内网地址），限制响应类型与大小。
    返回 (图片字节, Content-Type)；校验失败抛 ValueError，网络失败抛其他异常。
    """
    parsed = urllib.parse.urlparse(image_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 图片链接")

    current = image_url
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _ in range(4):
        p = urllib.parse.urlparse(current)
        validate_image_host(p.hostname or "")
        ensure_public_host(p.hostname or "")
        req = urllib.request.Request(current, headers=_image_request_headers(p))
        try:
            resp = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.status in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location") or ""
                if not loc:
                    raise ValueError("重定向响应缺少目标地址") from None
                current = urllib.parse.urljoin(current, loc)
                continue
            raise
        try:
            ctype = resp.headers.get("Content-Type", "image/jpeg")
            data = resp.read(MAX_IMAGE_BYTES + 1)
        finally:
            resp.close()  # 读取中途抛异常时也必须关闭，避免连接泄漏
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("图片超过大小限制")
        if not ctype.split(";")[0].strip().lower().startswith("image/"):
            raise ValueError("目标响应不是图片")
        return data, ctype
    raise ValueError("图片重定向次数过多")


def find_available_port(preferred_port: int = 8765, max_tries: int = 30) -> int:
    """优先绑定 preferred_port，如被占用则顺延寻找可用本地端口。"""
    for port in range(preferred_port, preferred_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def pick_folder_dialog(initial_dir: str) -> str:
    """在 Windows 下弹出系统原生文件夹选择框（调用 tkinter，不可用时返回空字符串）。"""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(
            title="选择视频下载保存文件夹",
            initialdir=initial_dir if os.path.isdir(initial_dir) else str(BASE_DIR),
        )
        root.destroy()
        return selected or ""
    except Exception:
        return ""


def open_browser_url(url: str) -> None:
    """自动在默认浏览器打开地址：Termux 优先使用 termux-open-url 拉起安卓浏览器。"""
    if is_termux():
        opener = shutil.which("termux-open-url")
        if opener:
            try:
                subprocess.Popen(
                    [opener, url],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                pass
    webbrowser.open(url)


def _parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """解析单个 HTTP Range 请求头（bytes=start-end）。

    无法识别多段 Range 时返回 None（回退整文件 200）；
    语法错误或越界时抛出 ValueError（返回 416）。
    """
    header = (range_header or "").strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec:
        return None
    if "-" not in spec:
        raise ValueError("Invalid byte range")
    if file_size <= 0:
        raise ValueError("Empty file cannot satisfy range")
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    if not start_s and not end_s:
        raise ValueError("Empty byte range")
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("Invalid suffix range")
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = file_size - 1 if not end_s else min(int(end_s), file_size - 1)
        if start < 0 or start >= file_size or start > end:
            raise ValueError("Byte range out of bounds")
    return start, end


_reveal_file_hook: Optional[Callable[[str], None]] = None


def set_reveal_file_hook(hook: Optional[Callable[[str], None]]) -> None:
    """注册文件打开回调（供 Android APK 通过系统 FileProvider 打开或分享文件）。"""
    global _reveal_file_hook
    _reveal_file_hook = hook


def reveal_in_explorer(path_str: str) -> None:
    """在系统文件管理器中打开目录或定位选中文件；失败抛出可读的 RuntimeError。"""
    target = os.path.normpath(path_str)
    try:
        if _reveal_file_hook is not None:
            if not os.path.exists(target):
                raise OSError(f"路径不存在：{target}")
            _reveal_file_hook(target)
        elif sys.platform == "win32":
            if os.path.isfile(target):
                subprocess.Popen(["explorer", "/select,", target])
            elif os.path.isdir(target):
                os.startfile(target)  # type: ignore[attr-defined]
            else:
                raise OSError(f"路径不存在：{target}")
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", target] if os.path.isfile(target) else ["open", target])
        elif is_termux():
            if not os.path.exists(target):
                raise OSError(f"路径不存在：{target}")
            opener = shutil.which("termux-open")
            if not opener:
                raise OSError("未检测到 termux-open，请直接点击「保存到手机」或前往相册/文件管理查看")
            subprocess.Popen([opener, target])
        else:
            folder = os.path.dirname(target) if os.path.isfile(target) else target
            subprocess.Popen(["xdg-open", folder])
    except OSError as exc:
        err = RuntimeError(f"无法在系统中打开该位置：{exc}")
        err.code = "ERR_REVEAL_FAILED"  # 供 API 层透传结构化错误码
        raise err from exc


class AppRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # 仅记录非轮询请求，避免刷屏
        if args and isinstance(args[0], str) and "/api/tasks" in args[0]:
            return
        super().log_message(format, *args)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, code: str, message: str, status: int) -> None:
        """统一错误响应结构：{"ok": false, "error": 可读文案, "code": 结构化错误码}。"""
        self._send_json({"ok": False, "error": message, "code": code}, status=status)

    def _drain_body(self, length: int) -> None:
        """排空超限请求体：不读完就响应会让客户端收到 RST 而读不到错误信息（WinError 10053）。"""
        remaining = min(length, MAX_DRAIN_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
        if length > MAX_DRAIN_BYTES:
            # 超出排空上限的恶意/异常请求：放弃读取，直接断开连接
            self.close_connection = True

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            raise ApiError("ERR_INVALID_REQUEST", "请求头 Content-Length 无效", 400) from None
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            self._drain_body(length)
            raise BodyTooLarge()
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        if not rel_path or rel_path == "/":
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        target = (STATIC_DIR / rel_path).resolve()
        # is_relative_to 严格限定在 static 目录内（startswith 会被同级目录名前缀混淆）
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        try:
            content = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".webmanifest":
            mime = "application/manifest+json"
        if not mime:
            mime = "application/octet-stream"
        if mime.startswith("text/") or mime in (
            "application/javascript",
            "application/json",
            "application/manifest+json",
        ):
            mime = f"{mime}; charset=utf-8"

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _proxy_image(
        self, image_url: str, download: bool = False, download_name: str = ""
    ) -> None:
        """代理 B站 / 抖音封面图（带域名白名单与内网防护），解决防盗链 403 问题；支持 ?download=1 保存原图。"""
        try:
            data, ctype = fetch_image_safe(image_url)
        except ValueError as exc:
            # send_error 的 reason 走 latin-1 无法编码中文提示，改用 JSON 响应
            self._send_json({"ok": False, "error": str(exc), "code": "ERR_IMAGE_FORBIDDEN"}, status=403)
            return
        except Exception:
            self._send_json(
                {"ok": False, "error": "Failed to load thumbnail", "code": "ERR_IMAGE_FETCH_FAILED"},
                status=502,
            )
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if download:
            ext = mimetypes.guess_extension(ctype.split(";")[0].strip().lower()) or ".jpg"
            if ext == ".jpe":
                ext = ".jpg"
            safe_stem = "".join(
                ch if ch not in '\\/:*?"<>|\r\n' else "_" for ch in (download_name or "cover")
            ).strip(" ._")[:64] or "cover"
            encoded = urllib.parse.quote(f"{safe_stem}{ext}")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded}")
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def _serve_downloaded_file(self, task_id: str, inline: bool = False) -> None:
        task = manager.get_task(task_id)
        if not task or not task.output_path or not os.path.isfile(task.output_path):
            self.send_error(HTTPStatus.NOT_FOUND, "Downloaded file not found")
            return

        file_path = Path(task.output_path)
        file_size = file_path.stat().st_size
        mime, _ = mimetypes.guess_type(str(file_path))
        encoded_name = urllib.parse.quote(file_path.name)
        disposition = "inline" if inline else "attachment"

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK
        if range_header:
            try:
                parsed_range = _parse_byte_range(range_header, file_size)
            except ValueError:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parsed_range is not None:
                start, end = parsed_range
                status = HTTPStatus.PARTIAL_CONTENT

        content_length = max(0, end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header(
            "Content-Disposition",
            f"{disposition}; filename*=UTF-8''{encoded_name}",
        )
        self.end_headers()
        if content_length == 0:
            return
        try:
            with file_path.open("rb") as fh:
                if start > 0:
                    fh.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (ConnectionError, BrokenPipeError):
            # 客户端中途断开：响应不完整，连接状态不可信，必须关闭而非复用
            self.close_connection = True

    def _stream_events(self) -> None:
        """SSE 任务状态推送：状态变化即推送、定期心跳保活，客户端断开即结束。

        前端通过 EventSource 接收，断开后自动降级回轮询（见 static/app.js）。
        """
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        # SSE 响应体是无限流：请求头中的 Connection: close（urllib 等客户端默认携带）
        # 只表示"响应后不复用连接"，对流式响应不适用；忽略它，直到写失败（客户端断开）才结束
        self.close_connection = False
        last_payload = None
        last_sent = time.monotonic()
        try:
            while not self.close_connection:
                tasks = manager.list_tasks()
                payload = json.dumps({"ok": True, "tasks": tasks}, ensure_ascii=False)
                now = time.monotonic()
                if payload != last_payload:
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_payload = payload
                    last_sent = now
                elif now - last_sent >= SSE_HEARTBEAT_SECONDS:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_sent = now
                time.sleep(SSE_POLL_INTERVAL)
        except (ConnectionError, BrokenPipeError, OSError):
            pass  # 客户端断开连接，正常结束
        finally:
            self.close_connection = True

    # ---------- GET 路由 ----------

    def do_GET(self) -> None:
        try:
            self._route_get()
        except (ConnectionError, BrokenPipeError):
            pass  # 客户端提前断开连接
        except Exception:
            # 兜底：任何未预期异常都不允许悬死连接；堆栈进日志，对外只回通用文案
            traceback.print_exc()
            self._safe_send_internal_error()

    def _safe_send_internal_error(self) -> None:
        try:
            self.close_connection = True  # 响应可能已部分写出，连接状态不可信
            self._send_error_json("ERR_INTERNAL", "服务器内部错误，请查看服务端日志", 500)
        except Exception:
            self.close_connection = True

    def _route_get(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json({"ok": True})
            return

        if path == "/api/settings":
            self._send_json({"ok": True, "settings": manager.public_settings()})
            return

        if path == "/api/tasks":
            self._send_json({"ok": True, "tasks": manager.list_tasks()})
            return

        if path == "/api/storage":
            self._send_json({"ok": True, "storage": manager.get_storage_stats()})
            return

        if path == "/api/ytdlp/status":
            pub = manager.public_settings()
            self._send_json(
                {
                    "ok": True,
                    "version": pub.get("ytdlp_version", "unknown"),
                    "override_active": bool(pub.get("ytdlp_override_active", False)),
                }
            )
            return

        if path == "/api/events":
            self._stream_events()
            return

        if path == "/api/proxy-image":
            img_url = (query.get("url") or [""])[0]
            dl_flag = (query.get("download") or [""])[0] in ("1", "true")
            dl_name = (query.get("name") or [""])[0]
            self._proxy_image(img_url, download=dl_flag, download_name=dl_name)
            return

        if path.startswith("/api/file/"):
            task_id = path[len("/api/file/") :].strip("/")
            inline = (query.get("inline") or [""])[0] in ("1", "true")
            self._serve_downloaded_file(task_id, inline=inline)
            return

        self._serve_static(path)

    # ---------- POST 路由 ----------

    def do_POST(self) -> None:
        try:
            self._route_post()
        except (ConnectionError, BrokenPipeError):
            pass  # 客户端提前断开连接
        except Exception:
            traceback.print_exc()
            self._safe_send_internal_error()

    def _route_post(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except BodyTooLarge:
            # 请求体已在 _drain_body 中排空（或已断连），此刻响应客户端可以正常读到
            self._send_error_json("ERR_BODY_TOO_LARGE", "请求体过大", 413)
            return
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_error_json("ERR_INVALID_JSON", "请求 JSON 格式无效", 400)
            return
        except ApiError as exc:
            self._send_error_json(exc.code, str(exc), exc.status)
            return

        try:
            if path == "/api/extract":
                result = extract_url_from_text(body.get("text", ""))
                self._send_json({"ok": True, **result})
                return

            if path == "/api/extract-all":
                items = extract_all_urls(body.get("text", ""))
                self._send_json({"ok": True, "items": items})
                return

            if path == "/api/parse":
                include_playlist = bool(body.get("include_playlist", False))
                info = manager.parse_video(body.get("text", ""), include_playlist=include_playlist)
                self._send_json({"ok": True, "video": info})
                return

            if path == "/api/download":
                raw_text = body.get("text", "")
                quality = body.get("quality", "best")
                quality_label = body.get("quality_label", "")
                meta = body.get("meta")
                download_subtitles = bool(body.get("download_subtitles", False))
                task = manager.create_download_task(
                    raw_text=raw_text,
                    quality=quality,
                    quality_label=quality_label,
                    prefetched_meta=meta if isinstance(meta, dict) else None,
                    download_subtitles=download_subtitles,
                )
                self._send_json({"ok": True, "task": task.to_dict()})
                return

            if path == "/api/storage/cleanup":
                mode = str(body.get("mode", "temp") or "temp").strip()
                res = manager.cleanup_storage(mode=mode)
                self._send_json(
                    {"ok": True, **res, "storage": manager.get_storage_stats()}
                )
                return

            if path == "/api/ytdlp/check":
                try:
                    res = manager.check_ytdlp_update()
                except Exception as exc:
                    raise RuntimeError(f"检查内核更新失败：{exc}") from exc
                self._send_json({"ok": True, **res})
                return

            if path == "/api/ytdlp/update":
                force = bool(body.get("force", False))
                try:
                    res = manager.update_ytdlp(force=force)
                except ValueError:
                    raise
                except Exception as exc:
                    raise RuntimeError(f"更新 yt-dlp 内核失败：{exc}") from exc
                self._send_json(
                    {"ok": True, **res, "settings": manager.public_settings()}
                )
                return

            if path == "/api/settings":
                updated = manager.save_settings(body)
                self._send_json({"ok": True, "settings": manager.public_settings()})
                return

            if path == "/api/cookies-file":
                content = body.get("content", "")
                manager.save_cookies_txt(content)
                self._send_json({"ok": True, "settings": manager.public_settings()})
                return

            if path == "/api/choose-folder":
                selected = pick_folder_dialog(manager.settings.download_dir)
                if selected:
                    manager.save_settings({"download_dir": selected})
                self._send_json(
                    {
                        "ok": True,
                        "selected": selected,
                        "settings": manager.public_settings(),
                    }
                )
                return

            if path == "/api/open-download-dir":
                dl_dir = manager.settings.download_dir
                os.makedirs(dl_dir, exist_ok=True)
                reveal_in_explorer(dl_dir)
                self._send_json({"ok": True})
                return

            if path == "/api/tasks/clear":
                removed = manager.clear_finished_tasks()
                self._send_json({"ok": True, "removed": removed})
                return

            if path.startswith("/api/tasks/") and path.endswith("/cancel"):
                task_id = path[len("/api/tasks/") : -len("/cancel")].strip("/")
                ok = manager.cancel_task(task_id)
                self._send_json({"ok": ok})
                return

            if path.startswith("/api/tasks/") and path.endswith("/pause"):
                task_id = path[len("/api/tasks/") : -len("/pause")].strip("/")
                ok = manager.pause_task(task_id)
                self._send_json({"ok": ok})
                return

            if path.startswith("/api/tasks/") and path.endswith("/reveal"):
                task_id = path[len("/api/tasks/") : -len("/reveal")].strip("/")
                task = manager.get_task(task_id)
                if task and task.output_path and os.path.exists(task.output_path):
                    reveal_in_explorer(task.output_path)
                    self._send_json({"ok": True})
                else:
                    self._send_json({"ok": False, "error": "本地文件不存在或已被移动"}, status=404)
                return

            if path.startswith("/api/tasks/") and path.endswith("/delete"):
                task_id = path[len("/api/tasks/") : -len("/delete")].strip("/")
                delete_file = bool(body.get("delete_file", False))
                ok = manager.delete_task(task_id, delete_file=delete_file)
                self._send_json({"ok": ok})
                return

            self._send_json({"ok": False, "error": "未知接口", "code": "ERR_NOT_FOUND"}, status=404)
        except ApiError as exc:
            self._send_error_json(exc.code, str(exc), exc.status)
        except ValueError as exc:
            code = getattr(exc, "code", "ERR_INVALID_INPUT")
            self._send_error_json(code, str(exc), 400)
        except RuntimeError as exc:
            code = getattr(exc, "code", "ERR_PARSE_FAILED")
            self._send_error_json(code, str(exc), 422)
        except Exception:
            # 对外只回通用文案，避免泄漏内部路径等敏感信息；细节进服务端日志
            traceback.print_exc()
            self._send_error_json("ERR_INTERNAL", "服务器内部错误，请查看服务端日志", 500)


def create_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """创建 HTTP 服务；首选端口被占用时向后顺延尝试绑定，避免二次探测的竞态。

    传入 ``port=0`` 时直接由系统分配随机可用端口（测试场景）。
    """
    last_exc: OSError | None = None
    for candidate in range(port, port + 30):
        try:
            return ThreadingHTTPServer((host, candidate), AppRequestHandler)
        except OSError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="B站 & 抖音视频下载器本地 Web 服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="首选端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    port = server.server_address[1]
    url = f"http://{args.host}:{port}"

    print("=" * 56)
    print("  B站 & 抖音视频下载器已启动")
    print(f"  访问地址: {url}")
    print(f"  保存目录: {manager.settings.download_dir}")
    print("  按 Ctrl+C 可停止服务")
    print("=" * 56)

    if not args.no_browser:
        threading.Timer(0.6, lambda: open_browser_url(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
