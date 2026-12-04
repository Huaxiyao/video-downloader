# -*- coding: utf-8 -*-
"""DownloadManager 任务生命周期测试：并发槽位、取消竞态、断点续传清理、持久化与内存上限。

全部使用 FakeYoutubeDL（见 fakes.py），不产生真实网络请求。
"""

import json
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402

from conftest import wait_for_condition, wait_for_status  # noqa: E402
from fakes import FAKE  # noqa: E402

BV = "BV1GJ411x7h7"
BV_URL = "https://www.bilibili.com/video/" + BV
ACTIVE_STATUSES = {"queued", "downloading", "merging"}


# ---------- 并发队列 ----------

class TestConcurrencyQueue:
    def test_max_concurrent_downloads_respected(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release

        tasks = [mgr.create_download_task(f"BV1GJ411x7h{i}") for i in range(4)]
        # 只有 2 个任务能同时进入下载，其余保持排队
        wait_for_condition(lambda: mgr._active_downloads == 2, timeout=8, message="活跃下载数未达到上限 2")
        statuses = [mgr.get_task(t.id).status for t in tasks]
        assert statuses.count("downloading") == 2, statuses
        assert statuses.count("queued") == 2, statuses

        release.set()
        for t in tasks:
            wait_for_status(mgr, t.id, "completed", timeout=10)
        assert mgr._active_downloads == 0

    def test_queue_order_frees_slot_after_failure(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release

        t1 = mgr.create_download_task(BV)
        t2 = mgr.create_download_task("BV1GJ411x7h0")
        # 等两个调用都已进入 extract_info 并锁定 block_until_event 行为
        wait_for_condition(
            lambda: len(FAKE.entered) >= 2
            and all(getattr(f, "mode_used", None) == "block_until_event" for f in FAKE.entered[:2]),
            timeout=8,
            message="两个阻塞任务未真正进入下载",
        )

        # 第三个任务排队；前两个放行失败后，槽位应被释放供后续任务使用
        FAKE.mode = "raise_on_start"
        t3 = mgr.create_download_task("BV1GJ411x7h1")
        wait_for_condition(lambda: mgr.get_task(t3.id).status == "queued", timeout=5)

        release.set()
        wait_for_status(mgr, t1, "completed")
        wait_for_status(mgr, t2, "completed")
        wait_for_status(mgr, t3, "failed", timeout=10)
        assert mgr._active_downloads == 0


# ---------- 取消任务 ----------

class TestCancelTask:
    def test_cancel_running_task_cleans_part_files(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True

        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        # 等第一次进度回调完成（已知输出文件名后再取消，才能验证 .part 清理）
        wait_for_condition(
            lambda: mgr.get_task(task.id).progress > 0,
            timeout=8,
            message="任务未产生进度回调",
        )
        assert mgr.cancel_task(task.id) is True

        final = wait_for_status(mgr, task.id, "cancelled", timeout=10)
        assert "取消" in final.error
        # .part 清理由 worker 异步执行（收到取消中断后），轮询等待其完成
        dl_dir = Path(mgr.settings.download_dir)
        wait_for_condition(
            lambda: not list(dl_dir.glob("*.part*")),
            timeout=8,
            message="worker 未清理 .part 残留文件",
        )

    def test_cancel_queued_task_never_starts_download(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release

        t1 = mgr.create_download_task(BV)
        t2 = mgr.create_download_task("BV1GJ411x7h0")
        wait_for_condition(
            lambda: len(FAKE.entered) >= 2
            and all(getattr(f, "mode_used", None) == "block_until_event" for f in FAKE.entered[:2]),
            timeout=8,
            message="两个阻塞任务未真正进入下载",
        )

        t3 = mgr.create_download_task("BV1GJ411x7h1")
        wait_for_condition(lambda: mgr.get_task(t3.id).status == "queued", timeout=5)
        assert mgr.cancel_task(t3.id) is True
        assert mgr.get_task(t3.id).status == "cancelled"

        release.set()
        wait_for_status(mgr, t1, "completed")
        wait_for_status(mgr, t2, "completed")

        # 取消的排队任务从未真正进入下载
        entered_urls = [f.url for f in FAKE.entered]
        assert t3.url not in entered_urls
        # 状态不被并发完成路径覆盖
        assert mgr.get_task(t3.id).status == "cancelled"

    def test_cancel_unknown_task_returns_false(self, isolated_manager):
        assert isolated_manager.cancel_task("no-such-id") is False

    def test_cancel_completed_task_keeps_completed(self, isolated_manager):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        assert mgr.cancel_task(task.id) is True
        assert mgr.get_task(task.id).status == "completed"

    def test_cancel_at_finish_not_overridden_to_completed(self, isolated_manager):
        """取消与完成几乎同时发生时，用户取消语义优先。"""
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.cancel_task(task.id)
        final = wait_for_status(mgr, task.id, {"cancelled", "completed"}, timeout=10)
        # 不允许出现 completed（取消请求已发生）
        assert final.status == "cancelled"
        assert final.progress < 100.0


# ---------- 画质白名单 ----------

class TestQualityValidation:
    @pytest.mark.parametrize("bad_quality", ["hacker", "best;rm -rf", "1080p", "id:"])
    def test_invalid_quality_rejected(self, isolated_manager, bad_quality):
        with pytest.raises(ValueError):
            isolated_manager.create_download_task(BV, quality=bad_quality)

    def test_dangerous_format_id_rejected(self, isolated_manager):
        with pytest.raises(ValueError):
            isolated_manager.create_download_task(BV, quality="id:best+bad$(calc)")

    def test_valid_id_format_accepted(self, isolated_manager):
        task = isolated_manager.create_download_task(BV, quality="id:137")
        assert task.quality == "id:137"
        wait_for_status(isolated_manager, task.id, "completed")

    def test_all_official_qualities_accepted(self, isolated_manager):
        for q in ("best", "2160", "1080", "720", "480", "360", "audio_mp3", "audio_m4a"):
            task = isolated_manager.create_download_task(BV, quality=q)
            assert task.quality == q
            wait_for_status(isolated_manager, task.id, "completed")


# ---------- 断点续传相关配置 ----------

class TestResumeSupport:
    def test_ydl_opts_enable_http_resume(self, isolated_manager):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        fake = next(f for f in FAKE.entered)
        assert fake.opts.get("continuedl") is True
        # Windows 文件名安全处理开启
        assert fake.opts.get("windowsfilenames") is True
        assert ".80B" in fake.opts["outtmpl"]

    def test_delete_task_with_file_removes_output_and_part(self, isolated_manager):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        output = Path(task.output_path)
        part = output.with_name(output.name + ".part")
        part.write_bytes(b"leftover")
        assert output.is_file()

        assert mgr.delete_task(task.id, delete_file=True) is True
        assert not output.exists()
        assert not part.exists()


# ---------- 持久化与恢复 ----------

class TestPersistence:
    def test_task_persisted_to_history_file(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        history = json.loads(mgr.history_file.read_text(encoding="utf-8"))
        assert any(h["id"] == task.id for h in history)

    def test_reopen_marks_incomplete_tasks_failed(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        stale = asdict(
            downloader.DownloadTask(
                id="hx1", url="u", raw_input="u", platform="bilibili",
                quality="best", status="downloading",
            )
        )
        mgr.history_file.write_text(json.dumps([stale]), encoding="utf-8")

        mgr2 = downloader.DownloadManager(data_dir=mgr.history_file.parent)
        t = mgr2.get_task("hx1")
        assert t.status == "failed"
        assert "未完成" in t.error

    def test_corrupt_history_file_backed_up(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        mgr.history_file.write_text("{这不是JSON", encoding="utf-8")
        mgr2 = downloader.DownloadManager(data_dir=mgr.history_file.parent)
        assert mgr2.list_tasks() == []
        backups = list(mgr.history_file.parent.glob("history.json.corrupt-*.bak"))
        assert backups, "损坏历史文件未被备份"

    def test_corrupt_settings_file_backed_up(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        mgr.settings_file.write_text("{{{bad", encoding="utf-8")
        mgr2 = downloader.DownloadManager(data_dir=mgr.settings_file.parent)
        assert mgr2.settings.cookie_mode == "none"
        backups = list(mgr.settings_file.parent.glob("settings.json.corrupt-*.bak"))
        assert backups, "损坏设置文件未被备份"

    def test_persist_history_keeps_only_recent(self, isolated_manager):
        mgr = isolated_manager
        for i in range(230):
            t = downloader.DownloadTask(
                id=f"p{i}", url="u", raw_input="u", platform="bilibili",
                quality="best", status="completed",
            )
            mgr.tasks[t.id] = t
            mgr.task_order.insert(0, t.id)
        mgr._persist_history()
        history = json.loads(mgr.history_file.read_text(encoding="utf-8"))
        assert len(history) == 200

    def test_settings_roundtrip(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        new_dir = tmp_path / "videos2"
        mgr.save_settings({"download_dir": str(new_dir), "default_quality": "720"})
        mgr2 = downloader.DownloadManager(data_dir=mgr.settings_file.parent)
        assert mgr2.settings.download_dir == str(new_dir)
        assert mgr2.settings.default_quality == "720"

    def test_save_settings_invalid_dir_raises_friendly(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        blocker = tmp_path / "blocker.txt"
        blocker.write_text("占用", encoding="utf-8")
        with pytest.raises(ValueError, match="无法创建下载目录"):
            mgr.save_settings({"download_dir": str(blocker / "sub")})


# ---------- 内存上限与查询 ----------

class TestMemoryLimitAndQueries:
    def test_inmemory_tasks_trimmed(self, isolated_manager):
        mgr = isolated_manager
        for i in range(310):
            t = downloader.DownloadTask(
                id=f"old{i}", url="u", raw_input="u", platform="bilibili",
                quality="best", status="completed",
            )
            mgr.tasks[t.id] = t
            mgr.task_order.insert(0, t.id)

        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        assert len(mgr.task_order) <= 300
        assert task.id in mgr.tasks
        # 最旧的已结束任务被清理（task_order 尾部即最旧）
        assert "old0" not in mgr.tasks

    def test_clear_finished_tasks(self, isolated_manager):
        mgr = isolated_manager
        done = mgr.create_download_task(BV)
        wait_for_status(mgr, done.id, "completed")
        FAKE.mode = "raise_on_start"
        failed = mgr.create_download_task("BV1GJ411x7h0")
        wait_for_status(mgr, failed, "failed")
        FAKE.mode = "instant"

        removed = mgr.clear_finished_tasks()
        assert removed == 2
        assert mgr.get_task(done.id) is None
        assert mgr.get_task(failed.id) is None

    def test_list_tasks_newest_first(self, isolated_manager):
        mgr = isolated_manager
        t1 = mgr.create_download_task(BV)
        t2 = mgr.create_download_task("BV1GJ411x7h0")
        wait_for_status(mgr, t1, "completed")
        wait_for_status(mgr, t2, "completed")
        ids = [t["id"] for t in mgr.list_tasks()]
        assert ids.index(t2.id) < ids.index(t1.id)

    def test_raw_input_preserved_for_retry(self, isolated_manager):
        mgr = isolated_manager
        share_text = f"【视频】 https://www.bilibili.com/video/{BV} 快看"
        task = mgr.create_download_task(share_text)
        assert task.raw_input == share_text.strip()


# ---------- 错误码、元数据净化与设置校验（加固新增） ----------

class TestErrorCodes:
    def test_failed_task_carries_error_code(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "raise_on_start"
        FAKE.error = RuntimeError("connection timed out after 20s")
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task, "failed", timeout=10)
        assert final.error_code == downloader.ERR_NETWORK
        assert "超时" in final.error or "网络" in final.error

    def test_unknown_error_maps_to_err_unknown(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "raise_on_start"
        FAKE.error = RuntimeError("完全未知的奇怪错误")
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task, "failed", timeout=10)
        assert final.error_code == downloader.ERR_UNKNOWN
        assert final.error == "完全未知的奇怪错误"

    def test_download_dir_error_code(self, isolated_manager, tmp_path):
        mgr = isolated_manager
        FAKE.mode = "instant"
        # 直接改内存设置绕过 save_settings 的保存时校验，专门验证下载期的目录错误
        blocker = tmp_path / "blocker2.txt"
        blocker.write_text("占用", encoding="utf-8")
        mgr.settings.download_dir = str(blocker / "sub")
        task = mgr.create_download_task(BV)
        final = wait_for_status(mgr, task, "failed", timeout=10)
        assert final.error_code == downloader.ERR_DOWNLOAD_DIR


class TestMetaSanitization:
    def test_meta_fields_truncated(self, isolated_manager):
        mgr = isolated_manager
        meta = {
            "title": "标" * 5000,
            "uploader": "作" * 5000,
            "duration_text": "01:02:03:04:05:06:07:08",
            "url": BV_URL,
        }
        task = mgr.create_download_task(BV_URL, prefetched_meta=meta)
        assert len(task.title) == downloader.MAX_META_TITLE_CHARS
        assert len(task.uploader) == downloader.MAX_META_UPLOADER_CHARS
        assert len(task.duration_text) == 16
        wait_for_status(mgr, task.id, "completed")

    def test_meta_thumbnail_protocol_validated(self, isolated_manager):
        mgr = isolated_manager
        meta = {
            "title": "t",
            "thumbnail": "javascript:alert(1)",
            "url": "ftp://evil.example.com/x",
        }
        task = mgr.create_download_task(BV_URL, prefetched_meta=meta)
        assert task.thumbnail == ""
        # url 协议非法时不采纳 meta.url，保持提取出的原始链接
        assert task.url.startswith("https://www.bilibili.com/")
        wait_for_status(mgr, task.id, "completed")

    def test_meta_valid_url_and_thumbnail_accepted(self, isolated_manager):
        mgr = isolated_manager
        meta = {
            "title": "预解析",
            "thumbnail": "https://i0.hdslb.com/cover.jpg",
            "url": BV_URL,
        }
        task = mgr.create_download_task(BV_URL, prefetched_meta=meta)
        assert task.thumbnail == "https://i0.hdslb.com/cover.jpg"
        wait_for_status(mgr, task.id, "completed")


class TestSettingsValidation:
    def test_invalid_cookie_mode_rejected(self, isolated_manager):
        with pytest.raises(ValueError, match="Cookie 模式"):
            isolated_manager.save_settings({"cookie_mode": "hacker"})

    def test_invalid_cookie_browser_rejected(self, isolated_manager):
        with pytest.raises(ValueError, match="浏览器"):
            isolated_manager.save_settings({"cookie_browser": "safari"})

    def test_oversized_cookie_rejected(self, isolated_manager):
        with pytest.raises(ValueError, match="过长"):
            isolated_manager.save_settings({"raw_cookie_bilibili": "a=1; " * 6000})

    def test_invalid_default_quality_rejected(self, isolated_manager):
        with pytest.raises(ValueError):
            isolated_manager.save_settings({"default_quality": "9999p"})

    def test_valid_settings_accepted(self, isolated_manager):
        s = isolated_manager.save_settings(
            {
                "cookie_mode": "browser",
                "cookie_browser": "firefox",
                "default_quality": "720",
                "raw_cookie_douyin": "ttwid=x; " * 100,
            }
        )
        assert s.cookie_mode == "browser"
        assert s.cookie_browser == "firefox"
        assert s.default_quality == "720"

    def test_unknown_key_still_ignored(self, isolated_manager):
        isolated_manager.save_settings({"not_a_key": "v"})
        assert not hasattr(isolated_manager.settings, "not_a_key")


class TestListTasksLocking:
    def test_list_tasks_file_exists_consistent(self, isolated_manager):
        mgr = isolated_manager
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "completed")
        items = mgr.list_tasks()
        assert items[0]["file_exists"] is True
        Path(task.output_path).unlink()
        assert mgr.list_tasks()[0]["file_exists"] is False

    def test_persist_history_failure_warns_to_stderr(self, isolated_manager, tmp_path, capsys):
        mgr = isolated_manager
        # 把历史文件路径替换成一个目录，写入必然失败
        bad_dir = tmp_path / "history-as-dir"
        bad_dir.mkdir()
        mgr.history_file = bad_dir
        mgr.create_download_task(BV)
        wait_for_status(mgr, mgr.task_order[0], "completed")
        captured = capsys.readouterr()
        assert "历史记录写入失败" in captured.err
