# -*- coding: utf-8 -*-
"""HTTP API 边界与错误码测试（基于隔离 manager + FakeYoutubeDL，无真实网络）。"""

import json
import sys
import time as TEST_TIME
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server as server_mod  # noqa: E402

from conftest import request_api, wait_for_status  # noqa: E402
from fakes import FAKE  # noqa: E402

BV_URL = "https://www.bilibili.com/video/BV1GJ411x7h7"


# ---------- 基础路由与静态资源 ----------

class TestBasicRoutes:
    def test_health(self, api_server):
        status, data = request_api(api_server.base_url, "GET", "/api/health")
        assert status == 200 and data["ok"] is True

    def test_index_html(self, api_server):
        status, html = request_api(api_server.base_url, "GET", "/")
        assert status == 200
        assert "B站 & 抖音视频下载器" in html

    def test_static_assets(self, api_server):
        for path, marker in (("/styles.css", "--primary"), ("/app.js", "renderTasks")):
            status, body = request_api(api_server.base_url, "GET", path)
            assert status == 200, path
            assert marker in body, path

    def test_static_missing_file_404(self, api_server):
        status, _ = request_api(api_server.base_url, "GET", "/no-such-file.js")
        assert status == 404

    @pytest.mark.parametrize(
        "path",
        [
            "/../server.py",
            "/..%2Fserver.py",
            "/%2e%2e/server.py",
            "/C:/Windows/win.ini",
            "/static/../../server.py",
        ],
    )
    def test_path_traversal_blocked(self, api_server, path):
        status, _ = request_api(api_server.base_url, "GET", path)
        assert status == 404, path


# ---------- 设置接口 ----------

class TestSettingsApi:
    def test_get_settings_isolated(self, api_server, tmp_path):
        status, data = request_api(api_server.base_url, "GET", "/api/settings")
        assert status == 200 and data["ok"]
        settings = data["settings"]
        # 验证测试隔离：下载目录在临时目录，而非项目真实目录
        assert settings["download_dir"].startswith(str(tmp_path))
        assert isinstance(settings["ffmpeg_found"], bool)
        assert "cookie_mode" in settings

    def test_post_settings_updates_dir(self, api_server, tmp_path):
        new_dir = tmp_path / "videos-new"
        status, data = request_api(
            api_server.base_url, "POST", "/api/settings",
            {"download_dir": str(new_dir)},
        )
        assert status == 200
        assert data["settings"]["download_dir"] == str(new_dir)
        assert new_dir.is_dir()

    def test_post_settings_invalid_dir_returns_400(self, api_server, tmp_path):
        blocker = tmp_path / "blocker.txt"
        blocker.write_text("x", encoding="utf-8")
        status, data = request_api(
            api_server.base_url, "POST", "/api/settings",
            {"download_dir": str(blocker / "sub")},
        )
        assert status == 400
        assert "无法创建下载目录" in data["error"]

    def test_post_settings_unknown_key_ignored(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/settings",
            {"not_a_real_key": "x", "cookie_mode": "raw"},
        )
        assert status == 200
        assert data["settings"]["cookie_mode"] == "raw"

    def test_cookies_file_upload(self, api_server):
        netscape = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\tttwid\txyz\n"
        status, data = request_api(
            api_server.base_url, "POST", "/api/cookies-file", {"content": netscape}
        )
        assert status == 200
        assert data["settings"]["has_cookies_file"] is True


# ---------- 提取 / 解析接口 ----------

class TestExtractApi:
    def test_extract_success(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/extract",
            {"text": "分享给你 https://v.douyin.com/abcdEFG/ 快看"},
        )
        assert status == 200
        assert data["ok"] is True
        assert data["platform"] == "douyin"
        assert data["url"] == "https://v.douyin.com/abcdEFG/"

    def test_extract_empty_text_400(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/extract", {"text": ""})
        assert status == 400
        assert "请输入或粘贴" in data["error"]

    def test_extract_no_link_400(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/extract", {"text": "纯文字没有链接"}
        )
        assert status == 400
        assert "未在输入文本中识别到有效链接" in data["error"]

    def test_extract_missing_text_field(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/extract", {})
        assert status == 400

    def test_extract_all_success(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/extract-all",
            {"text": "https://v.douyin.com/aaa/ 加上 https://b23.tv/bbb"},
        )
        assert status == 200
        assert len(data["items"]) == 2
        assert {i["platform"] for i in data["items"]} == {"douyin", "bilibili"}

    def test_extract_all_empty_400(self, api_server):
        status, _ = request_api(api_server.base_url, "POST", "/api/extract-all", {"text": "  "})
        assert status == 400

    def test_parse_invalid_text_400(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/parse", {"text": "无链接"})
        assert status == 400


# ---------- 下载任务接口 ----------

class TestDownloadApi:
    def test_download_creates_task(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/download",
            {"text": BV_URL, "quality": "720", "quality_label": "720P 高清"},
        )
        assert status == 200
        task = data["task"]
        assert task["status"] in ("queued", "downloading")
        assert task["quality"] == "720"
        final = wait_for_status(api_server.manager, task["id"], "completed")
        assert final.to_dict()["file_exists"] is True

    def test_download_invalid_quality_400(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/download",
            {"text": BV_URL, "quality": "9999p"},
        )
        assert status == 400
        assert "画质" in data["error"]

    def test_download_empty_text_400(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/download", {"text": "  "})
        assert status == 400

    def test_download_with_meta(self, api_server):
        meta = {
            "url": BV_URL,
            "title": "预解析标题",
            "uploader": "UP",
            "thumbnail": "",
            "duration_text": "01:05",
        }
        status, data = request_api(
            api_server.base_url, "POST", "/api/download",
            {"text": BV_URL, "quality": "best", "meta": meta},
        )
        assert status == 200
        assert data["task"]["title"] == "预解析标题"
        wait_for_status(api_server.manager, data["task"]["id"], "completed")

    def test_tasks_list_and_clear(self, api_server):
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "completed")

        status, data = request_api(api_server.base_url, "GET", "/api/tasks")
        assert status == 200
        assert any(t["id"] == task_id for t in data["tasks"])

        status, data = request_api(api_server.base_url, "POST", "/api/tasks/clear")
        assert status == 200 and data["removed"] >= 1
        _, data = request_api(api_server.base_url, "GET", "/api/tasks")
        assert data["tasks"] == []

    def test_cancel_task_not_found(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/tasks/no-such/cancel"
        )
        assert status == 200 and data["ok"] is False

    def test_delete_task_not_found(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/tasks/no-such/delete"
        )
        assert status == 200 and data["ok"] is False

    def test_reveal_missing_file_404(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/tasks/no-such/reveal"
        )
        assert status == 404

    def test_file_serve_missing_404(self, api_server):
        status, _ = request_api(api_server.base_url, "GET", "/api/file/no-such")
        assert status == 404

    def test_file_serve_completed(self, api_server):
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "completed")

        status, raw = request_api(api_server.base_url, "GET", f"/api/file/{task_id}")
        assert status == 200
        assert raw == "fake-video-bytes"

    def test_concurrent_submissions_all_finish(self, api_server):
        ids = []
        for i in range(4):
            _, data = request_api(
                api_server.base_url, "POST", "/api/download",
                {"text": f"BV1GJ411x7h{i}", "quality": "best"},
            )
            ids.append(data["task"]["id"])
        for tid in ids:
            wait_for_status(api_server.manager, tid, "completed", timeout=15)


# ---------- 请求格式错误边界 ----------

class TestBadRequests:
    def test_unknown_endpoint_404(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/nope", {})
        assert status == 404
        assert "未知接口" in data["error"]

    def test_invalid_json_400(self, api_server):
        import urllib.request
        import urllib.error

        req = urllib.request.Request(
            f"{api_server.base_url}/api/extract",
            data=b"{not-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = exc.read().decode("utf-8")
        assert status == 400
        assert "JSON" in body

    def test_oversized_body_413(self, api_server):
        big = "A" * (server_mod.MAX_BODY_BYTES + 1024)
        status, data = request_api(
            api_server.base_url, "POST", "/api/settings", {"download_dir": big}
        )
        assert status == 413
        assert "请求体过大" in data["error"]


# ---------- 图片代理路由 ----------

class TestProxyImageRoute:
    def test_rejects_non_http_scheme(self, api_server):
        status, _ = request_api(
            api_server.base_url, "GET",
            "/api/proxy-image?url=" + "ftp://i0.hdslb.com/a.jpg",
        )
        assert status == 403

    def test_rejects_ip_literal(self, api_server):
        status, _ = request_api(
            api_server.base_url, "GET",
            "/api/proxy-image?url=http://127.0.0.1:8080/x.png",
        )
        assert status == 403

    def test_rejects_outside_whitelist(self, api_server):
        status, _ = request_api(
            api_server.base_url, "GET",
            "/api/proxy-image?url=http://attacker.example.com/x.png",
        )
        assert status == 403

    def test_missing_url_403(self, api_server):
        status, _ = request_api(api_server.base_url, "GET", "/api/proxy-image")
        assert status == 403

    def test_success_proxies_image(self, api_server, monkeypatch):
        monkeypatch.setattr(server_mod, "fetch_image_safe", lambda url: (b"img-bytes", "image/png"))
        status, raw = request_api(
            api_server.base_url, "GET",
            "/api/proxy-image?url=http://i0.hdslb.com/ok.png",
        )
        assert status == 200
        assert raw == "img-bytes"

    def test_network_failure_502(self, api_server, monkeypatch):
        def boom(url):
            raise OSError("network down")

        monkeypatch.setattr(server_mod, "fetch_image_safe", boom)
        status, _ = request_api(
            api_server.base_url, "GET",
            "/api/proxy-image?url=http://i0.hdslb.com/err.png",
        )
        assert status == 502


# ---------- 加固新增：错误码、暂停路由、SSE、目录操作与启动流程 ----------

class TestErrorCodesInResponses:
    def test_invalid_input_error_code(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/extract", {"text": ""})
        assert status == 400
        assert data["code"] == "ERR_INVALID_INPUT"

    def test_quality_error_code(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/download",
            {"text": BV_URL, "quality": "9999p"},
        )
        assert status == 400
        assert data["code"] == "ERR_QUALITY_UNSUPPORTED"

    def test_unknown_endpoint_error_code(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/nope", {})
        assert status == 404
        assert data["code"] == "ERR_NOT_FOUND"

    def test_invalid_settings_value_error_code(self, api_server):
        status, data = request_api(
            api_server.base_url, "POST", "/api/settings", {"cookie_mode": "hacker"}
        )
        assert status == 400
        assert data["code"] == "ERR_INVALID_INPUT"


class TestPauseRoute:
    def test_pause_running_task_via_api(self, api_server):
        FAKE.mode = "slow_until_cancelled"
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "downloading", timeout=8)

        status, data = request_api(api_server.base_url, "POST", f"/api/tasks/{task_id}/pause")
        assert status == 200 and data["ok"] is True
        final = wait_for_status(api_server.manager, task_id, "paused", timeout=10)
        assert final.error_code == "ERR_PAUSED"

    def test_pause_unknown_task(self, api_server):
        status, data = request_api(api_server.base_url, "POST", "/api/tasks/no-such/pause")
        assert status == 200 and data["ok"] is False


class TestSseEndpoint:
    def test_sse_pushes_task_snapshot(self, api_server):
        import urllib.request

        url = f"{api_server.base_url}/api/events"
        req = urllib.request.Request(url)
        events = []
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers.get("Content-Type", "").startswith("text/event-stream")
            # 创建任务前先读到一条空任务快照
            deadline = TEST_TIME.time() + 5
            while TEST_TIME.time() < deadline and len(events) < 2:
                line = resp.readline().decode("utf-8")
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
                    break

        assert events, "SSE 未推送任何事件"
        assert events[0]["ok"] is True
        assert isinstance(events[0]["tasks"], list)

    def test_sse_reflects_task_completion_consistent_with_polling(self, api_server):
        """SSE 推送的最终状态与轮询 /api/tasks 一致（状态同步验证）。"""
        import urllib.request

        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]

        url = f"{api_server.base_url}/api/events"
        sse_final = None
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            deadline = TEST_TIME.time() + 10
            while TEST_TIME.time() < deadline:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    payload = json.loads(line[6:])
                    match = next((t for t in payload["tasks"] if t["id"] == task_id), None)
                    if match:
                        sse_final = match
                        if match["status"] == "completed":
                            break

        assert sse_final is not None, "SSE 未推送该任务"
        assert sse_final["status"] == "completed"

        # 轮询接口与 SSE 最终状态一致
        _, poll = request_api(api_server.base_url, "GET", "/api/tasks")
        poll_match = next(t for t in poll["tasks"] if t["id"] == task_id)
        assert poll_match["status"] == sse_final["status"] == "completed"


class TestFolderAndRevealRoutes:
    def test_choose_folder_saves_selection(self, api_server, monkeypatch, tmp_path):
        target = tmp_path / "picked"
        target.mkdir()
        monkeypatch.setattr(server_mod, "pick_folder_dialog", lambda initial: str(target))
        status, data = request_api(api_server.base_url, "POST", "/api/choose-folder")
        assert status == 200 and data["selected"] == str(target)
        assert data["settings"]["download_dir"] == str(target)

    def test_choose_folder_cancelled_keeps_dir(self, api_server, monkeypatch):
        monkeypatch.setattr(server_mod, "pick_folder_dialog", lambda initial: "")
        status, data = request_api(api_server.base_url, "POST", "/api/choose-folder")
        assert status == 200 and data["selected"] == ""

    def test_open_download_dir(self, api_server, monkeypatch):
        opened = []
        monkeypatch.setattr(server_mod, "reveal_in_explorer", lambda p: opened.append(p))
        status, data = request_api(api_server.base_url, "POST", "/api/open-download-dir")
        assert status == 200 and data["ok"] is True
        assert opened == [api_server.manager.settings.download_dir]

    def test_reveal_completed_task(self, api_server, monkeypatch):
        opened = []
        monkeypatch.setattr(server_mod, "reveal_in_explorer", lambda p: opened.append(p))
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "completed")

        status, data = request_api(api_server.base_url, "POST", f"/api/tasks/{task_id}/reveal")
        assert status == 200 and data["ok"] is True
        assert opened == [api_server.manager.get_task(task_id).output_path]

    def test_file_serve_sets_attachment_header(self, api_server):
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV_URL})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "completed")
        import urllib.request

        with urllib.request.urlopen(f"{api_server.base_url}/api/file/{task_id}", timeout=10) as resp:
            assert resp.headers.get("Content-Disposition", "").startswith("attachment")


class TestServerLifecycle:
    def test_create_server_port_fallback(self):
        import socket as socket_mod

        # 占住首选端口，create_server 应顺延绑定到下一个端口
        blocker = socket_mod.socket(socket_mod.AF_INET, socket_mod.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        port = blocker.getsockname()[1]
        blocker.listen(1)
        try:
            httpd = server_mod.create_server("127.0.0.1", port)
            assert httpd.server_address[1] > port
            httpd.server_close()
        finally:
            blocker.close()

    def test_find_available_port_scans_range(self):
        # find_available_port 从首选端口起扫描，返回的端口可正常绑定
        port = server_mod.find_available_port(58000, max_tries=5)
        assert 58000 <= port < 58005
        import socket as socket_mod

        with socket_mod.socket(socket_mod.AF_INET, socket_mod.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))  # 能绑定即有效

    def test_main_smoke(self, monkeypatch, capsys):
        """main() 冒烟：不真实打开浏览器、serve_forever 立即返回。"""
        import threading

        class FakeServer:
            def __init__(self, addr, handler):
                self.server_address = (addr[0], 8765)
                self.closed = False

            def serve_forever(self):
                # 模拟 Ctrl+C 立即退出
                raise KeyboardInterrupt

            def server_close(self):
                self.closed = True

        monkeypatch.setattr(server_mod, "create_server", lambda host, port: FakeServer((host, port), None))
        monkeypatch.setattr(server_mod.webbrowser, "open", lambda url: None)
        monkeypatch.setattr(server_mod.sys, "argv", ["server.py", "--no-browser"])
   
        server_mod.main()
        assert "已启动" in capsys.readouterr().out
