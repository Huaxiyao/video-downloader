# -*- coding: utf-8 -*-
"""安卓 Termux 本地运行适配与移动端 HTTP Range / PWA 专项测试。"""

import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import downloader
import server as server_mod
from conftest import request_api, wait_for_status
from fakes import FAKE


class TestTermuxDetectionAndStorage:
    def test_is_termux_via_env_version(self, monkeypatch):
        monkeypatch.setenv("TERMUX_VERSION", "0.118.1")
        monkeypatch.delenv("PREFIX", raising=False)
        assert downloader.is_termux() is True

    def test_is_termux_via_prefix(self, monkeypatch):
        monkeypatch.delenv("TERMUX_VERSION", raising=False)
        monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
        assert downloader.is_termux() is True

    def test_is_termux_false_on_desktop(self, monkeypatch):
        monkeypatch.delenv("TERMUX_VERSION", raising=False)
        monkeypatch.setenv("PREFIX", "/usr/local")
        monkeypatch.setattr(downloader.os.path, "isdir", lambda p: False)
        assert downloader.is_termux() is False

    def test_detect_default_download_dir_prefers_movies_in_termux(self, monkeypatch, tmp_path):
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.Path, "home", classmethod(lambda cls: tmp_path))
        movies = tmp_path / "storage" / "movies"
        movies.mkdir(parents=True)
        assert downloader.detect_default_download_dir() == movies / "VideoDownloader"

    def test_detect_default_download_dir_falls_back_to_downloads_in_termux(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.Path, "home", classmethod(lambda cls: tmp_path))
        downloads = tmp_path / "storage" / "downloads"
        downloads.mkdir(parents=True)
        assert downloader.detect_default_download_dir() == downloads / "VideoDownloader"

    def test_detect_default_download_dir_falls_back_to_default_without_storage(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.Path, "home", classmethod(lambda cls: tmp_path))
        assert downloader.detect_default_download_dir() == downloader.DEFAULT_DOWNLOAD_DIR

    def test_to_public_dict_exposes_termux_flags(self, monkeypatch, tmp_path):
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.Path, "home", classmethod(lambda cls: tmp_path))
        (tmp_path / "storage" / "shared").mkdir(parents=True)
        data = downloader.AppSettings().to_public_dict(tmp_path / "missing.txt")
        assert data["is_termux"] is True
        assert data["termux_storage_ready"] is True

    def test_scan_media_file_if_termux_invokes_scanner(self, monkeypatch, tmp_path):
        video = tmp_path / "demo.mp4"
        video.write_bytes(b"video")
        called = []
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.shutil, "which", lambda cmd: "/usr/bin/termux-media-scan")
        monkeypatch.setattr(
            downloader.subprocess,
            "Popen",
            lambda args, **kw: called.append(args),
        )
        assert downloader.scan_media_file_if_termux(str(video)) is True
        assert called == [["/usr/bin/termux-media-scan", str(video)]]

    def test_scan_media_file_skipped_outside_termux(self, monkeypatch, tmp_path):
        video = tmp_path / "demo.mp4"
        video.write_bytes(b"video")
        monkeypatch.setattr(downloader, "is_termux", lambda: False)
        assert downloader.scan_media_file_if_termux(str(video)) is False

    def test_scan_media_file_handles_oserror(self, monkeypatch, tmp_path):
        video = tmp_path / "demo.mp4"
        video.write_bytes(b"video")
        monkeypatch.setattr(downloader, "is_termux", lambda: True)
        monkeypatch.setattr(downloader.shutil, "which", lambda cmd: "/usr/bin/termux-media-scan")

        def boom(*a, **kw):
            raise OSError("boom")

        monkeypatch.setattr(downloader.subprocess, "Popen", boom)
        assert downloader.scan_media_file_if_termux(str(video)) is False


class TestTermuxServerIntegration:
    def test_open_browser_url_uses_termux_open_url(self, monkeypatch):
        opened = []
        monkeypatch.setattr(server_mod, "is_termux", lambda: True)
        monkeypatch.setattr(server_mod.shutil, "which", lambda cmd: "/usr/bin/termux-open-url")
        monkeypatch.setattr(server_mod.subprocess, "Popen", lambda args, **kw: opened.append(args))
        monkeypatch.setattr(server_mod.webbrowser, "open", lambda u: opened.append(["wb", u]))

        server_mod.open_browser_url("http://127.0.0.1:8765")
        assert opened == [["/usr/bin/termux-open-url", "http://127.0.0.1:8765"]]

    def test_open_browser_url_falls_back_to_webbrowser(self, monkeypatch):
        opened = []
        monkeypatch.setattr(server_mod, "is_termux", lambda: False)
        monkeypatch.setattr(server_mod.webbrowser, "open", lambda u: opened.append(u))

        server_mod.open_browser_url("http://127.0.0.1:8765")
        assert opened == ["http://127.0.0.1:8765"]

    def test_reveal_in_explorer_uses_termux_open(self, monkeypatch, tmp_path):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"mp4")
        called = []
        monkeypatch.setattr(server_mod.sys, "platform", "linux")
        monkeypatch.setattr(server_mod, "is_termux", lambda: True)
        monkeypatch.setattr(server_mod.shutil, "which", lambda cmd: "/usr/bin/termux-open")
        monkeypatch.setattr(server_mod.subprocess, "Popen", lambda args: called.append(args))

        server_mod.reveal_in_explorer(str(f))
        assert called == [["/usr/bin/termux-open", str(f)]]

    def test_reveal_in_explorer_termux_missing_opener_raises(self, monkeypatch, tmp_path):
        f = tmp_path / "clip.mp4"
        f.write_bytes(b"mp4")
        monkeypatch.setattr(server_mod.sys, "platform", "linux")
        monkeypatch.setattr(server_mod, "is_termux", lambda: True)
        monkeypatch.setattr(server_mod.shutil, "which", lambda cmd: None)

        with pytest.raises(RuntimeError) as exc_info:
            server_mod.reveal_in_explorer(str(f))
        assert getattr(exc_info.value, "code", "") == "ERR_REVEAL_FAILED"


class TestRangeAndPwaEndpoints:
    def _create_completed_file_task(self, api_server, payload=b"0123456789abcdefghij"):
        FAKE.mode = "instant"
        status, data = request_api(
            api_server.base_url,
            "POST",
            "/api/download",
            {"text": "https://www.bilibili.com/video/BV1range00001"},
        )
        assert status == 200
        task_id = data["task"]["id"]
        task = wait_for_status(api_server.manager, task_id, "completed")
        Path(task.output_path).write_bytes(payload)
        return task_id

    def test_file_endpoint_supports_byte_range_206(self, api_server):
        payload = b"0123456789abcdefghij"
        task_id = self._create_completed_file_task(api_server, payload=payload)

        req = urllib.request.Request(
            f"{api_server.base_url}/api/file/{task_id}",
            headers={"Range": "bytes=4-9"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 206
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert resp.headers.get("Content-Range") == f"bytes 4-9/{len(payload)}"
            assert resp.read() == b"456789"

    def test_file_endpoint_supports_suffix_range_and_inline(self, api_server):
        payload = b"0123456789abcdefghij"
        task_id = self._create_completed_file_task(api_server, payload=payload)

        req = urllib.request.Request(
            f"{api_server.base_url}/api/file/{task_id}?inline=1",
            headers={"Range": "bytes=-5"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Disposition", "").startswith("inline;")
            assert resp.headers.get("Content-Range") == f"bytes 15-19/{len(payload)}"
            assert resp.read() == b"fghij"

    def test_file_endpoint_rejects_unsatisfiable_range_416(self, api_server):
        payload = b"0123456789"
        task_id = self._create_completed_file_task(api_server, payload=payload)

        req = urllib.request.Request(
            f"{api_server.base_url}/api/file/{task_id}",
            headers={"Range": "bytes=100-200"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=10)
        assert exc_info.value.code == 416
        assert exc_info.value.headers.get("Content-Range") == f"bytes */{len(payload)}"

    def test_pwa_manifest_and_icon_served(self, api_server):
        with urllib.request.urlopen(f"{api_server.base_url}/manifest.webmanifest", timeout=10) as resp:
            assert resp.status == 200
            assert "application/manifest+json" in (resp.headers.get("Content-Type") or "")
            assert b"standalone" in resp.read()

        with urllib.request.urlopen(f"{api_server.base_url}/icon.svg", timeout=10) as resp:
            assert resp.status == 200
            assert b"<svg" in resp.read()


class TestTermuxShellScriptsSyntax:
    @pytest.mark.parametrize("script_name", ["install.sh", "start.sh", "url-opener.sh"])
    def test_bash_syntax_valid(self, script_name):
        script_path = Path(__file__).resolve().parent.parent / "termux" / script_name
        assert script_path.is_file()
        proc = subprocess.run(
            ["bash", "-n", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


class TestAndroidApkHooks:
    def test_find_ffmpeg_respects_vd_ffmpeg_path_env(self, monkeypatch, tmp_path):
        fake_ff = tmp_path / "libffmpeg.so"
        fake_ff.write_bytes(b"elf")
        monkeypatch.setenv("VD_FFMPEG_PATH", str(fake_ff))
        assert downloader.find_ffmpeg_location() == str(fake_ff)

    def test_is_android_app_flag_in_public_settings(self, monkeypatch, tmp_path):
        monkeypatch.setenv("VD_ANDROID_APP", "1")
        assert downloader.is_android_app() is True
        data = downloader.AppSettings().to_public_dict(tmp_path / "missing.txt")
        assert data["is_android_app"] is True

    def test_download_complete_hook_called_and_isolated(self, isolated_manager):
        completed_paths = []
        downloader.set_on_download_complete_hook(lambda p: completed_paths.append(p))
        try:
            FAKE.mode = "instant"
            task = isolated_manager.create_download_task(
                "https://www.bilibili.com/video/BV1apk000001"
            )
            finished = wait_for_status(isolated_manager, task.id, "completed")
            assert completed_paths == [finished.output_path]
        finally:
            downloader.set_on_download_complete_hook(None)

    def test_reveal_file_hook_called_for_android_apk(self, tmp_path):
        target = tmp_path / "video.mp4"
        target.write_bytes(b"mp4")
        revealed = []
        server_mod.set_reveal_file_hook(lambda p: revealed.append(p))
        try:
            server_mod.reveal_in_explorer(str(target))
            assert revealed == [str(target)]
            with pytest.raises(RuntimeError) as exc_info:
                server_mod.reveal_in_explorer(str(tmp_path / "missing.mp4"))
            assert getattr(exc_info.value, "code", "") == "ERR_REVEAL_FAILED"
        finally:
            server_mod.set_reveal_file_hook(None)

    def test_android_entry_python_syntax_valid(self):
        entry_path = (
            Path(__file__).resolve().parent.parent
            / "android"
            / "app"
            / "src"
            / "main"
            / "python"
            / "android_entry.py"
        )
        assert entry_path.is_file()
        compile(entry_path.read_text(encoding="utf-8"), str(entry_path), "exec")

    def test_android_apk_cookie_error_messages_guide_in_app_login(self, monkeypatch):
        monkeypatch.setenv("VD_ANDROID_APP", "1")
        msg_dy, code_dy = downloader.translate_error(
            "Fresh cookies (not necessarily logged in) are needed", "douyin"
        )
        assert code_dy == downloader.ERR_COOKIE_REQUIRED
        assert "一键验证抖音" in msg_dy
        assert "选择浏览器" not in msg_dy

        msg_bili, code_bili = downloader.translate_error("HTTP Error 412", "bilibili")
        assert code_bili == downloader.ERR_COOKIE_REQUIRED
        assert "一键登录 B站" in msg_bili


