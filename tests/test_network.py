# -*- coding: utf-8 -*-
"""网络容错测试：短链解析超时回退、yt-dlp 解析失败、图片代理 SSRF 防护。

全部 Mock 网络调用，不访问真实外网。
"""

import sys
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

from fakes import FakeImageOpener, FakeImageResp  # noqa: E402


# ---------- 短链解析与超时回退 ----------

class TestShortUrlResolution:
    def test_non_short_url_returned_as_is(self, monkeypatch):
        called = []

        def fake_urlopen(*a, **kw):
            called.append(a)
            raise AssertionError("非短链不应发起网络请求")

        monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
        url = "https://www.bilibili.com/video/BV1GJ411x7h7"
        assert downloader.resolve_short_url_if_needed(url) == url
        assert called == []

    def test_short_url_timeout_falls_back(self, monkeypatch):
        def fake_urlopen(req, timeout=0):
            raise TimeoutError("timed out")

        monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
        url = "https://v.douyin.com/iRNB1234/"
        assert downloader.resolve_short_url_if_needed(url) == url

    def test_short_url_connection_error_falls_back(self, monkeypatch):
        def fake_urlopen(req, timeout=0):
            raise OSError("connection refused")

        monkeypatch.setattr(downloader.urllib.request, "urlopen", fake_urlopen)
        assert downloader.resolve_short_url_if_needed("https://b23.tv/abcDEF1") == "https://b23.tv/abcDEF1"

    def test_short_url_follows_redirect_and_normalizes(self, monkeypatch):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def geturl(self):
                return "https://www.iesdouyin.com/share/video/7710839093462125834/?region=CN"

        monkeypatch.setattr(downloader.urllib.request, "urlopen", lambda req, timeout=0: FakeResp())
        resolved = downloader.resolve_short_url_if_needed("https://v.douyin.com/iRNB1234/")
        assert resolved == "https://www.douyin.com/video/7710839093462125834"

    def test_parse_video_network_error_translated(self, isolated_manager, monkeypatch):
        mgr = isolated_manager

        class BrokenYoutubeDL:
            def __init__(self, opts=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                raise urllib.error.URLError("HTTP Error 412: Precondition Failed")

        monkeypatch.setattr(downloader, "yt_dlp", SimpleNamespace(YoutubeDL=BrokenYoutubeDL))
        with pytest.raises(RuntimeError, match="412"):
            mgr.parse_video("https://www.bilibili.com/video/BV1GJ411x7h7")

    def test_parse_video_no_info_raises(self, isolated_manager, monkeypatch):
        mgr = isolated_manager

        class NoneYoutubeDL:
            def __init__(self, opts=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return None

        monkeypatch.setattr(downloader, "yt_dlp", SimpleNamespace(YoutubeDL=NoneYoutubeDL))
        with pytest.raises(RuntimeError, match="未能解析到视频信息"):
            mgr.parse_video("https://www.bilibili.com/video/BV1GJ411x7h7")

    def test_parse_video_playlist_uses_first_entry(self, isolated_manager, monkeypatch):
        mgr = isolated_manager

        class PlaylistYoutubeDL:
            def __init__(self, opts=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {
                    "_type": "playlist",
                    "entries": [
                        {"id": "e1", "title": "合集P1", "formats": [], "duration": 120},
                        None,
                        {"id": "e2", "title": "合集P2"},
                    ],
                }

        monkeypatch.setattr(downloader, "yt_dlp", SimpleNamespace(YoutubeDL=PlaylistYoutubeDL))
        info = mgr.parse_video("https://www.bilibili.com/video/BV1GJ411x7h7")
        assert info["title"] == "合集P1"
        assert info["duration_text"] == "02:00"

    def test_parse_video_invalid_text_raises_value_error(self, isolated_manager):
        with pytest.raises(ValueError):
            isolated_manager.parse_video("没有任何链接")


# ---------- 图片代理安全防护（SSRF） ----------

def patch_image_opener(monkeypatch, behavior):
    opener = FakeImageOpener(behavior)
    monkeypatch.setattr(server_mod.urllib.request, "build_opener", lambda handler=None: opener)
    return opener


class TestFetchImageSafe:
    def test_rejects_non_http_scheme(self):
        with pytest.raises(ValueError, match="http"):
            server_mod.fetch_image_safe("ftp://i0.hdslb.com/a.jpg")
        with pytest.raises(ValueError):
            server_mod.fetch_image_safe("file:///etc/passwd")

    def test_rejects_ip_literal(self):
        with pytest.raises(ValueError, match="IP"):
            server_mod.fetch_image_safe("http://127.0.0.1/img.jpg")
        with pytest.raises(ValueError):
            server_mod.fetch_image_safe("http://192.168.1.10/img.jpg")

    def test_rejects_host_outside_whitelist(self):
        with pytest.raises(ValueError, match="允许列表"):
            server_mod.fetch_image_safe("http://evil.example.com/img.jpg")

    def test_rejects_internal_dns_resolution(self, monkeypatch):
        def fake_getaddrinfo(host, *a, **kw):
            return [(2, 1, 6, "", ("127.0.0.1", 0))]

        monkeypatch.setattr(server_mod.socket, "getaddrinfo", fake_getaddrinfo)
        with pytest.raises(ValueError, match="非公网"):
            server_mod.fetch_image_safe("http://i0.hdslb.com/img.jpg")

    def test_success_returns_bytes_and_ctype(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        opener = patch_image_opener(monkeypatch, [FakeImageResp(data=b"abc", ctype="image/png")])
        data, ctype = server_mod.fetch_image_safe("http://i0.hdslb.com/img.png")
        assert data == b"abc"
        assert ctype == "image/png"
        assert "i0.hdslb.com" in opener.last_url

    def test_non_image_content_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        patch_image_opener(monkeypatch, [FakeImageResp(ctype="text/html")])
        with pytest.raises(ValueError, match="不是图片"):
            server_mod.fetch_image_safe("http://i0.hdslb.com/img.png")

    def test_oversized_image_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        patch_image_opener(monkeypatch, [FakeImageResp(data=b"x" * (server_mod.MAX_IMAGE_BYTES + 1))])
        with pytest.raises(ValueError, match="大小"):
            server_mod.fetch_image_safe("http://i0.hdslb.com/big.jpg")

    def test_redirect_followed_within_whitelist(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        opener = patch_image_opener(
            monkeypatch,
            [("redirect", 302, "http://i1.hdslb.com/real.png"), FakeImageResp(data=b"real")],
        )
        data, _ = server_mod.fetch_image_safe("http://i0.hdslb.com/redirect.png")
        assert data == b"real"
        assert "i1.hdslb.com" in opener.last_url

    def test_redirect_to_internal_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        patch_image_opener(
            monkeypatch,
            [("redirect", 302, "http://192.168.0.1/admin"), FakeImageResp(data=b"secret")],
        )
        with pytest.raises(ValueError):
            server_mod.fetch_image_safe("http://i0.hdslb.com/redirect.png")

    def test_too_many_redirects_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        redirects = [("redirect", 302, "http://i0.hdslb.com/loop.png")] * 5
        patch_image_opener(monkeypatch, redirects)
        with pytest.raises(ValueError, match="重定向"):
            server_mod.fetch_image_safe("http://i0.hdslb.com/loop.png")


class TestEnsurePublicHost:
    def test_loopback_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("127.0.0.1", 0))],
        )
        with pytest.raises(ValueError, match="非公网"):
            server_mod.ensure_public_host("localhost.example.com")

    def test_private_ip_rejected(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("10.0.0.5", 0))],
        )
        with pytest.raises(ValueError):
            server_mod.ensure_public_host("intranet.example.com")

    def test_dns_failure_rejected(self, monkeypatch):
        def boom(*a, **kw):
            raise OSError("gaierror")

        monkeypatch.setattr(server_mod.socket, "getaddrinfo", boom)
        with pytest.raises(ValueError, match="无法解析"):
            server_mod.ensure_public_host("nonexistent.example.com")

    def test_public_ip_allowed(self, monkeypatch):
        monkeypatch.setattr(
            server_mod.socket, "getaddrinfo",
            lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        server_mod.ensure_public_host("i0.hdslb.com")
