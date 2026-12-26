# -*- coding: utf-8 -*-
"""v2.0 旗舰升级专项测试：多P解析、字幕、封面下载、代理/并发设置、存储清理、相册回调与 yt-dlp 热更新。"""

import hashlib
import io
import json
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import pytest

import downloader
import server as server_mod
from conftest import request_api, wait_for_status
from fakes import FAKE


class _DummyHttpResponse(io.BytesIO):
    """用于模拟 urllib opener.open(...) 返回的上下文管理器。"""

    def __init__(self, data: bytes):
        super().__init__(data)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _make_wheel_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


class TestProxyAndAdvancedSettings:
    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "http://127.0.0.1:7890",
            "https://proxy.example.com:8443",
            "socks5://127.0.0.1:1080",
            "socks5h://user:pass@127.0.0.1:1080",
        ],
    )
    def test_validate_proxy_url_valid(self, raw):
        assert downloader.validate_proxy_url(raw) == raw.strip()

    @pytest.mark.parametrize(
        "bad",
        [
            "ftp://127.0.0.1:21",
            "file:///etc/passwd",
            "http://127.0.0.1:7890 --exec",
            "http://127.0.0.1:7890\nfoo",
            "http://" + "a" * 305 + ".com",
            "socks5://",
        ],
    )
    def test_validate_proxy_url_invalid(self, bad):
        with pytest.raises(downloader.InvalidInputError):
            downloader.validate_proxy_url(bad)

    def test_advanced_settings_persist_and_apply(self, isolated_manager):
        isolated_manager.save_settings(
            {
                "proxy_url": "socks5h://127.0.0.1:10808",
                "max_concurrent": 4,
                "auto_cleanup_private_copy": False,
            }
        )
        assert isolated_manager._max_concurrent == 4
        pub = isolated_manager.public_settings()
        assert pub["proxy_url"] == "socks5h://127.0.0.1:10808"
        assert pub["max_concurrent"] == 4
        assert pub["auto_cleanup_private_copy"] is False
        assert "ytdlp_version" in pub
        assert "ytdlp_override_active" in pub

        opts = isolated_manager._build_ydl_base_opts("bilibili")
        assert opts["proxy"] == "socks5h://127.0.0.1:10808"

        # 字符串布尔兼容
        isolated_manager.save_settings({"auto_cleanup_private_copy": "true"})
        assert isolated_manager.settings.auto_cleanup_private_copy is True

    @pytest.mark.parametrize("bad_val", [0, 6, -1, "abc"])
    def test_max_concurrent_out_of_range_rejected(self, isolated_manager, bad_val):
        with pytest.raises(downloader.InvalidInputError):
            isolated_manager.save_settings({"max_concurrent": bad_val})


class TestPlaylistAndSubtitles:
    def test_parse_video_playlist_extracts_entries_and_fallbacks(self, isolated_manager):
        FAKE.info = {
            "_type": "playlist",
            "title": "Python 实战全集",
            "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD?spm=123",
            "thumbnail": "https://i0.hdslb.com/bfs/archive/cover.jpg",
            "uploader": "测试UP主",
            "entries": [
                {
                    "id": "ep1",
                    "title": "P1 环境搭建",
                    "url": "https://www.bilibili.com/video/BV1xx411c7mD?p=1",
                    "duration": 120,
                    "formats": [{"vcodec": "avc1", "height": 1080, "fps": 60, "tbr": 3000}],
                },
                {
                    "id": "ep2",
                    "title": "P2 核心实战",
                    "url": "BV1xx411c7mD_p2",  # 非 http 链接应自动补全为 ?p=2
                    "duration": 305,
                },
                None,
                {
                    "id": "ep3",
                    "title": "P3 部署上线",
                    "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=3",
                    "duration": 90,
                },
            ],
        }

        info = isolated_manager.parse_video("BV1xx411c7mD", include_playlist=True)
        assert info["playlist_title"] == "Python 实战全集"
        assert len(info["playlist_entries"]) == 3
        assert info["playlist_entries"][1]["url"] == "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
        assert info["thumbnail"] == "https://i0.hdslb.com/bfs/archive/cover.jpg"
        assert info["uploader"] == "测试UP主"
        # 验证透传给 yt-dlp 的解析参数
        assert FAKE.entered[-1].opts["noplaylist"] is False
        assert FAKE.entered[-1].opts["extract_flat"] == "in_playlist"

    def test_parse_video_single_mode_sets_noplaylist(self, isolated_manager):
        info = isolated_manager.parse_video("BV1xx411c7mD", include_playlist=False)
        assert info["playlist_entries"] == []
        assert info["playlist_title"] == ""
        assert FAKE.entered[-1].opts["noplaylist"] is True

    def test_download_with_subtitles_sets_ydl_opts(self, isolated_manager):
        task = isolated_manager.create_download_task(
            "https://www.bilibili.com/video/BV1xx411c7mD",
            quality="1080",
            download_subtitles=True,
        )
        done = wait_for_status(isolated_manager, task.id, "completed")
        assert done.download_subtitles is True
        dl_opts = FAKE.entered[-1].opts
        assert dl_opts["writesubtitles"] is True
        assert dl_opts["writeautomaticsub"] is True
        assert dl_opts["subtitlesformat"] == "srt/best"
        assert "zh-Hans" in dl_opts["subtitleslangs"]

    def test_api_parse_and_download_pass_v2_flags(self, api_server):
        FAKE.info = {
            "_type": "playlist",
            "title": "合集标题",
            "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD",
            "entries": [
                {"id": "1", "title": "P1", "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=1"},
                {"id": "2", "title": "P2", "webpage_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=2"},
            ],
        }
        st, body = request_api(
            api_server.base_url,
            "POST",
            "/api/parse",
            {"text": "BV1xx411c7mD", "include_playlist": True},
        )
        assert st == 200 and body["ok"] is True
        assert len(body["video"]["playlist_entries"]) == 2

        FAKE.info = None
        st2, body2 = request_api(
            api_server.base_url,
            "POST",
            "/api/download",
            {"text": "BV1xx411c7mD", "quality": "best", "download_subtitles": True},
        )
        assert st2 == 200 and body2["task"]["download_subtitles"] is True
        wait_for_status(api_server.manager, body2["task"]["id"], "completed")


class TestStorageHooksAndGallery:
    def test_task_complete_and_progress_hooks_fire_and_isolate_errors(self, isolated_manager):
        complete_events = []
        progress_events = []

        def on_done(payload):
            complete_events.append(payload)
            raise RuntimeError("hook boom should not fail download")

        def on_prog(payload):
            progress_events.append(payload)

        FAKE.progress_steps = 2
        FAKE.fire_finished_hook = True
        downloader.set_on_task_complete_hook(on_done)
        downloader.set_on_progress_hook(on_prog)
        try:
            task = isolated_manager.create_download_task("BV1xx411c7mD", quality="best")
            done = wait_for_status(isolated_manager, task.id, "completed")
            assert done.status == "completed"
            assert len(complete_events) == 1
            assert complete_events[0]["task_id"] == task.id
            assert complete_events[0]["output_path"] == done.output_path
            assert complete_events[0]["auto_cleanup_private_copy"] is True
            assert any(ev.get("status") == "idle" for ev in progress_events)
        finally:
            downloader.set_on_task_complete_hook(None)
            downloader.set_on_progress_hook(None)

    def test_mark_exported_and_storage_cleanup_api(self, api_server):
        mgr = api_server.manager
        dl_dir = Path(mgr.settings.download_dir)

        # 任务 1：已完成且标记为已导出相册
        t1 = mgr.create_download_task("BV1xx411c7mD", quality="best")
        t1 = wait_for_status(mgr, t1.id, "completed")
        assert mgr.mark_task_exported_to_gallery(
            t1.id, "content://media/external/video/media/42", "相册 (Movies/VideoDownloader)", False
        ) is True
        assert mgr.mark_task_exported_to_gallery("nonexistent", "content://x", "x") is False

        # 任务 2：模拟暂停任务，保留断点 .part
        t2 = downloader.DownloadTask(
            id="paused01",
            url="https://www.bilibili.com/video/BV1yy411c7mD",
            raw_input="BV1yy411c7mD",
            platform="bilibili",
            quality="best",
            title="暂停中视频",
            status="paused",
            filename="paused_video.mp4",
        )
        with mgr._lock:
            mgr.tasks[t2.id] = t2
            mgr.task_order.append(t2.id)
        paused_part = dl_dir / "paused_video.mp4.part"
        paused_part.write_bytes(b"keep-me-for-resume")

        # 孤儿残留 .part 与 .ytdl
        orphan_part = dl_dir / "orphan_video.mp4.part"
        orphan_ytdl = dl_dir / "orphan_video.mp4.ytdl"
        orphan_part.write_bytes(b"12345678")
        orphan_ytdl.write_bytes(b"1234")

        st, body = request_api(api_server.base_url, "GET", "/api/storage")
        assert st == 200 and body["ok"] is True
        stats = body["storage"]
        assert stats["temp_count"] == 3
        assert stats["exported_private_count"] == 1

        # 清理残留临时分片：应保留暂停任务的 .part，清理孤儿 .part 和 .ytdl
        st, body = request_api(
            api_server.base_url, "POST", "/api/storage/cleanup", {"mode": "temp"}
        )
        assert st == 200 and body["removed_files"] == 2
        assert paused_part.is_file()
        assert not orphan_part.exists()
        assert not orphan_ytdl.exists()

        # 清理已导出到相册的私有副本
        st, body = request_api(
            api_server.base_url, "POST", "/api/storage/cleanup", {"mode": "exported"}
        )
        assert st == 200 and body["removed_files"] == 1
        assert not Path(t1.output_path).exists()
        assert mgr.get_task(t1.id).private_cleaned is True

        # 清理全部已结束任务文件（新建一个已完成任务测试 all_finished）
        t3 = mgr.create_download_task("BV1zz411c7mD", quality="best")
        t3 = wait_for_status(mgr, t3.id, "completed")
        st, body = request_api(
            api_server.base_url, "POST", "/api/storage/cleanup", {"mode": "all_finished"}
        )
        assert st == 200 and body["removed_files"] >= 1
        assert not Path(t3.output_path).exists()

        # 非法模式应返回 400
        st, body = request_api(
            api_server.base_url, "POST", "/api/storage/cleanup", {"mode": "nuclear"}
        )
        assert st == 400 and body["ok"] is False


class TestCoverImageDownload:
    def test_proxy_image_download_sets_attachment_header(self, api_server, monkeypatch):
        monkeypatch.setattr(
            server_mod,
            "fetch_image_safe",
            lambda url: (b"\xff\xd8\xff\xe0fake-jpeg", "image/jpeg"),
        )
        q = urllib.parse.urlencode(
            {
                "url": "https://i0.hdslb.com/bfs/archive/test.jpg",
                "download": "1",
                "name": "测试:视频/封面?",
            }
        )
        with urllib.request.urlopen(f"{api_server.base_url}/api/proxy-image?{q}", timeout=5) as resp:
            assert resp.status == 200
            cd = resp.headers.get("Content-Disposition", "")
            assert cd.startswith("attachment;")
            assert ".jpg" in cd
            assert resp.headers.get("Cache-Control") == "no-store"
            assert resp.read() == b"\xff\xd8\xff\xe0fake-jpeg"


class TestYtdlpHotUpdate:
    def test_safe_extract_rejects_zip_slip_and_missing_pkg(self, tmp_path):
        bad_zip = tmp_path / "slip.whl"
        bad_zip.write_bytes(_make_wheel_bytes({"yt_dlp/../../escape.txt": b"evil"}))
        with pytest.raises(ValueError, match="非法路径"):
            downloader._safe_extract_ytdlp_wheel(bad_zip, tmp_path / "out1")

        empty_zip = tmp_path / "empty.whl"
        empty_zip.write_bytes(_make_wheel_bytes({"other/file.py": b"x=1"}))
        with pytest.raises(ValueError, match="缺少 yt_dlp"):
            downloader._safe_extract_ytdlp_wheel(empty_zip, tmp_path / "out2")

    def test_update_ytdlp_core_security_and_success(self, tmp_path, monkeypatch):
        whl_bytes = _make_wheel_bytes(
            {
                "yt_dlp/__init__.py": b"# updated yt_dlp\n",
                "yt_dlp/version.py": b'__version__ = "2099.01.01"\n',
                "yt_dlp-2099.01.01.dist-info/METADATA": b"Name: yt-dlp\n",
            }
        )
        good_sha = hashlib.sha256(whl_bytes).hexdigest()

        def make_pypi_json(version, url, sha):
            return json.dumps(
                {
                    "info": {"version": version},
                    "urls": [
                        {
                            "packagetype": "bdist_wheel",
                            "filename": f"yt_dlp-{version}-py3-none-any.whl",
                            "url": url,
                            "digests": {"sha256": sha},
                        }
                    ],
                }
            ).encode("utf-8")

        class FakeOpener:
            def __init__(self, responses):
                self.responses = responses

            def open(self, req, timeout=15):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                return _DummyHttpResponse(self.responses[url])

        override_dir = tmp_path / "yt_dlp_override"
        monkeypatch.setattr(downloader, "get_ytdlp_version", lambda: "2025.01.01")

        # 1. 已是最新版本不重复下载
        pypi_same = make_pypi_json(
            "2025.01.01",
            "https://files.pythonhosted.org/packages/yt_dlp-2025.01.01-py3-none-any.whl",
            good_sha,
        )
        monkeypatch.setattr(
            downloader,
            "_build_urllib_opener",
            lambda proxy="": FakeOpener({downloader.PYPI_YTDLP_JSON_URL: pypi_same}),
        )
        res_same = downloader.update_ytdlp_core(override_dir=override_dir)
        assert res_same["updated"] is False

        # 2. 非白名单域名被拒绝
        pypi_evil = make_pypi_json(
            "2099.01.01",
            "https://evil.example.com/yt_dlp-2099.01.01-py3-none-any.whl",
            good_sha,
        )
        monkeypatch.setattr(
            downloader,
            "_build_urllib_opener",
            lambda proxy="": FakeOpener({downloader.PYPI_YTDLP_JSON_URL: pypi_evil}),
        )
        with pytest.raises(RuntimeError, match="安全白名单"):
            downloader.update_ytdlp_core(override_dir=override_dir)

        # 3. SHA256 校验失败被拒绝
        whl_url = "https://files.pythonhosted.org/packages/yt_dlp-2099.01.01-py3-none-any.whl"
        pypi_bad_sha = make_pypi_json("2099.01.01", whl_url, "0" * 64)
        monkeypatch.setattr(
            downloader,
            "_build_urllib_opener",
            lambda proxy="": FakeOpener(
                {downloader.PYPI_YTDLP_JSON_URL: pypi_bad_sha, whl_url: whl_bytes}
            ),
        )
        with pytest.raises(RuntimeError, match="SHA256"):
            downloader.update_ytdlp_core(override_dir=override_dir)

        # 4. 正常更新并原子落盘
        pypi_ok = make_pypi_json("2099.01.01", whl_url, good_sha)
        monkeypatch.setattr(
            downloader,
            "_build_urllib_opener",
            lambda proxy="": FakeOpener(
                {downloader.PYPI_YTDLP_JSON_URL: pypi_ok, whl_url: whl_bytes}
            ),
        )
        res_ok = downloader.update_ytdlp_core(override_dir=override_dir)
        assert res_ok["updated"] is True
        assert res_ok["restart_required"] is True
        assert (override_dir / "yt_dlp" / "__init__.py").is_file()

    def test_ytdlp_http_endpoints(self, api_server, monkeypatch):
        st, body = request_api(api_server.base_url, "GET", "/api/ytdlp/status")
        assert st == 200 and body["ok"] is True
        assert "version" in body

        monkeypatch.setattr(
            api_server.manager,
            "check_ytdlp_update",
            lambda: {
                "current_version": "2025.01.01",
                "latest_version": "2099.01.01",
                "has_update": True,
                "wheel_url": "",
                "wheel_sha256": "",
            },
        )
        st, body = request_api(api_server.base_url, "POST", "/api/ytdlp/check", {})
        assert st == 200 and body["has_update"] is True

        monkeypatch.setattr(
            api_server.manager,
            "update_ytdlp",
            lambda force=False: {
                "current_version": "2025.01.01",
                "latest_version": "2099.01.01",
                "updated": True,
                "restart_required": True,
                "message": "已更新",
            },
        )
        st, body = request_api(api_server.base_url, "POST", "/api/ytdlp/update", {"force": True})
        assert st == 200 and body["updated"] is True and "settings" in body
