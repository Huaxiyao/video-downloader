# -*- coding: utf-8 -*-
"""并发压力与状态一致性测试：批量并发、取消风暴、轮询/SSE 状态一致性。

全部使用 FakeYoutubeDL，不产生真实网络请求。
"""

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402
import server as server_mod  # noqa: E402

from conftest import request_api, wait_for_condition, wait_for_status  # noqa: E402
from fakes import FAKE  # noqa: E402

BV = "BV1GJ411x7h7"
VALID_STATUSES = {"queued", "downloading", "merging", "completed", "failed", "cancelled", "paused"}


class TestBulkConcurrency:
    def test_20_tasks_all_complete_and_slots_released(self, isolated_manager):
        """20 个并发任务的批量压力：全部完成、槽位归零、无状态丢失。"""
        mgr = isolated_manager
        FAKE.mode = "instant"
        FAKE.progress_steps = 3

        tasks = [mgr.create_download_task(f"https://www.bilibili.com/video/{BV}?p={i}") for i in range(20)]
        for t in tasks:
            wait_for_status(mgr, t, "completed", timeout=20)

        statuses = {mgr.get_task(t.id).status for t in tasks}
        assert statuses == {"completed"}
        wait_for_condition(
            lambda: mgr._active_downloads == 0, timeout=5, message="并发槽位未全部释放"
        )
        # 历史持久化包含全部任务
        history = json.loads(mgr.history_file.read_text(encoding="utf-8"))
        assert len(history) == 20

    def test_cancellation_storm_from_multiple_threads(self, isolated_manager):
        """取消风暴：10 个慢任务 + 多线程同时取消，全部收敛为 cancelled，.part 清理干净。"""
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True

        tasks = [mgr.create_download_task(f"https://www.bilibili.com/video/{BV}?p={i}") for i in range(10)]
        wait_for_condition(
            lambda: sum(1 for t in tasks if mgr.get_task(t.id).status == "downloading") >= 2,
            timeout=8,
            message="没有任务进入下载",
        )

        errors: list[Exception] = []

        def canceller(offset):
            try:
                time.sleep(offset * 0.01)
                for t in tasks:
                    mgr.cancel_task(t.id)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=canceller, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        for t in tasks:
            wait_for_status(mgr, t, "cancelled", timeout=15)
        assert not errors
        wait_for_condition(
            lambda: mgr._active_downloads == 0, timeout=5, message="并发槽位未全部释放"
        )
        dl_dir = Path(mgr.settings.download_dir)
        wait_for_condition(
            lambda: not list(dl_dir.glob("*.part*")),
            timeout=8,
            message="取消风暴后仍有 .part 残留",
        )

    def test_pause_and_cancel_mixed_storm(self, isolated_manager):
        """暂停与取消混合并发：最终状态只会是 paused / cancelled，二者互不覆盖。"""
        mgr = isolated_manager
        FAKE.mode = "slow_until_cancelled"
        FAKE.spawn_part_file = True

        tasks = [mgr.create_download_task(f"https://www.bilibili.com/video/{BV}?p={i}") for i in range(6)]
        wait_for_condition(
            lambda: sum(1 for t in tasks if mgr.get_task(t.id).status == "downloading") >= 2,
            timeout=8,
        )
        for i, t in enumerate(tasks):
            if i % 2 == 0:
                mgr.pause_task(t.id)
            else:
                mgr.cancel_task(t.id)

        for i, t in enumerate(tasks):
            expected = "paused" if i % 2 == 0 else "cancelled"
            final = wait_for_status(mgr, t, expected, timeout=15)
            assert final.status == expected
        wait_for_condition(
            lambda: mgr._active_downloads == 0, timeout=5, message="并发槽位未全部释放"
        )


class TestPollingConsistency:
    def test_api_tasks_snapshot_invariants_under_activity(self, api_server):
        """下载进行中反复拉取 /api/tasks，断言快照状态/进度/速度字段始终自洽。"""
        FAKE.mode = "slow_until_cancelled"
        FAKE.progress_steps = 0
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "downloading", timeout=10)

        seen_downloading = False
        for _ in range(15):
            time.sleep(0.03)  # 模拟真实轮询节奏，避免全程在毫秒级快照内完成
            _, snapshot = request_api(api_server.base_url, "GET", "/api/tasks")
            match = next(t for t in snapshot["tasks"] if t["id"] == task_id)
            assert match["status"] in VALID_STATUSES
            assert 0.0 <= float(match["progress"]) <= 100.0
            assert float(match["speed"]) >= 0.0
            assert isinstance(match["downloaded_bytes"], int)
            assert isinstance(match["file_exists"], bool)
            if match["status"] == "downloading":
                seen_downloading = True
                # 进度单调不减
                if hasattr(self, "_last_progress"):
                    assert match["progress"] >= self._last_progress - 1e-6
                self._last_progress = match["progress"]
            if match["status"] == "completed":
                break

        assert seen_downloading, "快照序列中未观测到 downloading 状态"
        # 覆盖率插桩会显著拖慢 fake 的进度循环，给足余量
        wait_for_status(api_server.manager, task_id, "completed", timeout=30)
        # 完成后最终快照：进度 100、有输出文件
        _, snapshot = request_api(api_server.base_url, "GET", "/api/tasks")
        final = next(t for t in snapshot["tasks"] if t["id"] == task_id)
        assert final["progress"] == 100.0
        assert final["file_exists"] is True

    def test_cancel_via_api_reflected_immediately_in_next_poll(self, api_server):
        FAKE.mode = "slow_until_cancelled"
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV})
        task_id = data["task"]["id"]
        wait_for_status(api_server.manager, task_id, "downloading", timeout=8)

        request_api(api_server.base_url, "POST", f"/api/tasks/{task_id}/cancel")
        _, snapshot = request_api(api_server.base_url, "GET", "/api/tasks")
        # cancel_task 同步置 cancelled，下一次轮询立即可见
        match = next(t for t in snapshot["tasks"] if t["id"] == task_id)
        assert match["status"] == "cancelled"
        assert match["error"] == "已取消下载"


class TestSseVsPolling:
    def test_sse_stream_survives_polling_traffic(self, api_server):
        """SSE 连接保持期间，另一个客户端的高频轮询不影响推送完整性。"""
        import urllib.request

        FAKE.mode = "instant"
        _, data = request_api(api_server.base_url, "POST", "/api/download", {"text": BV})
        task_id = data["task"]["id"]

        req = urllib.request.Request(f"{api_server.base_url}/api/events")
        with urllib.request.urlopen(req, timeout=10) as resp:
            # 同时在另一连接上高频轮询
            for _ in range(5):
                request_api(api_server.base_url, "GET", "/api/tasks")

            got_completed = False
            deadline = time.time() + 8
            while time.time() < deadline:
                line = resp.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("data: "):
                    payload = json.loads(line[6:])
                    for t in payload["tasks"]:
                        if t["id"] == task_id and t["status"] == "completed":
                            got_completed = True
                if got_completed:
                    break
            assert got_completed, "SSE 在轮询干扰下未推送完成状态"

    def test_sse_heartbeat_sent_when_idle(self, api_server):
        """无任务变化时 SSE 保持心跳注释行（保活）。"""
        import urllib.request

        req = urllib.request.Request(f"{api_server.base_url}/api/events")
        with urllib.request.urlopen(req, timeout=20) as resp:
            # 心跳间隔 12s，上限等待 14s 内应出现 ": ping"
            deadline = time.time() + 14
            got_ping = False
            while time.time() < deadline:
                line = resp.readline().decode("utf-8")
                if line.startswith(": ping"):
                    got_ping = True
                    break
                if not line:
                    break
            assert got_ping, "空闲期间未收到 SSE 心跳"
