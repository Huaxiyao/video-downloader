# -*- coding: utf-8 -*-
"""server.py 防御路径与辅助函数补测：异常兜底、drain 边界、reveal、pick_folder、main 参数。

全部使用 FakeYoutubeDL / monkeypatch / 原始 socket，无真实网络与浏览器副作用。
"""

import socket
import struct
import sys
import types
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server as server_mod  # noqa: E402

from conftest import request_api, wait_for_status  # noqa: E402
from fakes import FAKE, FakeImageOpener  # noqa: E402

BV = "BV1GJ411x7h7"
BV_URL = "https://www.bilibili.com/video/BV1GJ411x7h7"


# ---------- 网络辅助函数 ----------

class TestServerHelpers:
    def test_no_redirect_handler_returns_none(self):
        handler = server_mod._NoRedirectHandler()
        assert handler.redirect_request(None, None, 302, "found", None, "http://x/y") is None

    def test_image_request_headers_referer(self):
        bili = server_mod._image_request_headers(
            urllib.parse.urlparse("https://i0.hdslb.com/a.jpg")
        )
        assert bili["Referer"] == "https://www.bilibili.com/"
        douyin = server_mod._image_request_headers(
            urllib.parse.urlparse("https://p3-sign.douyinpic.com/a.jpg")
        )
        assert douyin["Referer"] == "https://www.douyin.com/"

    def test_validate_image_host_empty(self):
        with pytest.raises(ValueError, match="缺少主机名"):
            server_mod.validate_image_host("")

    def test_fetch_image_missing_hostname_rejected(self):
        with pytest.raises(ValueError, match="主机名"):
            server_mod.fetch_image_safe("http:///img.jpg")

    def test_ensure_public_host_non_ip_entries_skipped(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("not-an-ip", 0))],
        )
        # 无有效 IP 解析结果 → 不做内网拦截，也不报错
        server_mod.ensure_public_host("i0.hdslb.com")

    def test_fetch_image_redirect_missing_location(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        monkeypatch.setattr(
            server_mod.urllib.request, "build_opener",
            lambda handler=None: FakeImageOpener([("redirect", 302, "")]),
        )
        with pytest.raises(ValueError, match="缺少目标地址"):
            server_mod.fetch_image_safe("http://i0.hdslb.com/r.png")

    def test_fetch_image_http_error_reraised(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        err = urllib.error.HTTPError("http://i0.hdslb.com/x.png", 500, "boom", {}, None)
        monkeypatch.setattr(
            server_mod.urllib.request, "build_opener",
            lambda handler=None: FakeImageOpener([err]),
        )
        with pytest.raises(urllib.error.HTTPError):
            server_mod.fetch_image_safe("http://i0.hdslb.com/x.png")

    def test_find_available_port_falls_back_when_blocked(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocked_port = blocker.getsockname()[1]
        blocker.listen(1)
        try:
            port = server_mod.find_available_port(blocked_port, max_tries=1)
            assert port != blocked_port
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
        finally:
            blocker.close()

    def test_pick_folder_dialog_success(self, monkeypatch, tmp_path):
        picked = tmp_path / "chosen"

        fake_tk = types.ModuleType("tkinter")
        fake_tk.Tk = lambda: SimpleNamespace(
            withdraw=lambda: None, attributes=lambda *a: None, destroy=lambda: None
        )
        fake_tk.filedialog = SimpleNamespace(
            askdirectory=lambda **kw: str(picked)
        )

        monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
        monkeypatch.setitem(sys.modules, "tkinter.filedialog", fake_tk.filedialog)
        assert server_mod.pick_folder_dialog(str(tmp_path)) == str(picked)

    def test_pick_folder_dialog_import_error_returns_empty(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "tkinter", None)  # import 即失败
        assert server_mod.pick_folder_dialog("x") == ""

    def test_pick_folder_dialog_dialog_error_returns_empty(self, monkeypatch):
        fake_tk = types.ModuleType("tkinter")

        def boom():
            raise RuntimeError("no display")

        fake_tk.Tk = boom
        monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
        assert server_mod.pick_folder_dialog("x") == ""

    def test_reveal_in_explorer_windows_paths(self, monkeypatch, tmp_path):
        import os as os_mod

        calls = []
        monkeypatch.setattr(server_mod.sys, "platform", "win32")
        monkeypatch.setattr(server_mod.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
        f = tmp_path / "a.mp4"
        f.write_bytes(b"x")
        d = tmp_path / "dir"
        d.mkdir()

        server_mod.reveal_in_explorer(str(f))  # isfile → explorer /select
        assert calls and calls[-1][0] == "explorer"

        monkeypatch.setattr(
            os_mod, "startfile", lambda p: calls.append(("startfile", p)), raising=False
        )
        server_mod.reveal_in_explorer(str(d))
        assert calls[-1][0] == "startfile"

        with pytest.raises(RuntimeError, match="无法在系统中打开"):
            server_mod.reveal_in_explorer(str(tmp_path / "missing.bin"))


# ---------- 路由防御路径 ----------

class TestServerDefensiveRoutes:
    def test_get_handler_internal_error_returns_500(self, api_server, monkeypatch):
        def boom(self):
            raise KeyError("unexpected")

        monkeypatch.setattr(type(api_server.manager), "list_tasks", boom)
        status, data = request_api(api_server.base_url, "GET", "/api/tasks")
        assert status == 500
        assert data["code"] == "ERR_INTERNAL"
        # 不泄漏内部异常细节
        assert "KeyError" not in data["error"]
        assert "unexpected" not in data["error"]

    def test_post_handler_internal_error_returns_500(self, api_server, monkeypatch):
        def boom(*a, **kw):
            raise KeyError("boom")

        monkeypatch.setattr(type(api_server.manager), "create_download_task", boom)
        status, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        assert status == 500
        assert data["code"] == "ERR_INTERNAL"

    def test_post_handler_key_error_from_json_body(self, api_server, monkeypatch):
        # _read_json_body 中未被预料的异常走 do_POST 兜底 500。
        # 仅让服务端读体的第一次 loads 失败，客户端解析响应仍用真实 json.loads
        real_loads = server_mod.json.loads
        calls = {"n": 0}

        def bad_loads(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyError("json")
            return real_loads(*a, **kw)

        monkeypatch.setattr(server_mod.json, "loads", bad_loads)
        status, data = request_api(api_server.base_url, "POST", "/api/extract", {"text": "x"})
        assert status == 500

    def test_parse_runtime_error_returns_422(self, api_server):
        FAKE.mode = "raise_on_start"
        FAKE.error = RuntimeError("HTTP Error 403: Forbidden")
        status, data = request_api(api_server.base_url, "POST", "/api/parse", {"text": BV_URL})
        assert status == 422
        assert data["code"] == "ERR_FORBIDDEN"

    def test_parse_success_with_fake(self, api_server):
        FAKE.mode = "instant"
        status, data = request_api(api_server.base_url, "POST", "/api/parse", {"text": BV_URL})
        assert status == 200
        assert data["video"]["title"] == "测试视频标题"
        assert len(data["video"]["qualities"]) >= 3

    def test_static_read_error_returns_404(self, api_server, monkeypatch):
        from pathlib import Path as _P

        def boom(self):
            raise OSError("read denied")

        monkeypatch.setattr(_P, "read_bytes", boom)
        status, _ = request_api(api_server.base_url, "GET", "/app.js")
        assert status == 404

    def test_static_unknown_mime_fallback(self, api_server, monkeypatch):
        monkeypatch.setattr(server_mod.mimetypes, "guess_type", lambda p: (None, None))
        status, body = request_api(api_server.base_url, "GET", "/app.js")
        assert status == 200

    def test_create_server_exhausted_raises(self, monkeypatch):
        class BrokenServer:
            def __init__(self, addr, handler):
                raise OSError("no port available")

        monkeypatch.setattr(server_mod, "ThreadingHTTPServer", BrokenServer)
        with pytest.raises(OSError):
            server_mod.create_server("127.0.0.1", 59000)

    def test_main_reconfigure_exception_swallowed(self, monkeypatch):
        writes = []

        class BadStream:
            def reconfigure(self, **kw):
                raise Exception("cannot reconfigure")

            def write(self, s):
                writes.append(s)

            def flush(self):
                pass

        class FakeServer:
            def __init__(self, addr, handler):
                self.server_address = (addr[0], 8765)

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        monkeypatch.setattr(server_mod.sys, "stdout", BadStream())
        monkeypatch.setattr(server_mod.sys, "stderr", BadStream())
        monkeypatch.setattr(
            server_mod, "create_server", lambda host, port: FakeServer((host, port), None)
        )
        opened = []
        monkeypatch.setattr(server_mod.webbrowser, "open", lambda url: opened.append(url))
        monkeypatch.setattr(
            server_mod.threading, "Timer",
            lambda delay, fn: SimpleNamespace(start=lambda: fn()),
        )
        monkeypatch.setattr(server_mod.sys, "argv", ["server.py"])  # 不带 --no-browser
        server_mod.main()
        assert "已启动" in "".join(writes)
        assert opened and opened[0].startswith("http://127.0.0.1:8765")


# ---------- 原始 socket 边界（drain / 非法 Content-Length / 断连） ----------

def raw_post(api_server, header_extra: bytes, payload: bytes = b"", wait_resp=True):
    host = urllib.parse.urlparse(api_server.base_url).hostname
    port = urllib.parse.urlparse(api_server.base_url).port
    header = (
        f"POST /api/extract HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Content-Type: application/json\r\n"
    ).encode("ascii") + header_extra + b"Connection: close\r\n\r\n"
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(header + payload)
        if wait_resp:
            sock.shutdown(socket.SHUT_WR)
            resp = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                resp += chunk
            return resp.decode("utf-8", errors="replace")
    return ""


class TestRawSocketBoundaries:
    def test_invalid_content_length_returns_400(self, api_server):
        resp = raw_post(api_server, b"Content-Length: not-a-number\r\n")
        assert "400" in resp.splitlines()[0]
        assert "ERR_INVALID_REQUEST" in resp

    def test_post_without_body_reaches_route(self, api_server):
        # 无请求体 → {} → text 为空 → 提取失败 400（说明空 body 正常进入路由）
        resp = raw_post(api_server, b"Content-Length: 0\r\n")
        assert "400" in resp.splitlines()[0]
        assert "请输入" in resp

    def test_drain_oversized_header_only_closes_and_answers(self, api_server):
        # 声明 50MB 请求体但只发请求头：drain 到 EOF 即终止并断连，仍返回 413
        resp = raw_post(api_server, b"Content-Length: 50000000\r\n")
        assert "413" in resp or "ERR_BODY_TOO_LARGE" in resp

    def test_drain_partial_body_then_413(self, api_server):
        # 声明 3MB 实际发 1MB 后 EOF：drain 到 EOF，正常返回 413
        payload = b"x" * (1024 * 1024)
        resp = raw_post(api_server, b"Content-Length: 3145728\r\n", payload)
        assert "413" in resp.splitlines()[0]
        assert "ERR_BODY_TOO_LARGE" in resp

    def test_file_serve_client_rst_does_not_break_server(self, api_server):
        """文件下载中客户端 RST 断开：服务端捕获并收尾，后续请求正常。"""
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "completed", timeout=10)

        host = urllib.parse.urlparse(api_server.base_url).hostname
        port = urllib.parse.urlparse(api_server.base_url).port
        sock = socket.create_connection((host, port), timeout=5)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.sendall(f"GET /api/file/{task_id} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
        sock.recv(4096)
        sock.close()  # SO_LINGER=0 → RST

        status, hdata = request_api(api_server.base_url, "GET", "/api/health")
        assert status == 200 and hdata["ok"] is True
