# -*- coding: utf-8 -*-
"""
B站 & 抖音视频下载器核心引擎。
负责：
1. 从整段分享文案中智能提取与规范化视频链接（支持抖音口令、b23.tv、BV/av号等）
2. 调用 yt-dlp 解析视频元信息与可用画质
3. 管理异步下载任务队列、进度回调、任务取消与持久化历史记录
4. 处理多种 Cookie 来源（无 / 浏览器自动读取 / 原始 Cookie 文本 / cookies.txt）
"""

from __future__ import annotations

import glob as glob_module
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import yt_dlp


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ["VD_DATA_DIR"]) if os.environ.get("VD_DATA_DIR") else BASE_DIR / "data"
DEFAULT_DOWNLOAD_DIR = (
    Path(os.environ["VD_DOWNLOAD_DIR"])
    if os.environ.get("VD_DOWNLOAD_DIR")
    else BASE_DIR / "downloads"
)
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"
COOKIES_TXT_FILE = DATA_DIR / "cookies.txt"
RAW_COOKIES_CACHE_FILE = DATA_DIR / "raw_cookies_generated.txt"
YTDLP_OVERRIDE_DIR = DATA_DIR / "yt_dlp_override"

DATA_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


URL_REGEX = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)
BV_REGEX = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
AV_REGEX = re.compile(r"\b(av\d+)\b", re.IGNORECASE)

# 常见的末尾干扰标点
TRAILING_PUNCT = ".,;:!?)】）】》」』'\"，。！？；：、…"

# 同时进行的下载任务上限（默认 2，支持在设置中 1~5 调整）
MAX_CONCURRENT_DOWNLOADS = 2
MAX_CONCURRENT_MIN = 1
MAX_CONCURRENT_MAX = 5
# 内存中最多保留的任务数（超限时优先清理最旧的已结束任务）
MAX_TASKS_IN_MEMORY = 300
# 持久化历史记录最多保留条数
HISTORY_KEEP_LIMIT = 200
# 合集解析最多返回的分集条目数
MAX_PLAYLIST_ENTRIES = 100

# 允许的画质档位白名单（防止任意字符串直达 yt-dlp format 表达式）
ALLOWED_QUALITIES = {"best", "2160", "1080", "720", "480", "360", "audio_mp3", "audio_m4a"}
# id:<fmt> 自定义格式中 format id 允许的字符
FORMAT_ID_REGEX = re.compile(r"[0-9A-Za-z_+\-./]+")

# Cookie 与代理配置合法取值（save_settings 白名单校验）
ALLOWED_COOKIE_MODES = {"none", "browser", "raw", "file"}
ALLOWED_COOKIE_BROWSERS = {"edge", "chrome", "firefox", "brave"}
ALLOWED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
# 设置项文本长度上限
MAX_COOKIE_TEXT_CHARS = 20000
MAX_PATH_CHARS = 1000
MAX_PROXY_CHARS = 300
MAX_TEXT_FIELD_CHARS = 2000
# 元数据字段截断上限（prefetched_meta 净化）
MAX_META_TITLE_CHARS = 300
MAX_META_UPLOADER_CHARS = 200
MAX_META_URL_CHARS = 2048

# yt-dlp 内核热更新安全常量
PYPI_YTDLP_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"
ALLOWED_WHEEL_HOSTS = ("files.pythonhosted.org",)
MAX_WHEEL_BYTES = 20 * 1024 * 1024

# 任务状态集合：进行中 / 已结束
ACTIVE_STATUSES = ("queued", "downloading", "merging")
FINISHED_STATUSES = ("completed", "failed", "cancelled")

# ---------- 结构化错误码 ----------
# 任务失败的 error_code 与 API 错误响应的 code 字段共用这套常量，
# 前端据此展示分类引导（如 Cookie 类错误提示去配置）。
ERR_INVALID_INPUT = "ERR_INVALID_INPUT"          # 输入为空 / 无法识别链接
ERR_QUALITY_UNSUPPORTED = "ERR_QUALITY_UNSUPPORTED"  # 画质档位或格式 id 不受支持
ERR_NETWORK = "ERR_NETWORK"                      # 网络超时 / 连接失败
ERR_COOKIE_REQUIRED = "ERR_COOKIE_REQUIRED"      # 需要有效 Cookie（风控 / 登录）
ERR_COOKIES_LOCKED = "ERR_COOKIES_LOCKED"        # 浏览器 Cookie 数据库被占用
ERR_FORBIDDEN = "ERR_FORBIDDEN"                  # 目标站点拒绝访问（403）
ERR_UNSUPPORTED_URL = "ERR_UNSUPPORTED_URL"      # 链接格式不受支持
ERR_VIDEO_UNAVAILABLE = "ERR_VIDEO_UNAVAILABLE"  # 视频不可访问（删除 / 私密）
ERR_PARSE_FAILED = "ERR_PARSE_FAILED"            # 解析失败
ERR_DOWNLOAD_DIR = "ERR_DOWNLOAD_DIR"            # 下载目录不可用
ERR_CANCELLED = "ERR_CANCELLED"                  # 用户取消
ERR_PAUSED = "ERR_PAUSED"                        # 用户暂停（断点保留）
ERR_INTERRUPTED = "ERR_INTERRUPTED"              # 程序中断导致任务未完成
ERR_UNKNOWN = "ERR_UNKNOWN"                      # 未分类错误


class DownloadCancelled(Exception):
    """用户主动取消/暂停下载时抛出的内部异常。"""


class InvalidInputError(ValueError):
    """输入不合法（链接无法识别等）。"""

    code = ERR_INVALID_INPUT


class QualityNotSupportedError(ValueError):
    """画质档位 / 自定义格式 id 不受支持。"""

    code = ERR_QUALITY_UNSUPPORTED


class DownloadDirError(ValueError):
    """下载目录无法创建或不可用。"""

    code = ERR_DOWNLOAD_DIR


_on_download_complete_hook: Optional[Callable[[str], None]] = None
_on_task_complete_hook: Optional[Callable[[dict[str, Any]], None]] = None
_on_progress_hook: Optional[Callable[[dict[str, Any]], None]] = None


def set_on_download_complete_hook(hook: Optional[Callable[[str], None]]) -> None:
    """注册下载完成回调（单参数路径版，保持向后兼容）。"""
    global _on_download_complete_hook
    _on_download_complete_hook = hook


def set_on_task_complete_hook(hook: Optional[Callable[[dict[str, Any]], None]]) -> None:
    """注册下载完成详情回调（携带 task_id、title、output_path、auto_cleanup_private_copy）。"""
    global _on_task_complete_hook
    _on_task_complete_hook = hook


def set_on_progress_hook(hook: Optional[Callable[[dict[str, Any]], None]]) -> None:
    """注册下载进度摘要回调（供 Android 通知栏实时进度条使用）。"""
    global _on_progress_hook
    _on_progress_hook = hook


def validate_proxy_url(proxy_url: str) -> str:
    """校验可选代理地址（仅允许 http/https/socks5/socks5h，防注入与非法协议）。"""
    text = (proxy_url or "").strip()
    if not text:
        return ""
    if len(text) > MAX_PROXY_CHARS or any(ch.isspace() for ch in text):
        raise InvalidInputError("代理地址无效：不能包含空格或换行，且长度不超过 300 字符")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise InvalidInputError(
            "代理地址格式无效，仅支持 http://、https://、socks5:// 或 socks5h://（例如 http://127.0.0.1:7890）"
        )
    return text


def get_ytdlp_version() -> str:
    """返回当前生效的 yt-dlp 版本号。"""
    try:
        from yt_dlp import version as ydl_ver

        return str(getattr(ydl_ver, "__version__", "unknown"))
    except Exception:
        return "unknown"


def _build_urllib_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    if proxy_url and proxy_url.lower().startswith(("http://", "https://")):
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return urllib.request.build_opener()


def check_ytdlp_latest(proxy_url: str = "", timeout: int = 12) -> dict[str, Any]:
    """查询 PyPI 上 yt-dlp 最新版本及 pure-Python wheel 元信息。"""
    req = urllib.request.Request(
        PYPI_YTDLP_JSON_URL,
        headers={"User-Agent": "video-downloader/2.0", "Accept": "application/json"},
    )
    opener = _build_urllib_opener(proxy_url)
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))

    latest_version = str((data.get("info") or {}).get("version") or "").strip()
    wheel_url = ""
    wheel_sha256 = ""
    for item in data.get("urls") or []:
        filename = str(item.get("filename") or "")
        if item.get("packagetype") == "bdist_wheel" and filename.endswith("py3-none-any.whl"):
            wheel_url = str(item.get("url") or "")
            wheel_sha256 = str((item.get("digests") or {}).get("sha256") or "")
            break

    current = get_ytdlp_version()
    return {
        "current_version": current,
        "latest_version": latest_version,
        "has_update": bool(latest_version and current != latest_version),
        "wheel_url": wheel_url,
        "wheel_sha256": wheel_sha256,
    }


def _safe_extract_ytdlp_wheel(wheel_path: Path, target_dir: Path) -> None:
    """安全解压 wheel 中的 yt_dlp/ 包目录到目标目录（防 Zip Slip 路径穿越）。"""
    target_resolved = target_dir.resolve()
    with zipfile.ZipFile(wheel_path, "r") as zf:
        found_pkg = False
        for member in zf.infolist():
            name = member.filename
            if member.is_dir():
                continue
            if not (name.startswith("yt_dlp/") or ".dist-info/" in name):
                continue
            dest = (target_dir / name).resolve()
            if not dest.is_relative_to(target_resolved):
                raise ValueError(f"压缩包包含非法路径：{name}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            if name == "yt_dlp/__init__.py":
                found_pkg = True
        if not found_pkg:
            raise ValueError("下载的 wheel 缺少 yt_dlp 核心包")


def update_ytdlp_core(
    override_dir: Optional[Path] = None,
    proxy_url: str = "",
    force: bool = False,
    timeout: int = 30,
) -> dict[str, Any]:
    """在线热更新 yt-dlp 纯 Python 内核（带域名白名单 + SHA256 校验 + 原子替换）。"""
    info = check_ytdlp_latest(proxy_url=proxy_url, timeout=min(timeout, 15))
    current = info["current_version"]
    latest = info["latest_version"]
    if not latest:
        raise RuntimeError("无法获取 PyPI 最新 yt-dlp 版本信息")
    if not force and current == latest:
        return {
            "current_version": current,
            "latest_version": latest,
            "updated": False,
            "restart_required": False,
            "message": f"当前已是最新版本 ({current})",
        }

    wheel_url = info["wheel_url"]
    expected_sha256 = info["wheel_sha256"]
    parsed = urllib.parse.urlparse(wheel_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_WHEEL_HOSTS
    ):
        raise RuntimeError("yt-dlp 下载地址不在安全白名单内")

    dest_dir = Path(override_dir) if override_dir is not None else YTDLP_OVERRIDE_DIR
    dest_dir.parent.mkdir(parents=True, exist_ok=True)

    req = urllib.request.Request(wheel_url, headers={"User-Agent": "video-downloader/2.0"})
    opener = _build_urllib_opener(proxy_url)
    with tempfile.TemporaryDirectory(dir=str(dest_dir.parent), prefix="ytdlp_upd_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        whl_file = tmp_dir / "yt_dlp.whl"
        hasher = hashlib.sha256()
        total = 0
        with opener.open(req, timeout=timeout) as resp, whl_file.open("wb") as fh:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_WHEEL_BYTES:
                    raise RuntimeError("yt-dlp 更新包体积异常超限")
                hasher.update(chunk)
                fh.write(chunk)

        if expected_sha256 and hasher.hexdigest().lower() != expected_sha256.lower():
            raise RuntimeError("yt-dlp 更新包 SHA256 校验失败，已中止更新")

        staging = tmp_dir / "extracted"
        staging.mkdir(parents=True, exist_ok=True)
        _safe_extract_ytdlp_wheel(whl_file, staging)

        backup = dest_dir.with_name(dest_dir.name + ".old")
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if dest_dir.exists():
            dest_dir.rename(backup)
        try:
            staging.rename(dest_dir)
        except Exception:
            if backup.exists() and not dest_dir.exists():
                backup.rename(dest_dir)
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

    return {
        "current_version": current,
        "latest_version": latest,
        "updated": True,
        "restart_required": True,
        "message": f"已下载 yt-dlp {latest}，重启应用后生效",
    }


def find_ffmpeg_location() -> Optional[str]:
    """定位本机 ffmpeg 可执行文件路径（支持通过 VD_FFMPEG_PATH 显式指定）。"""
    env_ff = os.environ.get("VD_FFMPEG_PATH", "").strip()
    if env_ff and os.path.isfile(env_ff):
        return env_ff
    found = shutil.which("ffmpeg")
    if found:
        return found
    common_paths = [
        r"C:\Program Files\ffmpeg\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    for path in common_paths:
        if os.path.isfile(path):
            return path
    return None


def is_android_app() -> bool:
    """判断当前是否运行在独立打包的 Android APK（Chaquopy）环境中。"""
    return os.environ.get("VD_ANDROID_APP") == "1"


def is_termux() -> bool:
    """判断当前是否运行在安卓 Termux 环境中。"""
    if os.environ.get("TERMUX_VERSION"):
        return True
    if "com.termux" in os.environ.get("PREFIX", ""):
        return True
    return os.path.isdir("/data/data/com.termux/files/usr")


def detect_default_download_dir() -> Path:
    """返回默认下载目录：Termux 已授权共享存储时优先使用系统相册/下载目录。"""
    if is_termux():
        storage_root = Path.home() / "storage"
        for sub in ("movies", "downloads"):
            candidate = storage_root / sub
            if candidate.is_dir():
                return candidate / "VideoDownloader"
    return DEFAULT_DOWNLOAD_DIR


def scan_media_file_if_termux(path_str: str) -> bool:
    """在 Termux 环境下调用 termux-media-scan 通知安卓系统相册索引新文件（静默可选）。"""
    if not is_termux() or not path_str or not os.path.isfile(path_str):
        return False
    scanner = shutil.which("termux-media-scan")
    if not scanner:
        return False
    try:
        subprocess.Popen(
            [scanner, path_str],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def detect_platform(url: str) -> str:
    """根据 URL 判断所属平台：bilibili / douyin / other。"""
    lower = url.lower()
    if any(
        host in lower
        for host in ("bilibili.com", "b23.tv", "b22.top", "bili2233.cn")
    ):
        return "bilibili"
    if any(
        host in lower
        for host in ("douyin.com", "iesdouyin.com", "v.douyin.com")
    ):
        return "douyin"
    return "other"


def normalize_url(url: str) -> str:
    """对常见 B站 / 抖音链接进行规范化清洗。"""
    cleaned = url.strip().rstrip(TRAILING_PUNCT)
    parsed = urllib.parse.urlparse(cleaned)
    host = parsed.netloc.lower()

    # 抖音移动端分享页 iesdouyin.com/share/video/<id>/ 转为标准视频页
    if "iesdouyin.com" in host:
        m = re.search(r"/share/video/(\d+)", parsed.path)
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"

    # 抖音网页端经常出现 /discover?modal_id=xxxx 或 /user/xxx?modal_id=xxxx
    if "douyin.com" in host and "v.douyin.com" not in host:
        qs = urllib.parse.parse_qs(parsed.query)
        modal_ids = qs.get("modal_id")
        if modal_ids and modal_ids[0].isdigit():
            return f"https://www.douyin.com/video/{modal_ids[0]}"

    # B站移动短链或带大量追踪参数时保留核心路径及分P参数 p
    if "bilibili.com" in host and "/video/" in parsed.path:
        qs = urllib.parse.parse_qs(parsed.query)
        keep_query = {}
        if "p" in qs and qs["p"]:
            keep_query["p"] = qs["p"][0]
        new_query = urllib.parse.urlencode(keep_query)
        return urllib.parse.urlunparse(
            (parsed.scheme or "https", parsed.netloc, parsed.path.rstrip("/"), "", new_query, "")
        )

    return cleaned


def extract_url_from_text(raw_text: str) -> dict[str, Any]:
    """
    从用户粘贴的任意文本（如抖音分享口令、B站分享文案、纯链接、BV号）中提取视频链接。
    返回: {"url": str, "platform": str, "raw_matched": str}
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请输入或粘贴视频链接 / 分享文案")

    # 1. 优先匹配 http/https URL
    matches = URL_REGEX.findall(text)
    if matches:
        # 如果包含多个链接，优先选择 B站 或 抖音 链接
        cleaned_candidates = [m.rstrip(TRAILING_PUNCT) for m in matches]
        chosen = cleaned_candidates[0]
        for cand in cleaned_candidates:
            if detect_platform(cand) in ("bilibili", "douyin"):
                chosen = cand
                break
        normalized = normalize_url(chosen)
        return {
            "url": normalized,
            "platform": detect_platform(normalized),
            "raw_matched": chosen,
        }

    # 2. 尝试识别单独粘贴的 B站 BV 号
    bv_match = BV_REGEX.search(text)
    if bv_match:
        bvid = bv_match.group(1)
        url = f"https://www.bilibili.com/video/{bvid}"
        return {"url": url, "platform": "bilibili", "raw_matched": bvid}

    # 3. 尝试识别单独粘贴的 B站 av 号
    av_match = AV_REGEX.search(text)
    if av_match:
        avid = av_match.group(1).lower()
        url = f"https://www.bilibili.com/video/{avid}"
        return {"url": url, "platform": "bilibili", "raw_matched": avid}

    raise ValueError("未在输入文本中识别到有效链接（支持 B站/抖音链接、分享口令或 BV 号）")


def extract_all_urls(raw_text: str) -> list[dict[str, Any]]:
    """
    从用户粘贴的文本中提取全部视频链接（用于批量粘贴场景）。
    去重并保持出现顺序；纯文本无链接时尝试 BV / av 号兜底。
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("请输入或粘贴视频链接 / 分享文案")

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    for match in URL_REGEX.findall(text):
        cleaned = match.rstrip(TRAILING_PUNCT)
        if not cleaned:
            continue
        normalized = normalize_url(cleaned)
        if normalized in seen:
            continue
        seen.add(normalized)
        items.append(
            {"url": normalized, "platform": detect_platform(normalized), "raw_matched": cleaned}
        )

    if not items:
        for bv in BV_REGEX.findall(text):
            url = f"https://www.bilibili.com/video/{bv}"
            if url not in seen:
                seen.add(url)
                items.append({"url": url, "platform": "bilibili", "raw_matched": bv})

    if not items:
        for av in AV_REGEX.findall(text):
            avid = av.lower()
            url = f"https://www.bilibili.com/video/{avid}"
            if url not in seen:
                seen.add(url)
                items.append({"url": url, "platform": "bilibili", "raw_matched": avid})

    if not items:
        raise ValueError("未在输入文本中识别到有效链接（支持 B站/抖音链接、分享口令或 BV 号）")
    return items


def resolve_short_url_if_needed(url: str, timeout: int = 8) -> str:
    """
    尝试对短链（如 v.douyin.com / b23.tv）做一次轻量的重定向解析，
    将最终目标规范化（比如抖音短链跳转到带 modal_id 或 /video/ 的地址）。
    如果解析失败则回退使用原链接交给 yt-dlp 处理。
    """
    lower = url.lower()
    if not any(h in lower for h in ("v.douyin.com", "b23.tv", "b22.top")):
        return url

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url:
                return normalize_url(final_url)
    except Exception:
        return url
    return url


def translate_error(error_text: str, platform: str) -> tuple[str, str]:
    """将 yt-dlp 常见英文错误转为 (通俗可操作的中文提示, 结构化错误码)。"""
    low = (error_text or "").lower()
    if "could not copy" in low and "cookie" in low:
        return (
            "读取浏览器 Cookie 失败：当前浏览器正运行并锁定了 Cookie 数据库。"
            "建议先完全关闭浏览器重试，或改用设置里的「粘贴 Cookie 文本」模式。",
            ERR_COOKIES_LOCKED,
        )
    if "http error 412" in low:
        if is_android_app():
            return (
                "B站触发 412 风控拦截，请点击「一键登录 B站」自动获取 Cookie 后重试。",
                ERR_COOKIE_REQUIRED,
            )
        return (
            "B站返回 412 风控拦截，建议在「Cookie 设置」中配置浏览器 Cookie 后再试。",
            ERR_COOKIE_REQUIRED,
        )
    if "http error 403" in low or "403 forbidden" in low:
        return "目标站点拒绝访问（403），请尝试刷新链接或配置对应平台的 Cookie。", ERR_FORBIDDEN
    if "unsupported url" in low:
        return "暂不支持该链接格式，请确认粘贴的是具体的视频页面或分享口令。", ERR_UNSUPPORTED_URL
    if "is not a valid url" in low:
        return "链接格式无效，请检查粘贴的内容是否完整。", ERR_INVALID_INPUT
    if "video unavailable" in low or "private" in low:
        return "该视频不可访问（可能已被删除、设为私密或需要登录权限）。", ERR_VIDEO_UNAVAILABLE
    if (
        "fresh cookies" in low
        or ("cookie" in low and "douyin" in low)
        or ("login" in low and platform == "douyin")
    ):
        if is_android_app():
            return (
                "抖音触发了风控验证，请点击下方「一键验证抖音」，在内置页面通过验证后点「完成导入」即可（无需登录账号）。",
                ERR_COOKIE_REQUIRED,
            )
        return (
            "抖音触发了网页端风控验证，需要有效的浏览器 Cookie。"
            "请在上方「Cookie 设置」中选择浏览器读取，或在浏览器打开抖音后复制 Cookie 粘贴进来。",
            ERR_COOKIE_REQUIRED,
        )
    if "login" in low or "sign in" in low:
        if is_android_app():
            return (
                "该内容需要登录后访问，请点击下方「一键登录 / 获取 Cookie」完成后重试。",
                ERR_COOKIE_REQUIRED,
            )
        return (
            "该内容需要登录后才能访问，请在「Cookie 设置」中配置对应平台的 Cookie。",
            ERR_COOKIE_REQUIRED,
        )
    if platform == "douyin" and ("unable to extract" in low or "failed" in low):
        if is_android_app():
            return (
                "抖音解析失败（通常是风控 Cookie 过期、图文笔记非视频或触发验证码）。请先点「一键验证抖音」刷新 Cookie 后重试。",
                ERR_COOKIE_REQUIRED,
            )
        return (
            "抖音解析失败（常见原因：缺少 Cookie、图文笔记非视频或触发验证码）。"
            f"原始信息：{error_text}",
            ERR_PARSE_FAILED,
        )
    if any(
        marker in low
        for marker in (
            "timed out",
            "timeout",
            "connection reset",
            "connection aborted",
            "connection refused",
            "unreachable",
            "getaddrinfo failed",
            "temporary failure",
            "unable to download",
            "network",
        )
    ):
        return f"网络连接失败或超时，请检查网络后重试。原始信息：{error_text}", ERR_NETWORK
    return error_text, ERR_UNKNOWN


def translate_error_message(error_text: str, platform: str) -> str:
    """兼容入口：仅返回可读文案（不含错误码）。"""
    return translate_error(error_text, platform)[0]


def format_duration(seconds: Optional[float]) -> str:
    """将秒数格式化为 mm:ss 或 hh:mm:ss。"""
    if seconds is None:
        return "--:--"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def raw_cookie_to_netscape(raw_cookie: str, domain: str) -> str:
    """将浏览器 F12 复制的原始 Cookie 字符串转换为 Netscape cookies.txt 格式，确保 yt-dlp CookieJar 完整识别。"""
    cleaned = re.sub(r"^cookie\s*:\s*", "", (raw_cookie or "").strip(), flags=re.IGNORECASE)
    cleaned = cleaned.replace("\r", "").replace("\n", "; ")
    lines = ["# Netscape HTTP Cookie File"]
    expiry = str(int(time.time()) + 86400 * 365)
    for part in cleaned.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        lines.append(f"{domain}\tTRUE\t/\tFALSE\t{expiry}\t{name}\t{value}")
    return "\n".join(lines) + "\n"


def build_format_selector(quality: str) -> tuple[str, list[dict[str, Any]], Optional[str]]:
    """
    根据用户选择的画质档位返回 (yt-dlp format 表达式, postprocessors, merge_output_format)。
    """
    q = (quality or "best").strip().lower()

    if q == "audio_mp3":
        return (
            "ba/b",
            [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
            None,
        )

    if q == "audio_m4a":
        return (
            "ba[ext=m4a]/ba/b",
            [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "m4a",
                    "preferredquality": "192",
                }
            ],
            None,
        )

    height_map = {
        "2160": 2160,
        "1080": 1080,
        "720": 720,
        "480": 480,
        "360": 360,
    }
    if q in height_map:
        h = height_map[q]
        # 优先同档位 mp4/h264 兼容性更好，若无则回退任意编码再封装为 mp4
        fmt = f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
        return fmt, [], "mp4"

    if q.startswith("id:"):
        fmt_id = q[3:].strip()
        return f"{fmt_id}+ba/{fmt_id}/bv*+ba/b", [], "mp4"

    # 默认最高画质
    return "bv*+ba/b", [], "mp4"


def summarize_available_qualities(info: dict[str, Any]) -> list[dict[str, Any]]:
    """从 yt-dlp 解析的 formats 中提炼清晰易懂的画质选项列表。"""
    formats = info.get("formats") or []
    heights_info: dict[int, dict[str, Any]] = {}

    for f in formats:
        vcodec = f.get("vcodec")
        if not vcodec or vcodec == "none":
            continue
        height = f.get("height")
        if not height or not isinstance(height, int):
            continue
        # 归一化常见分辨率档位
        if height >= 2000:
            bucket = 2160
            label = "4K 超清 (2160P)"
        elif height >= 1000:
            bucket = 1080
            label = "1080P 全高清"
        elif height >= 700:
            bucket = 720
            label = "720P 高清"
        elif height >= 450:
            bucket = 480
            label = "480P 清晰"
        else:
            bucket = 360
            label = "360P 流畅"

        fps = f.get("fps") or 0
        tbr = f.get("tbr") or 0
        size = f.get("filesize") or f.get("filesize_approx") or 0
        prev = heights_info.get(bucket)
        if not prev or tbr > prev.get("tbr", 0):
            heights_info[bucket] = {
                "value": str(bucket),
                "label": label,
                "height": height,
                "fps": int(round(fps)) if fps else None,
                "tbr": tbr,
                "filesize": size,
            }

    options: list[dict[str, Any]] = [
        {"value": "best", "label": "最高画质（自动优选）", "recommended": True}
    ]
    for bucket in sorted(heights_info.keys(), reverse=True):
        item = heights_info[bucket]
        desc_parts = []
        if item.get("fps") and item["fps"] >= 50:
            desc_parts.append(f"{item['fps']}fps")
        if item.get("filesize"):
            mb = item["filesize"] / (1024 * 1024)
            desc_parts.append(f"约 {mb:.1f} MB")
        options.append(
            {
                "value": item["value"],
                "label": item["label"],
                "meta": " · ".join(desc_parts),
            }
        )

    options.append({"value": "audio_mp3", "label": "仅下载音频 (MP3)", "is_audio": True})
    options.append({"value": "audio_m4a", "label": "仅下载音频 (M4A)", "is_audio": True})
    return options


@dataclass
class AppSettings:
    download_dir: str = str(DEFAULT_DOWNLOAD_DIR)
    cookie_mode: str = "none"  # none | browser | raw | file
    cookie_browser: str = "edge"  # edge | chrome | firefox | brave
    raw_cookie_bilibili: str = ""
    raw_cookie_douyin: str = ""
    raw_cookie_general: str = ""
    default_quality: str = "best"
    proxy_url: str = ""
    max_concurrent: int = MAX_CONCURRENT_DOWNLOADS
    auto_cleanup_private_copy: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self, cookies_file: Optional[Path] = None) -> dict[str, Any]:
        """返回给前端的设置信息，敏感 Cookie 仍可编辑，同时附带环境与内核状态。"""
        data = self.to_dict()
        cf = cookies_file if cookies_file is not None else COOKIES_TXT_FILE
        try:
            data["has_cookies_file"] = bool(cf.is_file() and cf.stat().st_size > 0)
        except OSError:
            data["has_cookies_file"] = False
        data["ffmpeg_found"] = bool(find_ffmpeg_location())
        termux = is_termux()
        data["is_termux"] = termux
        data["is_android_app"] = is_android_app()
        data["termux_storage_ready"] = bool(
            termux and (Path.home() / "storage" / "shared").is_dir()
        )
        data["ytdlp_version"] = get_ytdlp_version()
        try:
            data["ytdlp_override_active"] = (YTDLP_OVERRIDE_DIR / "yt_dlp" / "__init__.py").is_file()
        except OSError:
            data["ytdlp_override_active"] = False
        return data


@dataclass
class DownloadTask:
    id: str
    url: str
    raw_input: str
    platform: str
    quality: str
    quality_label: str = ""
    title: str = "正在解析标题..."
    uploader: str = ""
    thumbnail: str = ""
    duration_text: str = "--:--"
    # queued | downloading | merging | completed | failed | cancelled | paused
    status: str = "queued"
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed: float = 0.0
    eta: Optional[int] = None
    output_path: str = ""
    filename: str = ""
    error: str = ""
    error_code: str = ""
    download_subtitles: bool = False
    gallery_uri: str = ""
    gallery_label: str = ""
    private_cleaned: bool = False
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["file_exists"] = bool(self.output_path and os.path.isfile(self.output_path))
        return d


def sanitize_prefetched_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """净化预解析元数据：截断长度、校验 URL 协议，防止超长/任意内容进入任务与历史记录。"""
    cleaned: dict[str, Any] = {}
    title = str(meta.get("title") or "").strip()
    if title:
        cleaned["title"] = title[:MAX_META_TITLE_CHARS]
    uploader = str(meta.get("uploader") or "").strip()
    if uploader:
        cleaned["uploader"] = uploader[:MAX_META_UPLOADER_CHARS]
    thumbnail = str(meta.get("thumbnail") or "").strip()
    if thumbnail.startswith(("http://", "https://")) and len(thumbnail) <= MAX_META_URL_CHARS:
        cleaned["thumbnail"] = thumbnail
    duration_text = str(meta.get("duration_text") or "").strip()
    if duration_text:
        cleaned["duration_text"] = duration_text[:16]
    url = str(meta.get("url") or "").strip()
    if url.startswith(("http://", "https://")) and len(url) <= MAX_META_URL_CHARS:
        cleaned["url"] = url
    return cleaned


class DownloadManager:
    """线程安全的设置管理、视频解析与下载任务管理器。

    可选传入 ``data_dir`` 以隔离设置/历史/cookies 存储位置（主要用于测试），
    默认使用项目 ``data/`` 目录。
    """

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        if data_dir is not None:
            data_dir = Path(data_dir)
            data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir if data_dir is not None else DATA_DIR
        self.settings_file = data_dir / "settings.json" if data_dir else SETTINGS_FILE
        self.history_file = data_dir / "history.json" if data_dir else HISTORY_FILE
        self.cookies_txt_file = data_dir / "cookies.txt" if data_dir else COOKIES_TXT_FILE
        self.raw_cookies_cache_file = (
            data_dir / "raw_cookies_generated.txt" if data_dir else RAW_COOKIES_CACHE_FILE
        )
        self.ytdlp_override_dir = (
            data_dir / "yt_dlp_override" if data_dir else YTDLP_OVERRIDE_DIR
        )
        self.settings = self._load_settings()
        self.tasks: dict[str, DownloadTask] = {}
        self.task_order: list[str] = []
        self._cancel_flags: dict[str, threading.Event] = {}
        # 并发下载槽位：与 self._lock 共享同一把 RLock
        self._max_concurrent = max(
            MAX_CONCURRENT_MIN,
            min(MAX_CONCURRENT_MAX, int(self.settings.max_concurrent or MAX_CONCURRENT_DOWNLOADS)),
        )
        self._active_downloads = 0
        self._slot_cond = threading.Condition(self._lock)
        self._last_progress_emit = 0.0
        self._ffmpeg_path = find_ffmpeg_location()
        self._load_history()

    def public_settings(self) -> dict[str, Any]:
        """返回给前端的设置（自动带上当前实例的 cookies.txt 状态与内核状态）。"""
        data = self.settings.to_public_dict(self.cookies_txt_file)
        data["ytdlp_override_active"] = (
            self.ytdlp_override_dir / "yt_dlp" / "__init__.py"
        ).is_file()
        return data

    @staticmethod
    def _backup_corrupt_file(path: Path) -> None:
        """将损坏/无法解析的数据文件改名备份，避免每次启动重复解析失败。"""
        try:
            if path.is_file():
                path.rename(path.with_name(f"{path.name}.corrupt-{int(time.time())}.bak"))
        except OSError:
            pass

    # ---------- 设置持久化 ----------

    def _load_settings(self) -> AppSettings:
        if self.settings_file.is_file():
            try:
                raw = json.loads(self.settings_file.read_text(encoding="utf-8"))
                valid_fields = {f for f in AppSettings.__dataclass_fields__}
                filtered = {k: v for k, v in raw.items() if k in valid_fields}
                settings = AppSettings(**filtered)
                # 确保下载目录与并发数合法
                if not settings.download_dir:
                    settings.download_dir = str(detect_default_download_dir())
                try:
                    settings.max_concurrent = max(
                        MAX_CONCURRENT_MIN, min(MAX_CONCURRENT_MAX, int(settings.max_concurrent))
                    )
                except (TypeError, ValueError):
                    settings.max_concurrent = MAX_CONCURRENT_DOWNLOADS
                return settings
            except Exception:
                # 设置文件损坏：备份后使用默认设置，避免反复解析失败
                self._backup_corrupt_file(self.settings_file)
        return AppSettings(download_dir=str(detect_default_download_dir()))

    def save_settings(self, updates: dict[str, Any]) -> AppSettings:
        with self._lock:
            for key, value in updates.items():
                if not hasattr(self.settings, key) or value is None:
                    continue
                if key == "auto_cleanup_private_copy":
                    if isinstance(value, bool):
                        flag = value
                    else:
                        flag = str(value).strip().lower() in ("1", "true", "yes", "on")
                    setattr(self.settings, key, flag)
                    continue
                if key == "max_concurrent":
                    try:
                        n = int(value)
                    except (TypeError, ValueError):
                        raise InvalidInputError(
                            f"并发数必须为 {MAX_CONCURRENT_MIN}~{MAX_CONCURRENT_MAX} 之间的整数"
                        ) from None
                    if not (MAX_CONCURRENT_MIN <= n <= MAX_CONCURRENT_MAX):
                        raise InvalidInputError(
                            f"并发数必须在 {MAX_CONCURRENT_MIN}~{MAX_CONCURRENT_MAX} 之间"
                        )
                    setattr(self.settings, key, n)
                    self._max_concurrent = n
                    self._slot_cond.notify_all()
                    continue
                text = str(value).strip()
                if key == "download_dir":
                    if not text or len(text) > MAX_PATH_CHARS:
                        raise InvalidInputError("下载目录路径无效或超长")
                    p = Path(text).expanduser()
                    try:
                        p.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        raise DownloadDirError(f"无法创建下载目录「{p}」：{exc}") from exc
                    setattr(self.settings, key, str(p))
                elif key == "proxy_url":
                    setattr(self.settings, key, validate_proxy_url(text))
                elif key == "cookie_mode":
                    if text not in ALLOWED_COOKIE_MODES:
                        raise InvalidInputError(
                            f"不支持的 Cookie 模式：{text}（可选 {'/'.join(sorted(ALLOWED_COOKIE_MODES))}）"
                        )
                    setattr(self.settings, key, text)
                elif key == "cookie_browser":
                    if text not in ALLOWED_COOKIE_BROWSERS:
                        raise InvalidInputError(
                            f"不支持的浏览器：{text}（可选 {'/'.join(sorted(ALLOWED_COOKIE_BROWSERS))}）"
                        )
                    setattr(self.settings, key, text)
                elif key.startswith("raw_cookie"):
                    if len(text) > MAX_COOKIE_TEXT_CHARS:
                        raise InvalidInputError(
                            f"Cookie 内容过长（上限 {MAX_COOKIE_TEXT_CHARS} 字符）"
                        )
                    setattr(self.settings, key, text)
                elif key == "default_quality":
                    q = text.lower()
                    if q not in ALLOWED_QUALITIES and not q.startswith("id:"):
                        raise QualityNotSupportedError(f"不支持的默认画质档位：{text}")
                    setattr(self.settings, key, q)
                else:
                    setattr(self.settings, key, text[:MAX_TEXT_FIELD_CHARS])
            self.settings_file.write_text(
                json.dumps(self.settings.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return self.settings

    def save_cookies_txt(self, content: str) -> None:
        with self._lock:
            self.cookies_txt_file.write_text(content or "", encoding="utf-8")

    # ---------- 历史持久化 ----------

    def _load_history(self) -> None:
        if not self.history_file.is_file():
            return
        try:
            items = json.loads(self.history_file.read_text(encoding="utf-8"))
            valid_fields = {f for f in DownloadTask.__dataclass_fields__}
            for raw in items:
                filtered = {k: v for k, v in raw.items() if k in valid_fields}
                task = DownloadTask(**filtered)
                # 如果上次关闭前有未完成任务，标记为已中断（paused 为有意暂停，保留可续传状态）
                if task.status in ACTIVE_STATUSES:
                    task.status = "failed"
                    task.error = "程序上次关闭时任务未完成"
                    task.error_code = ERR_INTERRUPTED
                self.tasks[task.id] = task
                self.task_order.append(task.id)
        except Exception:
            # 历史文件损坏：备份后从空历史启动，避免反复解析失败
            self._backup_corrupt_file(self.history_file)

    def _persist_history(self) -> None:
        with self._lock:
            recent_ids = self.task_order[:HISTORY_KEEP_LIMIT]
            payload = [asdict(self.tasks[tid]) for tid in recent_ids if tid in self.tasks]
            try:
                self.history_file.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as exc:
                # 磁盘满 / 权限错误时不中断下载流程，但必须让用户在控制台看到告警
                print(f"[警告] 历史记录写入失败：{exc}", file=sys.stderr)

    # ---------- yt-dlp 配置构造 ----------

    def _build_ydl_base_opts(self, platform: str) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "nocheckcertificate": True,
            "socket_timeout": 20,
            "retries": 3,
            "fragment_retries": 5,
            # 显式开启 HTTP Range 断点续传：失败重试时从 .part 文件继续，而不是从头下载
            "continuedl": True,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                )
            },
        }
        if self._ffmpeg_path:
            opts["ffmpeg_location"] = self._ffmpeg_path
        if self.settings.proxy_url:
            opts["proxy"] = self.settings.proxy_url

        if platform == "bilibili":
            opts["http_headers"]["Referer"] = "https://www.bilibili.com/"
        elif platform == "douyin":
            opts["http_headers"]["Referer"] = "https://www.douyin.com/"

        mode = self.settings.cookie_mode
        if mode == "browser" and self.settings.cookie_browser:
            opts["cookiesfrombrowser"] = (self.settings.cookie_browser,)
        elif (
            mode == "file"
            and self.cookies_txt_file.is_file()
            and self.cookies_txt_file.stat().st_size > 0
        ):
            opts["cookiefile"] = str(self.cookies_txt_file)
        elif mode == "raw":
            raw_cookie = ""
            cookie_domain = ".douyin.com" if platform == "douyin" else ".bilibili.com"
            if platform == "bilibili" and self.settings.raw_cookie_bilibili:
                raw_cookie = self.settings.raw_cookie_bilibili
                cookie_domain = ".bilibili.com"
            elif platform == "douyin" and self.settings.raw_cookie_douyin:
                raw_cookie = self.settings.raw_cookie_douyin
                cookie_domain = ".douyin.com"
            elif self.settings.raw_cookie_general:
                raw_cookie = self.settings.raw_cookie_general
            if raw_cookie:
                # 清理用户可能连带复制的 "Cookie:" 前缀或换行符，并同时写入 Netscape cookiefile 供 yt-dlp CookieJar 使用
                cleaned_cookie = re.sub(r"^cookie\s*:\s*", "", raw_cookie.strip(), flags=re.IGNORECASE)
                cleaned_cookie = cleaned_cookie.replace("\r", "").replace("\n", "; ")
                opts["http_headers"]["Cookie"] = cleaned_cookie
                netscape_txt = raw_cookie_to_netscape(cleaned_cookie, cookie_domain)
                self.raw_cookies_cache_file.write_text(netscape_txt, encoding="utf-8")
                opts["cookiefile"] = str(self.raw_cookies_cache_file)

        return opts

    # ---------- 视频解析 ----------

    def parse_video(self, raw_text: str, include_playlist: bool = False) -> dict[str, Any]:
        extracted = extract_url_from_text(raw_text)
        url = resolve_short_url_if_needed(extracted["url"])
        platform = detect_platform(url)

        opts = self._build_ydl_base_opts(platform)
        opts["skip_download"] = True
        opts["noplaylist"] = not bool(include_playlist)
        if include_playlist:
            opts["extract_flat"] = "in_playlist"

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            friendly, code = translate_error(str(exc), platform)
            err = RuntimeError(friendly)
            err.code = code  # 供 API 层透传结构化错误码
            raise err from exc

        if not info:
            err = RuntimeError("未能解析到视频信息")
            err.code = ERR_PARSE_FAILED
            raise err

        # 如果解析结果是合集/多P，保留完整分集清单供前端勾选，同时以首条目展示主元信息
        playlist_title = ""
        playlist_entries: list[dict[str, Any]] = []
        if info.get("_type") == "playlist" and info.get("entries"):
            entries = [e for e in info["entries"] if e]
            if entries:
                playlist_title = str(info.get("title") or "")
                base_url = str(info.get("webpage_url") or url).split("?", 1)[0]
                for idx, entry in enumerate(entries[:MAX_PLAYLIST_ENTRIES], start=1):
                    entry_url = str(entry.get("webpage_url") or entry.get("url") or "").strip()
                    if not entry_url.startswith(("http://", "https://")):
                        if platform == "bilibili":
                            entry_url = f"{base_url}?p={idx}"
                        else:
                            entry_url = url
                    playlist_entries.append(
                        {
                            "index": idx,
                            "id": str(entry.get("id") or f"p{idx}"),
                            "title": str(entry.get("title") or f"第 {idx} 集"),
                            "url": entry_url,
                            "duration_text": format_duration(entry.get("duration")),
                        }
                    )
                primary = dict(entries[0])
                # extract_flat 模式下首条目可能缺少封面或作者，回退到合集级字段
                if not primary.get("thumbnail") and info.get("thumbnail"):
                    primary["thumbnail"] = info["thumbnail"]
                if not primary.get("uploader") and (info.get("uploader") or info.get("channel")):
                    primary["uploader"] = info.get("uploader") or info.get("channel")
                info = primary

        qualities = summarize_available_qualities(info)
        return {
            "url": info.get("webpage_url") or url,
            "platform": platform,
            "id": info.get("id") or "",
            "title": info.get("title") or playlist_title or "未命名视频",
            "uploader": info.get("uploader") or info.get("channel") or "未知作者",
            "duration": info.get("duration"),
            "duration_text": format_duration(info.get("duration")),
            "thumbnail": info.get("thumbnail") or "",
            "view_count": info.get("view_count"),
            "qualities": qualities,
            "playlist_title": playlist_title if len(playlist_entries) > 1 else "",
            "playlist_entries": playlist_entries if len(playlist_entries) > 1 else [],
        }

    # ---------- 创建与执行下载任务 ----------

    def create_download_task(
        self,
        raw_text: str,
        quality: str = "best",
        quality_label: str = "",
        prefetched_meta: Optional[dict[str, Any]] = None,
        download_subtitles: bool = False,
    ) -> DownloadTask:
        extracted = extract_url_from_text(raw_text)
        url = extracted["url"]
        platform = extracted["platform"]

        # 画质档位白名单校验，防止任意字符串直达 yt-dlp format 表达式
        q = (quality or "best").strip().lower()
        if q.startswith("id:"):
            if not FORMAT_ID_REGEX.fullmatch(q[3:].strip()):
                raise QualityNotSupportedError(f"不支持的画质格式 id：{quality}")
        elif q not in ALLOWED_QUALITIES:
            raise QualityNotSupportedError(f"不支持的画质档位：{quality}")
        quality = q

        task_id = uuid.uuid4().hex[:10]
        label_map = {
            "best": "最高画质",
            "2160": "4K (2160P)",
            "1080": "1080P",
            "720": "720P",
            "480": "480P",
            "360": "360P",
            "audio_mp3": "仅音频 MP3",
            "audio_m4a": "仅音频 M4A",
        }
        q_label = quality_label or label_map.get(quality, quality)

        task = DownloadTask(
            id=task_id,
            url=url,
            raw_input=raw_text.strip(),
            platform=platform,
            quality=quality or "best",
            quality_label=q_label,
            status="queued",
            download_subtitles=bool(download_subtitles),
        )
        if prefetched_meta:
            # 净化前端传入的预解析元数据：截断长度、校验 URL 协议
            prefetched_meta = sanitize_prefetched_meta(prefetched_meta)
            task.title = prefetched_meta.get("title") or task.title
            task.uploader = prefetched_meta.get("uploader") or ""
            task.thumbnail = prefetched_meta.get("thumbnail") or ""
            task.duration_text = prefetched_meta.get("duration_text") or "--:--"
            if prefetched_meta.get("url"):
                task.url = prefetched_meta["url"]
                task.platform = detect_platform(task.url)

        cancel_event = threading.Event()
        with self._lock:
            self.tasks[task_id] = task
            self.task_order.insert(0, task_id)
            self._cancel_flags[task_id] = cancel_event
            # 内存任务超限时，从最旧开始清理已结束（非活动）的任务
            if len(self.task_order) > MAX_TASKS_IN_MEMORY:
                for old_id in list(reversed(self.task_order)):
                    if len(self.task_order) <= MAX_TASKS_IN_MEMORY:
                        break
                    old = self.tasks.get(old_id)
                    if old and old.status in FINISHED_STATUSES:
                        self.tasks.pop(old_id, None)
                        self.task_order.remove(old_id)
                        self._cancel_flags.pop(old_id, None)
        self._persist_history()

        worker = threading.Thread(
            target=self._run_download_worker,
            args=(task_id, cancel_event),
            daemon=True,
        )
        worker.start()
        return task

    def _acquire_slot(self, cancel_event: threading.Event) -> bool:
        """等待一个并发下载槽位；等待期间若任务被取消则返回 False。"""
        with self._slot_cond:
            while not cancel_event.is_set():
                if self._active_downloads < self._max_concurrent:
                    self._active_downloads += 1
                    return True
                self._slot_cond.wait(timeout=0.5)
        return False

    def _release_slot(self) -> None:
        with self._slot_cond:
            self._active_downloads = max(0, self._active_downloads - 1)
            self._slot_cond.notify_all()

    @staticmethod
    def _cleanup_part_files(final_holder: dict[str, str]) -> None:
        """清理取消任务遗留的 .part / .ytdl 断点续传临时文件。"""
        last = final_holder.get("final") or final_holder.get("last")
        if not last:
            return
        base = Path(last)
        try:
            # glob.escape：文件名中的 [BV号] 方括号不能被当作 glob 字符类
            for p in base.parent.glob(glob_module.escape(base.name) + ".part*"):
                p.unlink()
            ytdl = base.with_name(base.name + ".ytdl")
            if ytdl.is_file():
                ytdl.unlink()
        except OSError:
            pass

    def _run_download_worker(self, task_id: str, cancel_event: threading.Event) -> None:
        # 等待并发槽位；等待期间被取消/暂停则不启动下载，由收尾函数按当前状态处理
        if not self._acquire_slot(cancel_event):
            self._mark_task_finished_checked(task_id, "cancelled", "已取消下载", ERR_CANCELLED)
            return
        try:
            self._execute_download(task_id, cancel_event)
        finally:
            self._release_slot()

    def _mark_task_finished_checked(
        self, task_id: str, status: str, error: str, error_code: str = ""
    ) -> None:
        with self._lock:
            task = self.tasks.get(task_id)
            # 仅收尾仍在进行中的任务；已被暂停/取消/删除的任务状态不被覆盖
            if task and task.status in ACTIVE_STATUSES:
                task.status = status
                task.error = error
                task.error_code = error_code
                task.speed = 0.0
                task.eta = None
                task.finished_at = time.time()
        self._persist_history()

    def _execute_download(self, task_id: str, cancel_event: threading.Event) -> None:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task:
                return
            # 任务在排队期间已被取消/暂停：不启动下载，也不覆盖用户设置的状态
            if cancel_event.is_set() or task.status in ("cancelled", "paused"):
                return
            download_dir = Path(self.settings.download_dir)
            try:
                download_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                task.status = "failed"
                task.error = f"下载目录不可用：{download_dir}"
                task.error_code = ERR_DOWNLOAD_DIR
                task.finished_at = time.time()
                self._persist_history()
                return
            task.status = "downloading"

        resolved_url = resolve_short_url_if_needed(task.url)
        platform = detect_platform(resolved_url)
        with self._lock:
            task.url = resolved_url
            task.platform = platform

        fmt_selector, postprocessors, merge_fmt = build_format_selector(task.quality)
        final_filepath_holder: dict[str, str] = {}

        def progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("任务已取消")

            status = d.get("status")
            with self._lock:
                # 用户已在锁内标记取消/暂停时，滞后的进度回调不得覆盖用户设置的状态
                # （取消检查在锁外，存在 check 与加锁之间的窗口；下一轮回调会因 flag 置位而中断）
                if task.status not in ACTIVE_STATUSES:
                    return
                if status == "downloading":
                    task.status = "downloading"
                    downloaded = d.get("downloaded_bytes") or 0
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    task.downloaded_bytes = int(downloaded)
                    task.total_bytes = int(total)
                    if total > 0:
                        task.progress = round(min(99.5, (downloaded / total) * 100.0), 1)
                    task.speed = float(d.get("speed") or 0.0)
                    eta = d.get("eta")
                    task.eta = int(eta) if eta is not None else None
                    if d.get("filename"):
                        final_filepath_holder["last"] = d["filename"]
                        # 记录目标文件名：未完成任务删除时据此清理 .part 残留
                        task.filename = os.path.basename(d["filename"])
                elif status == "finished":
                    task.status = "merging"
                    task.progress = 99.5
                    task.speed = 0.0
                    task.eta = 0
                    if d.get("filename"):
                        final_filepath_holder["last"] = d["filename"]
            self._emit_progress_summary(force=(status == "finished"))

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled("任务已取消")
            info_dict = d.get("info_dict") or {}
            fp = info_dict.get("filepath") or d.get("filepath")
            if fp:
                final_filepath_holder["final"] = fp

        opts = self._build_ydl_base_opts(platform)
        opts.update(
            {
                "format": fmt_selector,
                "outtmpl": str(download_dir / "%(title).80B [%(id)s].%(ext)s"),
                "windowsfilenames": True,
                "noplaylist": True,
                "overwrites": True,
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }
        )
        if task.download_subtitles:
            opts["writesubtitles"] = True
            opts["writeautomaticsub"] = True
            opts["subtitleslangs"] = ["zh-Hans", "zh-CN", "zh", "zh-Hant", "en"]
            opts["subtitlesformat"] = "srt/best"
        if postprocessors:
            opts["postprocessors"] = postprocessors
        if merge_fmt:
            opts["merge_output_format"] = merge_fmt

        try:
            self._emit_progress_summary(force=True)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(resolved_url, download=True)
                if info:
                    if info.get("_type") == "playlist" and info.get("entries"):
                        entries = [e for e in info["entries"] if e]
                        if entries:
                            info = entries[0]
                    with self._lock:
                        task.title = info.get("title") or task.title
                        task.uploader = info.get("uploader") or info.get("channel") or task.uploader
                        task.thumbnail = info.get("thumbnail") or task.thumbnail
                        if info.get("duration"):
                            task.duration_text = format_duration(info.get("duration"))

                    # 精确定位最终落盘文件
                    resolved_file = final_filepath_holder.get("final")
                    if not resolved_file:
                        requested = info.get("requested_downloads") or []
                        if requested and requested[0].get("filepath"):
                            resolved_file = requested[0]["filepath"]
                    if not resolved_file:
                        resolved_file = final_filepath_holder.get("last")
                    if not resolved_file:
                        resolved_file = ydl.prepare_filename(info)

                    # 处理音频转换后扩展名变化
                    if resolved_file and not os.path.isfile(resolved_file):
                        base_no_ext = os.path.splitext(resolved_file)[0]
                        for ext in (".mp4", ".mp3", ".m4a", ".mkv", ".webm"):
                            cand = base_no_ext + ext
                            if os.path.isfile(cand):
                                resolved_file = cand
                                break

                    with self._lock:
                        if resolved_file:
                            task.output_path = resolved_file
                            task.filename = os.path.basename(resolved_file)
                            if os.path.isfile(resolved_file):
                                size = os.path.getsize(resolved_file)
                                task.total_bytes = size
                                task.downloaded_bytes = size

            completed_output = ""
            completed_meta: Optional[dict[str, Any]] = None
            with self._lock:
                # 极端竞态：下载刚完成时用户点了取消/暂停。
                # 暂停且文件已完整落盘 → 直接标记完成，避免重下浪费；其余以用户操作为准
                if cancel_event.is_set() and task.status != "paused":
                    task.status = "cancelled"
                    task.error = "已取消下载"
                    task.error_code = ERR_CANCELLED
                    task.speed = 0.0
                    task.eta = None
                    task.finished_at = time.time()
                else:
                    task.status = "completed"
                    task.progress = 100.0
                    task.speed = 0.0
                    task.eta = 0
                    task.finished_at = time.time()
                    completed_output = task.output_path
                    if completed_output:
                        completed_meta = {
                            "task_id": task.id,
                            "title": task.title,
                            "output_path": completed_output,
                            "auto_cleanup_private_copy": bool(
                                self.settings.auto_cleanup_private_copy
                            ),
                        }
            if completed_output:
                scan_media_file_if_termux(completed_output)
                if _on_download_complete_hook is not None:
                    try:
                        _on_download_complete_hook(completed_output)
                    except Exception as exc:
                        print(f"[警告] 下载完成回调执行失败：{exc}", file=sys.stderr)
                if _on_task_complete_hook is not None and completed_meta is not None:
                    try:
                        _on_task_complete_hook(completed_meta)
                    except Exception as exc:
                        print(f"[警告] 任务完成详情回调执行失败：{exc}", file=sys.stderr)
        except DownloadCancelled:
            # 暂停请求：保留 .part 断点供继续下载；取消请求：清理临时文件
            with self._lock:
                paused = task.status == "paused"
            if not paused:
                self._cleanup_part_files(final_filepath_holder)
            self._mark_task_finished_checked(task_id, "cancelled", "已取消下载", ERR_CANCELLED)
        except Exception as exc:
            friendly, err_code = translate_error(str(exc), platform)
            with self._lock:
                if task.status == "paused":
                    # 暂停触发的 hook 中断不覆盖已设置的暂停状态
                    pass
                elif cancel_event.is_set():
                    # 取消操作触发的异常（如 hook 中断）不能把任务标成失败
                    task.status = "cancelled"
                    task.error = "已取消下载"
                    task.error_code = ERR_CANCELLED
                else:
                    task.status = "failed"
                    task.error = friendly
                    task.error_code = err_code
                task.speed = 0.0
                task.eta = None
                task.finished_at = time.time()
            if task.status == "cancelled":
                self._cleanup_part_files(final_filepath_holder)
        finally:
            self._persist_history()
            self._emit_progress_summary(force=True)

    # ---------- 查询与控制 ----------

    def list_tasks(self) -> list[dict[str, Any]]:
        # 锁内只做快照，file_exists 的磁盘 stat 放到锁外执行，
        # 避免任务多时轮询长时间持锁放大进度回调的锁争用
        with self._lock:
            snapshot = [self.tasks[tid] for tid in self.task_order if tid in self.tasks]
        return [t.to_dict() for t in snapshot]

    def get_task(self, task_id: str) -> Optional[DownloadTask]:
        with self._lock:
            return self.tasks.get(task_id)

    def cancel_task(self, task_id: str, keep_part: bool = False) -> bool:
        """取消任务；``keep_part=True`` 时转为暂停语义——保留 .part 断点供继续下载。"""
        with self._lock:
            flag = self._cancel_flags.get(task_id)
            task = self.tasks.get(task_id)
            if not task:
                return False
            if flag:
                flag.set()
            # 唤醒正在排队等待并发槽位的任务，让其尽快感知取消/暂停并退出
            self._slot_cond.notify_all()
            if task.status in ACTIVE_STATUSES:
                if keep_part:
                    task.status = "paused"
                    task.error = "已暂停，下载断点已保留"
                    task.error_code = ERR_PAUSED
                else:
                    task.status = "cancelled"
                    task.error = "已取消下载"
                    task.error_code = ERR_CANCELLED
                task.speed = 0.0
                task.eta = None
                task.finished_at = time.time()
                self._persist_history()
            return True

    def pause_task(self, task_id: str) -> bool:
        """暂停任务：中断下载但保留 .part 断点，重试/继续时从断点续传。"""
        return self.cancel_task(task_id, keep_part=True)

    def delete_task(self, task_id: str, delete_file: bool = False) -> bool:
        with self._lock:
            task = self.tasks.pop(task_id, None)
            if task_id in self.task_order:
                self.task_order.remove(task_id)
            flag = self._cancel_flags.pop(task_id, None)
            if flag:
                flag.set()
                # 唤醒可能仍在排队/下载中的 worker，让其感知任务已删除
                self._slot_cond.notify_all()
            if task and delete_file:
                # 成品文件缺失时（未完成任务）回退到下载目录 + 记录中的目标文件名，
                # 用于清理 .part / .part-FragN / .ytdl 等断点续传残留
                if task.output_path:
                    base = Path(task.output_path)
                elif task.filename:
                    base = Path(self.settings.download_dir) / task.filename
                else:
                    base = None
                candidates: list[Path] = [base] if base else []
                if base and base.parent.is_dir():
                    try:
                        candidates.extend(
                            base.parent.glob(glob_module.escape(base.name) + ".part*")
                        )
                    except OSError:
                        pass
                    candidates.append(base.with_name(base.name + ".ytdl"))
                for cand in candidates:
                    try:
                        if cand.is_file():
                            cand.unlink()
                    except OSError:
                        pass
            self._persist_history()
            return task is not None

    def clear_finished_tasks(self) -> int:
        with self._lock:
            to_remove = [
                tid
                for tid in self.task_order
                if tid in self.tasks and self.tasks[tid].status in FINISHED_STATUSES
            ]
            for tid in to_remove:
                self.tasks.pop(tid, None)
                self.task_order.remove(tid)
                self._cancel_flags.pop(tid, None)
            self._persist_history()
            return len(to_remove)

    def _emit_progress_summary(self, force: bool = False) -> None:
        """节流推送当前活跃任务摘要给原生通知栏（Android APK 进度条）。"""
        hook = _on_progress_hook
        if hook is None:
            return
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_progress_emit) < 0.7:
                return
            self._last_progress_emit = now
            active = [
                self.tasks[tid]
                for tid in self.task_order
                if tid in self.tasks and self.tasks[tid].status in ACTIVE_STATUSES
            ]
            if not active:
                summary: dict[str, Any] = {
                    "active_count": 0,
                    "status": "idle",
                    "title": "",
                    "progress": 0,
                    "speed": 0.0,
                    "eta": -1,
                }
            else:
                primary = next((t for t in active if t.status in ("downloading", "merging")), active[0])
                summary = {
                    "active_count": len(active),
                    "status": primary.status,
                    "title": primary.title,
                    "progress": int(round(max(0.0, min(100.0, primary.progress)))),
                    "speed": float(primary.speed or 0.0),
                    "eta": int(primary.eta) if primary.eta is not None else -1,
                }
        try:
            hook(summary)
        except Exception as exc:
            print(f"[警告] 进度通知回调失败：{exc}", file=sys.stderr)

    def mark_task_exported_to_gallery(
        self,
        task_id: str,
        gallery_uri: str,
        gallery_label: str = "",
        cleaned_private: bool = False,
    ) -> bool:
        """记录任务已导出到手机公共相册（MediaStore URI）及私有副本是否已释放。"""
        with self._lock:
            task = self.tasks.get(task_id)
            if not task:
                return False
            task.gallery_uri = str(gallery_uri or "").strip()
            task.gallery_label = str(gallery_label or "").strip()
            if cleaned_private:
                task.private_cleaned = True
            self._persist_history()
            return True

    def get_storage_stats(self) -> dict[str, Any]:
        """统计下载目录磁盘占用与可清理缓存项。"""
        dl_dir = Path(self.settings.download_dir)
        total_bytes = 0
        file_count = 0
        temp_bytes = 0
        temp_count = 0
        exported_bytes = 0
        exported_count = 0

        with self._lock:
            exported_paths = {
                os.path.normpath(t.output_path)
                for t in self.tasks.values()
                if t.output_path and t.gallery_uri
            }

        if dl_dir.is_dir():
            for entry in dl_dir.iterdir():
                if not entry.is_file():
                    continue
                try:
                    sz = entry.stat().st_size
                except OSError:
                    continue
                total_bytes += sz
                file_count += 1
                name = entry.name
                if ".part" in name or name.endswith(".ytdl"):
                    temp_bytes += sz
                    temp_count += 1
                elif os.path.normpath(str(entry)) in exported_paths:
                    exported_bytes += sz
                    exported_count += 1

        return {
            "download_dir": str(dl_dir),
            "total_bytes": total_bytes,
            "file_count": file_count,
            "temp_bytes": temp_bytes,
            "temp_count": temp_count,
            "exported_private_bytes": exported_bytes,
            "exported_private_count": exported_count,
        }

    def cleanup_storage(self, mode: str = "temp") -> dict[str, Any]:
        """清理下载目录缓存：temp（残留分片）、exported（已存相册的私有副本）、all_finished（全部已结束任务文件）。"""
        if mode not in ("temp", "exported", "all_finished"):
            raise InvalidInputError(f"不支持的清理模式：{mode}")

        dl_dir = Path(self.settings.download_dir)
        removed_files = 0
        freed_bytes = 0
        if not dl_dir.is_dir():
            return {"removed_files": 0, "freed_bytes": 0}

        with self._lock:
            active_or_paused_names = {
                t.filename
                for t in self.tasks.values()
                if t.status in (*ACTIVE_STATUSES, "paused") and t.filename
            }
            exported_tasks = [
                t for t in self.tasks.values() if t.output_path and t.gallery_uri
            ]
            finished_tasks = [
                t for t in self.tasks.values() if t.status in FINISHED_STATUSES and t.output_path
            ]

        if mode == "temp":
            for entry in dl_dir.iterdir():
                if not entry.is_file():
                    continue
                name = entry.name
                if ".part" not in name and not name.endswith(".ytdl"):
                    continue
                # 不删除正在下载或已暂停（保留断点）任务的临时文件
                if any(base and name.startswith(base) for base in active_or_paused_names):
                    continue
                try:
                    sz = entry.stat().st_size
                    entry.unlink()
                    removed_files += 1
                    freed_bytes += sz
                except OSError:
                    pass
        elif mode == "exported":
            with self._lock:
                for t in exported_tasks:
                    p = Path(t.output_path)
                    if p.is_file():
                        try:
                            sz = p.stat().st_size
                            p.unlink()
                            t.private_cleaned = True
                            removed_files += 1
                            freed_bytes += sz
                        except OSError:
                            pass
                if removed_files:
                    self._persist_history()
        elif mode == "all_finished":
            with self._lock:
                for t in finished_tasks:
                    p = Path(t.output_path)
                    if p.is_file():
                        try:
                            sz = p.stat().st_size
                            p.unlink()
                            if t.gallery_uri:
                                t.private_cleaned = True
                            removed_files += 1
                            freed_bytes += sz
                        except OSError:
                            pass
                if removed_files:
                    self._persist_history()

        return {"removed_files": removed_files, "freed_bytes": freed_bytes}

    def check_ytdlp_update(self) -> dict[str, Any]:
        """检查 yt-dlp 是否有新版本。"""
        return check_ytdlp_latest(proxy_url=self.settings.proxy_url)

    def update_ytdlp(self, force: bool = False) -> dict[str, Any]:
        """执行 yt-dlp 纯 Python 内核热更新。"""
        return update_ytdlp_core(
            override_dir=self.ytdlp_override_dir,
            proxy_url=self.settings.proxy_url,
            force=force,
        )
