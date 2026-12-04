# -*- coding: utf-8 -*-
"""覆盖缺口补测：内部辅助函数、Cookie 模式构造、进度收尾分支、防御性异常路径。

全部使用 FakeYoutubeDL / monkeypatch，无真实网络与全局副作用。
"""

import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402
import server as server_mod  # noqa: E402

from conftest import wait_for_condition, wait_for_status  # noqa: E402
from fakes import FAKE, FakeImageOpener, FakeImageResp  # noqa: E402

BV = "BV1GJ411x7h7"
BV_URL = "https://www.bilibili.com/video/BV1GJ411x7h7"


# ---------- downloader 纯函数缺口 ----------

class TestFindFfmpegLocation:
    def test_common_path_hit(self, monkeypatch):
        monkeypatch.setattr(downloader.shutil, "which", lambda name: None)
        hits = iter([False, True, False, False])
        monkeypatch.setattr(
            downloader.os.path, "isfile", lambda p: next(hits)
        )
        assert downloader.find_ffmpeg_location() == r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"

    def test_all_missing_returns_none(self, monkeypatch):
        monkeypatch.setattr(downloader.shutil, "which", lambda name: None)
        monkeypatch.setattr(downloader.os.path, "isfile", lambda p: False)
        assert downloader.find_ffmpeg_location() is None


class TestSummarizeQualitiesBuckets:
    def test_480_and_360_buckets(self):
        options = downloader.summarize_available_qualities(
            {
                "formats": [
                    {"vcodec": "avc1", "height": 500, "tbr": 800},
                    {"vcodec": "avc1", "height": 300, "tbr": 400},
                ]
            }
        )
        values = [o["value"] for o in options]
        assert "480" in values and "360" in values

    def test_invalid_height_skipped(self):
        options = downloader.summarize_available_qualities(
            {
                "formats": [
                    {"vcodec": "avc1", "height": "720"},  # 非法类型
                    {"vcodec": "avc1", "height": None},
                    {"vcodec": "none", "height": 720},
                ]
            }
        )
        assert [o["value"] for o in options] == ["best", "audio_mp3", "audio_m4a"]


class TestMiscPureFunctions:
    def test_extract_all_urls_av_fallback(self):
        items = downloader.extract_all_urls("链接1 av170001 链接2 AV9888")
        assert [i["url"] for i in items] == [
            "https://www.bilibili.com/video/av170001",
            "https://www.bilibili.com/video/av9888",
        ]

    def test_resolve_short_url_empty_geturl_falls_back(self, monkeypatch):
        class EmptyResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def geturl(self):
                return ""

        monkeypatch.setattr(
            downloader.urllib.request, "urlopen", lambda req, timeout=0: EmptyResp()
        )
        url = "https://b23.tv/abcDEF1"
        assert downloader.resolve_short_url_if_needed(url) == url

    def test_to_public_dict_stat_oserror(self, monkeypatch, tmp_path):
        def boom():
            raise OSError("stat failed")

        settings = downloader.AppSettings()
        monkeypatch.setattr(
            type(tmp_path), "stat", lambda self, **kw: boom(), raising=False
        )
        data = settings.to_public_dict(tmp_path)
        assert data["has_cookies_file"] is False


class TestCorruptBackupGuards:
    def test_backup_corrupt_file_rename_oserror_swallowed(self, isolated_manager, monkeypatch):
        mgr = isolated_manager

        def raise_rename(self, target):
            raise OSError("cannot rename")

        monkeypatch.setattr(type(mgr.settings_file), "rename", raise_rename)
        # 不抛异常即通过（防御路径）
        downloader.DownloadManager._backup_corrupt_file(mgr.settings_file)

    def test_load_settings_empty_download_dir_resets_default(self, isolated_manager):
        mgr = isolated_manager
        mgr.settings_file.write_text(
            '{"download_dir": "", "cookie_mode": "none"}', encoding="utf-8"
        )
        mgr2 = downloader.DownloadManager(data_dir=mgr.settings_file.parent)
        assert mgr2.settings.download_dir == str(downloader.DEFAULT_DOWNLOAD_DIR)

    def test_save_settings_empty_dir_rejected(self, isolated_manager):
        with pytest.raises(ValueError, match="路径无效"):
            isolated_manager.save_settings({"download_dir": "   "})


# ---------- Cookie 模式构造 yt-dlp opts ----------

class TestBuildYdlOptsCookieModes:
    def test_douyin_referer_header(self, isolated_manager):
        mgr = isolated_manager
        opts = mgr._build_ydl_base_opts("douyin")
        assert opts["http_headers"]["Referer"] == "https://www.douyin.com/"

    def test_browser_cookie_mode(self, isolated_manager):
        mgr = isolated_manager
        mgr.save_settings({"cookie_mode": "browser", "cookie_browser": "firefox"})
        opts = mgr._build_ydl_base_opts("bilibili")
        assert opts["cookiesfrombrowser"] == ("firefox",)

    def test_file_cookie_mode(self, isolated_manager):
        mgr = isolated_manager
        mgr.save_settings({"cookie_mode": "file"})
        mgr.save_cookies_txt("# Netscape HTTP Cookie File\ndata")
        opts = mgr._build_ydl_base_opts("bilibili")
        assert opts["cookiefile"] == str(mgr.cookies_txt_file)

    def test_raw_cookie_bilibili(self, isolated_manager):
        mgr = isolated_manager
        mgr.save_settings({"cookie_mode": "raw", "raw_cookie_bilibili": "SESSDATA=abc; buvid=x"})
        opts = mgr._build_ydl_base_opts("bilibili")
        assert "SESSDATA=abc" in opts["http_headers"]["Cookie"]
        assert opts["cookiefile"] == str(mgr.raw_cookies_cache_file)
        assert mgr.raw_cookies_cache_file.read_text(encoding="utf-8").startswith("# Netscape")

    def test_raw_cookie_douyin_and_general_fallback(self, isolated_manager):
        mgr = isolated_manager
        mgr.save_settings(
            {
                "cookie_mode": "raw",
                "raw_cookie_bilibili": "",
                "raw_cookie_douyin": "ttwid=dy",
                "raw_cookie_general": "gen=1",
            }
        )
        opts = mgr._build_ydl_base_opts("douyin")
        assert "ttwid=dy" in opts["http_headers"]["Cookie"]

        mgr.save_settings({"raw_cookie_douyin": "", "raw_cookie_general": "gen=1"})
        opts = mgr._build_ydl_base_opts("douyin")
        assert "gen=1" in opts["http_headers"]["Cookie"]


# ---------- 任务执行内部分支 ----------

class TestExecuteInternalBranches:
    def test_execute_download_missing_task_returns(self, isolated_manager):
        # 任务不存在时静默返回，不抛异常
        isolated_manager._execute_download("no-such-id", threading.Event())

    def test_execute_download_paused_task_skips_download(self, isolated_manager):
        """排队中的任务被暂停：worker 感知后不启动下载、不覆盖暂停状态。"""
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release
        # 占满 2 个并发槽位
        blockers = [mgr.create_download_task(f"BV1GJ411x7h{i}") for i in range(2)]
        wait_for_condition(
            lambda: len(FAKE.entered) >= 2
            and all(getattr(f, "mode_used", None) == "block_until_event" for f in FAKE.entered[:2]),
            timeout=8,
            message="阻塞任务未真正进入下载",
        )
        queued = mgr.create_download_task("BV1GJ411x7h9")
        wait_for_condition(lambda: mgr.get_task(queued.id).status == "queued", timeout=5)
        mgr.pause_task(queued.id)
        assert mgr.get_task(queued.id).status == "paused"

        release.set()
        for t in blockers:
            wait_for_status(mgr, t, "completed", timeout=10)
        # 暂停的任务从未进入下载，状态保持 paused
        assert queued.url not in [f.url for f in FAKE.entered]
        assert mgr.get_task(queued.id).status == "paused"

    def test_mark_task_finished_checked_direct(self, isolated_manager):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        # 已结束任务不被收尾函数覆盖
        mgr._mark_task_finished_checked(task.id, "cancelled", "x")
        assert mgr.get_task(task.id).status == "completed"
        # 进行中状态则正常收尾
        mgr.get_task(task.id).status = "downloading"
        mgr._mark_task_finished_checked(task.id, "failed", "boom", downloader.ERR_UNKNOWN)
        final = mgr.get_task(task.id)
        assert final.status == "failed"
        assert final.error_code == downloader.ERR_UNKNOWN

    def test_cleanup_part_files_direct(self, isolated_manager, tmp_path):
        base = tmp_path / "video [id].mp4"
        base.write_bytes(b"done")
        part = tmp_path / "video [id].mp4.part"
        part.write_bytes(b"p")
        ytdl = tmp_path / "video [id].mp4.ytdl"
        ytdl.write_bytes(b"y")
        downloader.DownloadManager._cleanup_part_files({"final": str(base)})
        assert not part.exists()
        assert not ytdl.exists()
        assert base.exists()  # 成品不受影响
        # 空 holder 不做任何事
        downloader.DownloadManager._cleanup_part_files({})

    def test_delete_task_without_output_and_filename(self, isolated_manager):
        mgr = isolated_manager
        stale = downloader.DownloadTask(
            id="stale1", url="u", raw_input="u", platform="bilibili",
            quality="best", status="failed",
        )
        mgr.tasks["stale1"] = stale
        mgr.task_order.insert(0, "stale1")
        assert mgr.delete_task("stale1", delete_file=True) is True

    def test_delete_task_cleanup_oserror_swallowed(self, isolated_manager, monkeypatch):
        mgr = isolated_manager
        FAKE.mode = "instant"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        output = Path(task.output_path)

        def raise_unlink(self):
            raise OSError("locked")

        monkeypatch.setattr(type(output), "unlink", raise_unlink)
        # 清理失败不影响记录删除
        assert mgr.delete_task(task.id, delete_file=True) is True
        monkeypatch.undo()
        output.unlink(missing_ok=True)


# ---------- 下载收尾竞态与错误分支 ----------

class TestFinishRaceBranches:
    def test_cancel_at_finish_marks_cancelled(self, isolated_manager):
        """取消请求先于下载完成处理：最终状态必须是 cancelled。"""
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release
        task = mgr.create_download_task(BV)
        # 等待真正进入 extract_info（状态已 downloading 且 fake 已构造）
        deadline = threading.Event()

        import time as _time

        t0 = _time.time()
        while _time.time() - t0 < 8:
            if len(FAKE.entered) >= 1 and mgr.get_task(task.id).status == "downloading":
                deadline.set()
                break
            _time.sleep(0.01)
        assert deadline.is_set(), "任务未进入下载"

        mgr.cancel_task(task.id)
        release.set()
        final = wait_for_status(mgr, task.id, "cancelled", timeout=10)
        assert final.error_code == downloader.ERR_CANCELLED
        # 取消不保留成品文件残留（.part 由 cleanup 处理，成品此刻尚未写盘）

    def test_exception_after_cancel_marks_cancelled(self, isolated_manager):
        """取消后下载抛普通异常（hook 中断）：不得标成 failed。"""
        mgr = isolated_manager
        FAKE.mode = "raise_on_finish"
        FAKE.error = RuntimeError("hook interrupted")
        release = threading.Event()
        FAKE.release_event = release
        task = mgr.create_download_task(BV)

        import time as _time

        t0 = _time.time()
        entered = False
        while _time.time() - t0 < 8:
            if len(FAKE.entered) >= 1 and mgr.get_task(task.id).status == "downloading":
                entered = True
                break
            _time.sleep(0.01)
        assert entered, "任务未进入下载"

        mgr.cancel_task(task.id)
        release.set()
        final = wait_for_status(mgr, task.id, "cancelled", timeout=10)
        assert final.status == "cancelled"
        assert final.error_code == downloader.ERR_CANCELLED

    def test_progress_finished_hook_and_postprocessor(self, isolated_manager):
        """status=finished 进度回调 + postprocessor 回调的路径覆盖。"""
        mgr = isolated_manager
        FAKE.mode = "instant"
        FAKE.progress_steps = 2
        FAKE.fire_finished_hook = True
        FAKE.fire_postprocessor = True
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task.id, "completed", timeout=10)
        # postprocessor 回调提供了最终文件路径
        assert final.filename == "fake_video [f1].mp4"
        assert final.output_path.endswith("fake_video [f1].mp4")

    def test_playlist_download_uses_first_entry(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "instant"
        FAKE.info = {
            "_type": "playlist",
            "entries": [
                {"id": "e1", "title": "合集P1", "duration": 120, "uploader": "UP"},
                None,
                {"id": "e2", "title": "合集P2"},
            ],
        }
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task.id, "completed", timeout=10)
        assert final.title == "合集P1"
        assert final.duration_text == "02:00"

    def test_file_resolution_fallbacks(self, isolated_manager):
        """requested_downloads 缺失时回退到进度回调文件名 / prepare_filename / 扩展名探测。"""
        mgr = isolated_manager
        FAKE.mode = "instant"
        FAKE.omit_requested = True
        FAKE.written_ext = "mp3"  # 实际写盘为 mp3，prepare_filename 返回 mp4 不存在

        # 场景 1：有进度回调记录的文件名（.mp4 不存在）→ 扩展名探测命中 .mp3
        FAKE.progress_steps = 1
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task.id, "completed", timeout=10)
        assert final.filename == "fake_video [f1].mp3"

        # 场景 2：无进度回调 → prepare_filename 回退
        FAKE.progress_steps = 0
        task2 = mgr.create_download_task("BV1GJ411x7h1")
        final2 = wait_for_status(mgr, task2.id, "completed", timeout=10)
        assert final2.filename == "fake_video [f1].mp3"


