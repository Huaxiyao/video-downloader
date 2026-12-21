# -*- coding: utf-8 -*-
"""Android APK（Chaquopy）入口桥接模块。

由 Kotlin 侧 DownloaderService 在后台线程调用：
1. 在导入 downloader / server 前配置可写沙盒路径、静态资源目录、libffmpeg.so 与 LD_LIBRARY_PATH；
2. 挂接下载完成（自动写入系统相册 MediaStore）与系统打开文件回调；
3. 启动本地 ThreadingHTTPServer 并返回实际监听端口。
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Any, Optional

_lock = threading.Lock()
_httpd: Any = None
_port: int = 0
_server_module: Any = None


def start_server(
    data_dir: str,
    download_dir: str,
    static_dir: str,
    native_lib_dir: str = "",
    preferred_port: int = 8765,
    bridge: Any = None,
) -> int:
    """启动内置 HTTP 服务（幂等），返回实际绑定的本地端口号。"""
    global _httpd, _port, _server_module

    with _lock:
        if _httpd is not None and _port > 0:
            return _port

        os.makedirs(data_dir, exist_ok=True)
        os.makedirs(download_dir, exist_ok=True)

        os.environ["VD_ANDROID_APP"] = "1"
        os.environ["VD_DATA_DIR"] = data_dir
        os.environ["VD_DOWNLOAD_DIR"] = download_dir
        os.environ["VD_STATIC_DIR"] = static_dir

        if native_lib_dir:
            ffmpeg_so = os.path.join(native_lib_dir, "libffmpeg.so")
            if os.path.isfile(ffmpeg_so):
                os.environ["VD_FFMPEG_PATH"] = ffmpeg_so
            # Android 链接器需要从 nativeLibraryDir 查找 libc++_shared.so
            cur_ld = os.environ.get("LD_LIBRARY_PATH", "")
            parts = [p for p in cur_ld.split(":") if p]
            if native_lib_dir not in parts:
                os.environ["LD_LIBRARY_PATH"] = ":".join([native_lib_dir, *parts])

        # 预留应用内 yt-dlp 热更新目录（如存在则优先于内置版本加载）
        override_dir = os.path.join(data_dir, "yt_dlp_override")
        if os.path.isdir(override_dir) and override_dir not in sys.path:
            sys.path.insert(0, override_dir)

        import downloader
        import server

        if bridge is not None:
            if hasattr(bridge, "onDownloadComplete"):
                downloader.set_on_download_complete_hook(
                    lambda path: bridge.onDownloadComplete(str(path))
                )
            if hasattr(bridge, "onRevealFile"):
                server.set_reveal_file_hook(lambda path: bridge.onRevealFile(str(path)))

        httpd = server.create_server("127.0.0.1", int(preferred_port))
        bound_port = int(httpd.server_address[1])

        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        _httpd = httpd
        _port = bound_port
        _server_module = server
        return _port


def get_task_file_path(task_id: str) -> str:
    """根据 task_id 返回已下载文件的绝对路径（供 Android 原生保存到相册/打开使用）。"""
    if _server_module is None or not task_id:
        return ""
    task = _server_module.manager.get_task(task_id)
    if task and task.output_path and os.path.isfile(task.output_path):
        return str(task.output_path)
    return ""


def stop_server() -> None:
    """停止内置 HTTP 服务。"""
    global _httpd, _port
    with _lock:
        if _httpd is not None:
            try:
                _httpd.shutdown()
                _httpd.server_close()
            except Exception:
                pass
            _httpd = None
            _port = 0
