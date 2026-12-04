# -*- coding: utf-8 -*-
"""pytest 公共 fixture：环境隔离、yt-dlp 替身注入、HTTP 测试服务与等待辅助。"""

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402
import server as server_mod  # noqa: E402

from fakes import FAKE, FakeYoutubeDL  # noqa: E402


@pytest.fixture()
def isolated_manager(tmp_path, monkeypatch):
    """返回设置/历史/cookies/下载目录全部隔离在 tmp_path 的 DownloadManager，
    同时把 yt-dlp 替换为 FakeYoutubeDL（不产生真实网络请求与磁盘污染）。"""
    FAKE.reset()
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    data_dir.mkdir()
    dl_dir.mkdir()
    monkeypatch.setattr(downloader, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYoutubeDL))
    mgr = downloader.DownloadManager(data_dir=data_dir)
    mgr.save_settings({"download_dir": str(dl_dir)})
    yield mgr


@pytest.fixture()
def api_server(isolated_manager, monkeypatch):
    """基于隔离 manager 的本地 HTTP 测试服务。"""
    monkeypatch.setattr(server_mod, "manager", isolated_manager)
    httpd = server_mod.create_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(base_url=f"http://127.0.0.1:{port}", manager=isolated_manager)
    httpd.shutdown()
    httpd.server_close()


# ---------- 测试辅助 ----------

def request_api(base_url, method, path, payload=None):
    """发送 HTTP 请求并返回 (status, 解析后的 JSON 或原始文本)。"""
    url = f"{base_url}{path}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    elif method == "POST":
        data = b"{}"
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        return status, json.loads(raw)
    except (ValueError, TypeError):
        return status, raw


def wait_for_condition(predicate, timeout=8.0, interval=0.02, message="条件未满足"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"{message}（等待 {timeout}s 超时）")


def wait_for_status(manager, task_id, statuses, timeout=10.0):
    task_id = getattr(task_id, "id", task_id)  # 允许直接传 DownloadTask 对象
    if isinstance(statuses, str):
        statuses = {statuses}
    statuses = set(statuses)

    def current():
        t = manager.get_task(task_id)
        return t.status if t else None

    wait_for_condition(
        lambda: current() in statuses,
        timeout=timeout,
        message=f"任务 {task_id} 未进入状态 {statuses}，当前：{current()}",
    )
    return manager.get_task(task_id)
