# -*- coding: utf-8 -*-
"""yt-dlp / 图片代理的可编程替身：不产生真实网络请求，可模拟进度回调、阻塞、异常与 .part 残留文件。"""

import os
import threading
import time
import urllib.error
from pathlib import Path


class FakeConfig:
    """FakeYoutubeDL 的全局行为配置（每个用例自行设定，fixture 自动重置）。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.mode = "instant"  # instant | block_until_event | slow_until_cancelled | raise_on_start | raise_on_finish
        self.error = RuntimeError("模拟的网络错误")
        self.release_event = None  # threading.Event，block_until_event 模式的放行信号
        self.info = None  # extract_info 返回的 info 覆盖
        self.spawn_part_file = False  # 下载开始前生成 .part 残留文件（用于断点续传清理验证）
        self.progress_steps = 0  # instant 模式回调 progress_hooks 的次数
        self.fire_finished_hook = False  # instant 模式结束时回调 status=finished 的 progress hook
        self.fire_postprocessor = False  # instant 模式结束时回调 postprocessor_hooks
        self.omit_requested = False  # 返回 info 中不带 requested_downloads（测试文件路径回退逻辑）
        self.written_ext = "mp4"  # 实际写盘的扩展名（测试扩展名变化回退逻辑）
        self.entered = []  # 已创建实例的记录（观察实际开始下载的任务）
        self.lock = threading.Lock()


FAKE = FakeConfig()


class FakeImageResp:
    def __init__(self, data=b"fake-image", ctype="image/jpeg", headers=None):
        self._data = data
        self.headers = headers or {"Content-Type": ctype}

    def read(self, size=-1):
        return self._data

    def close(self):
        pass


class FakeImageOpener:
    """替代 urllib 的 opener：按脚本返回响应 / 抛重定向 / 抛异常。"""

    def __init__(self, behavior):
        self.behavior = behavior  # 响应列表 / 异常 / ("redirect", code, location)
        self.last_url = None

    def open(self, req, timeout=0):
        self.last_url = req.full_url
        item = self.behavior.pop(0) if isinstance(self.behavior, list) else self.behavior
        if isinstance(item, tuple) and item and item[0] == "redirect":
            exc = urllib.error.HTTPError(req.full_url, item[1], "redirect", {}, None)
            exc.headers = {"Location": item[2]}
            raise exc
        if isinstance(item, Exception):
            raise item
        return item


class FakeYoutubeDL:
    """替代 yt_dlp.YoutubeDL：记录 opts、按 FAKE 配置执行。"""

    def __init__(self, opts=None):
        self.opts = dict(opts or {})
        self.url = None
        with FAKE.lock:
            FAKE.entered.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _target_file(self, ext="mp4"):
        outtmpl = str(self.opts.get("outtmpl") or "")
        directory = os.path.dirname(outtmpl) or "."
        return os.path.join(directory, "fake_video [f1]." + ext)

    def prepare_filename(self, info):
        return self._target_file()

    def _fire_progress(self, step):
        payload = {
            "status": "downloading",
            "downloaded_bytes": step * 100,
            "total_bytes": 1000,
            "speed": 64.0,
            "eta": 3,
            "filename": self._target_file(),
        }
        for hook in self.opts.get("progress_hooks") or []:
            hook(payload)

    def _finish_payload(self, base_info):
        target = self._target_file(ext=FAKE.written_ext)
        Path(target).write_bytes(b"fake-video-bytes")
        payload = dict(base_info)
        if not FAKE.omit_requested:
            payload["requested_downloads"] = [{"filepath": target}]
        return payload

    def _fire_finished(self, base_info):
        """模拟 yt-dlp 的 status=finished 进度回调（下载完成进入合并阶段）。"""
        payload = {"status": "finished", "filename": self._target_file()}
        for hook in self.opts.get("progress_hooks") or []:
            hook(payload)

    def _fire_postprocessor(self, base_info):
        """模拟 postprocessor_hooks 回调（拿到转换后的最终文件路径）。"""
        payload = {"info_dict": {"filepath": self._target_file()}}
        for hook in self.opts.get("postprocessor_hooks") or []:
            hook(payload)

    def extract_info(self, url, download=False):
        self.url = url
        # 进入即锁定本次调用的行为模式，测试中随后修改 FAKE.mode 不影响已开始的调用
        mode = FAKE.mode
        self.mode_used = mode
        base_info = FAKE.info or {
            "id": "f1",
            "title": "测试视频标题",
            "uploader": "测试UP主",
            "duration": 65,
            "thumbnail": "",
        }

        if mode == "raise_on_start":
            raise FAKE.error

        if mode == "raise_on_finish":
            self._fire_progress(1)
            if FAKE.release_event:
                FAKE.release_event.wait(timeout=8)
            raise FAKE.error

        if mode == "block_until_event":
            if FAKE.release_event:
                FAKE.release_event.wait(timeout=8)
            return self._finish_payload(base_info)

        if mode == "slow_until_cancelled":
            if FAKE.spawn_part_file:
                Path(self._target_file(ext="mp4.part")).write_bytes(b"partial")
            for step in range(1, 500):
                # progress hook 抛出 DownloadCancelled 时中断下载（与真实 yt-dlp 行为一致）
                self._fire_progress(step)
                time.sleep(0.02)
            return self._finish_payload(base_info)

        # instant：立即完成
        for step in range(1, FAKE.progress_steps + 1):
            self._fire_progress(step)
        if FAKE.fire_finished_hook:
            self._fire_finished(base_info)
        if FAKE.fire_postprocessor:
            self._fire_postprocessor(base_info)
        return self._finish_payload(base_info)
