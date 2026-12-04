# -*- coding: utf-8 -*-
"""暂停/恢复状态机测试：暂停保留 .part 断点、取消清理临时文件、暂停不受收尾竞态覆盖。

全部使用 FakeYoutubeDL，不产生真实网络请求。
"""

import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402

from conftest import wait_for_condition, wait_for_status  # noqa: E402
from fakes import FAKE  # noqa: E402

BV = "BV1GJ411x7h7"


class TestPauseDuringDownload:
    def test_pause_running_task_keeps_part_files(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True

        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        wait_for_condition(
            lambda: mgr.get_task(task.id).progress > 0,
            timeout=8,
            message="任务未产生进度回调",
        )

        assert mgr.pause_task(task.id) is True
        final = wait_for_status(mgr, task.id, "paused", timeout=10)
        assert "暂停" in final.error
        assert final.error_code == downloader.ERR_PAUSED

        dl_dir = Path(mgr.settings.download_dir)
        # 暂停必须保留 .part 断点文件（与取消行为相反）
        wait_for_condition(
            lambda: list(dl_dir.glob("*.part*")),
            timeout=3,
            message="暂停后 .part 断点文件被误删",
        )

    def test_resume_after_pause_completes_download(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.pause_task(task.id)
        wait_for_status(mgr, task.id, "paused", timeout=10)

        # 继续 = 以相同参数重新提交任务，yt-dlp 依据 continuedl 从 .part 断点续传
        resumed = mgr.create_download_task(task.raw_input, quality=task.quality)
        FAKE.mode = "instant"
        wait_for_status(mgr, resumed.id, "completed", timeout=10)
        assert resumed.url == task.url

    def test_pause_not_overwritten_by_worker_cancel_path(self, isolated_manager):
        """暂停与 hook 中断几乎同时发生时，暂停状态不得被覆盖为 cancelled。"""
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.pause_task(task.id)
        final = wait_for_status(mgr, task.id, {"paused", "completed"}, timeout=10)
        assert final.status == "paused"

    def test_pause_at_finish_with_complete_file_marks_completed(self, isolated_manager):
        """暂停请求恰好在下载完成后才处理：文件已完整落盘应标记完成而非暂停。"""
        mgr = isolated_manager
        FAKE.mode = "block_until_event"
        release = threading.Event()
        FAKE.release_event = release
        task = mgr.create_download_task(BV)
        # 等待真正进入下载（status 已是 downloading，且 fake 已构造）再暂停，
        # 避免暂停落在排队阶段被 worker 提前返回
        wait_for_condition(
            lambda: len(FAKE.entered) >= 1
            and mgr.get_task(task.id).status == "downloading",
            timeout=8,
            message="任务未真正进入下载阶段",
        )
        mgr.pause_task(task.id)
        release.set()
        # 暂停先短暂生效（任务置 paused），下载放行完成后应收敛为 completed
        final = wait_for_status(mgr, task.id, "completed", timeout=10)
        assert final.status == "completed"


class TestPauseQueuedTask:
    def test_pause_queued_task_never_starts_download(self, isolated_manager):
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
        assert mgr.pause_task(t3.id) is True
        assert mgr.get_task(t3.id).status == "paused"

        release.set()
        wait_for_status(mgr, t1, "completed")
        wait_for_status(mgr, t2, "completed")
        # 暂停的排队任务从未真正进入下载，且状态不被 worker 收尾覆盖
        assert t3.url not in [f.url for f in FAKE.entered]
        assert mgr.get_task(t3.id).status == "paused"

    def test_pause_unknown_task_returns_false(self, isolated_manager):
        assert isolated_manager.pause_task("no-such-id") is False

    def test_cancel_after_pause_keeps_paused(self, isolated_manager):
        """先暂停再取消：暂停是用户最终意图，状态保持 paused。"""
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.pause_task(task.id)
        wait_for_status(mgr, task.id, "paused", timeout=10)
        assert mgr.cancel_task(task.id) is True
        assert mgr.get_task(task.id).status == "paused"


class TestPauseLifecycle:
    def test_paused_task_not_cleared_by_clear_finished(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.pause_task(task.id)
        wait_for_status(mgr, task.id, "paused", timeout=10)

        assert mgr.clear_finished_tasks() == 0
        assert mgr.get_task(task.id) is not None

    def test_paused_task_survives_restart(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        mgr.pause_task(task.id)
        wait_for_status(mgr, task.id, "paused", timeout=10)

        mgr2 = downloader.DownloadManager(data_dir=mgr.history_file.parent)
        restarted = mgr2.get_task(task.id)
        assert restarted is not None
        assert restarted.status == "paused"
        assert restarted.error_code == downloader.ERR_PAUSED

    def test_delete_paused_task_with_file_cleans_artifacts(self, isolated_manager):
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True
        task = mgr.create_download_task(BV)
        wait_for_status(mgr, task.id, "downloading", timeout=8)
        # 等首次进度回调记录目标文件名（未完成任务删除时据此定位 .part 残留）
        wait_for_condition(
            lambda: mgr.get_task(task.id).filename,
            timeout=8,
            message="任务未产生进度回调（filename 未记录）",
        )
        mgr.pause_task(task.id)
        wait_for_status(mgr, task.id, "paused", timeout=10)

        # 构造 .part-FragN 分片与 .ytdl 残留，验证删除时全部清理
        target = Path(mgr.settings.download_dir) / "fake_video [f1].mp4"
        frag = target.with_name(target.name + ".part-Frag123")
        ytdl = target.with_name(target.name + ".ytdl")
        frag.write_bytes(b"frag")
        ytdl.write_bytes(b"state")

        assert mgr.delete_task(task.id, delete_file=True) is True
        assert not list(Path(mgr.settings.download_dir).glob("fake_video*"))
