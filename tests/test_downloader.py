# -*- coding: utf-8 -*-
"""链接提取、URL 规范化、画质选择、Cookie 转换等纯函数测试（无网络、无磁盘副作用）。"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402


# ---------- 非法输入 / URL 提取边界 ----------

class TestInvalidInput:
    def test_empty_text_raises(self):
        with pytest.raises(ValueError, match="请输入或粘贴"):
            downloader.extract_url_from_text("")
        with pytest.raises(ValueError):
            downloader.extract_url_from_text("   ")
        with pytest.raises(ValueError):
            downloader.extract_url_from_text(None)

    def test_plain_text_without_link_raises(self):
        with pytest.raises(ValueError, match="未在输入文本中识别到有效链接"):
            downloader.extract_url_from_text("这是一段不包含链接的普通文字")

    def test_extract_all_empty_raises(self):
        with pytest.raises(ValueError):
            downloader.extract_all_urls("")
        with pytest.raises(ValueError):
            downloader.extract_all_urls("没有任何链接的一段话")

    def test_trailing_punctuation_is_stripped(self):
        res = downloader.extract_url_from_text("看这个 https://v.douyin.com/iRNB1234/。")
        assert res["url"] == "https://v.douyin.com/iRNB1234/"

    def test_extract_all_dedup_and_order(self):
        raw = "https://v.douyin.com/aaa/ https://www.bilibili.com/video/BV1GJ411x7h7 https://v.douyin.com/aaa/"
        items = downloader.extract_all_urls(raw)
        assert [i["url"] for i in items] == [
            "https://v.douyin.com/aaa/",
            "https://www.bilibili.com/video/BV1GJ411x7h7",
        ]

    def test_extract_all_bv_fallback(self):
        items = downloader.extract_all_urls("两个视频 BV1GJ411x7h7 和 BV1xx411c7mD")
        assert [i["url"] for i in items] == [
            "https://www.bilibili.com/video/BV1GJ411x7h7",
            "https://www.bilibili.com/video/BV1xx411c7mD",
        ]
        assert all(i["platform"] == "bilibili" for i in items)

    def test_multiple_urls_prefers_bili_or_douyin(self):
        raw = "首页 https://www.example.com/page 再看 https://b23.tv/abcDEF1"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "bilibili"


class TestLinkExtraction:
    def test_douyin_share_text(self):
        raw = "4.89 复制打开抖音，看看【测试账号的作品】今天天气真好 https://v.douyin.com/iRNB1234/ 03/18 a@b.cD"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "douyin"
        assert res["url"] == "https://v.douyin.com/iRNB1234/"

    def test_douyin_modal_id_normalization(self):
        raw = "https://www.douyin.com/discover?modal_id=7345678901234567890&foo=bar"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "douyin"
        assert res["url"] == "https://www.douyin.com/video/7345678901234567890"

    def test_iesdouyin_share_normalization(self):
        raw = "https://www.iesdouyin.com/share/video/7710839093462125834/?region=CN"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "douyin"
        assert res["url"] == "https://www.douyin.com/video/7710839093462125834"

    def test_bilibili_share_and_tracking_cleanup(self):
        raw = "【测试视频-哔哩哔哩】 https://www.bilibili.com/video/BV1xx411c7mD/?p=2&spm_id_from=333.999"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "bilibili"
        assert res["url"] == "https://www.bilibili.com/video/BV1xx411c7mD?p=2"

    def test_bilibili_short_link(self):
        raw = "看看这个 https://b23.tv/abcDEF1！"
        res = downloader.extract_url_from_text(raw)
        assert res["platform"] == "bilibili"
        assert res["url"] == "https://b23.tv/abcDEF1"

    def test_bare_bvid_and_avid(self):
        res_bv = downloader.extract_url_from_text("视频号 BV1GJ411x7h7 推荐")
        assert res_bv["platform"] == "bilibili"
        assert res_bv["url"] == "https://www.bilibili.com/video/BV1GJ411x7h7"

        res_av = downloader.extract_url_from_text("av170001")
        assert res_av["platform"] == "bilibili"
        assert res_av["url"] == "https://www.bilibili.com/video/av170001"

    def test_platform_detection_other(self):
        assert downloader.detect_platform("https://example.com/video") == "other"

    def test_normalize_url_passthrough_non_platform(self):
        assert downloader.normalize_url("https://example.com/a.b/") == "https://example.com/a.b/"


# ---------- 画质选择与元信息 ----------

class TestFormatsAndQualities:
    def test_format_selector_best(self):
        fmt, pp, merge = downloader.build_format_selector("best")
        assert fmt == "bv*+ba/b"
        assert pp == []
        assert merge == "mp4"

    def test_format_selector_audio(self):
        fmt_mp3, pp_mp3, merge_mp3 = downloader.build_format_selector("audio_mp3")
        assert fmt_mp3 == "ba/b"
        assert pp_mp3[0]["preferredcodec"] == "mp3"
        assert merge_mp3 is None

        fmt_m4a, pp_m4a, _ = downloader.build_format_selector("audio_m4a")
        assert pp_m4a[0]["preferredcodec"] == "m4a"

    def test_format_selector_heights(self):
        for h in ("2160", "1080", "720", "480", "360"):
            fmt, _, merge = downloader.build_format_selector(h)
            assert f"height<={h}" in fmt
            assert merge == "mp4"

    def test_format_selector_custom_id(self):
        fmt, _, merge = downloader.build_format_selector("id:137")
        assert fmt.startswith("137+ba/")
        assert merge == "mp4"

    def test_format_selector_case_and_strip(self):
        fmt, _, _ = downloader.build_format_selector("  BEST ")
        assert fmt == "bv*+ba/b"

    def test_summarize_qualities(self):
        sample_info = {
            "formats": [
                {"vcodec": "avc1", "height": 1080, "fps": 60, "tbr": 4200, "filesize": 50 * 1024 * 1024},
                {"vcodec": "avc1", "height": 1080, "fps": 30, "tbr": 2100, "filesize": 25 * 1024 * 1024},
                {"vcodec": "avc1", "height": 720, "fps": 30, "tbr": 1200},
                {"vcodec": "none", "acodec": "mp4a", "tbr": 128},
            ]
        }
        options = downloader.summarize_available_qualities(sample_info)
        assert [o["value"] for o in options] == ["best", "1080", "720", "audio_mp3", "audio_m4a"]

    def test_summarize_qualities_empty_formats(self):
        options = downloader.summarize_available_qualities({})
        assert [o["value"] for o in options] == ["best", "audio_mp3", "audio_m4a"]

    def test_summarize_qualities_4k_bucket(self):
        options = downloader.summarize_available_qualities(
            {"formats": [{"vcodec": "hevc", "height": 2160, "tbr": 9000}]}
        )
        assert options[1]["value"] == "2160"
        assert "4K" in options[1]["label"]

    def test_format_duration(self):
        assert downloader.format_duration(None) == "--:--"
        assert downloader.format_duration(0) == "00:00"
        assert downloader.format_duration(65) == "01:05"
        assert downloader.format_duration(3671) == "01:01:11"


# ---------- Cookie 转换 ----------

class TestCookieConversion:
    def test_raw_cookie_to_netscape(self):
        txt = downloader.raw_cookie_to_netscape("Cookie: ttwid=abc123; s_v_web_id=verify_xyz", ".douyin.com")
        assert "# Netscape HTTP Cookie File" in txt
        assert ".douyin.com\tTRUE\t/\tFALSE\t" in txt
        assert "\tttwid\tabc123" in txt
        assert "\ts_v_web_id\tverify_xyz" in txt

    def test_raw_cookie_to_netscape_multiline_and_empty_items(self):
        txt = downloader.raw_cookie_to_netscape("a=1\nb=2\n;; =bad ;", ".bilibili.com")
        lines = [ln for ln in txt.splitlines() if ln and not ln.startswith("#")]
        assert len(lines) == 2

    def test_raw_cookie_to_netscape_empty(self):
        assert downloader.raw_cookie_to_netscape("", ".douyin.com").strip().endswith(
            "# Netscape HTTP Cookie File"
        )


# ---------- 任务数据模型 ----------

class TestTaskModel:
    def test_to_dict_file_exists(self, tmp_path):
        task = downloader.DownloadTask(
            id="t1", url="u", raw_input="u", platform="bilibili", quality="best"
        )
        assert task.to_dict()["file_exists"] is False
        task.output_path = str(tmp_path / "nope.mp4")
        assert task.to_dict()["file_exists"] is False
        f = tmp_path / "yes.mp4"
        f.write_bytes(b"x")
        task.output_path = str(f)
        assert task.to_dict()["file_exists"] is True

    def test_to_public_dict_has_status_fields(self, tmp_path):
        settings = downloader.AppSettings()
        data = settings.to_public_dict(tmp_path / "missing.txt")
        assert data["has_cookies_file"] is False
        assert isinstance(data["ffmpeg_found"], bool)
        assert "cookie_mode" in data


# ---------- 错误翻译 ----------

class TestErrorTranslation:
    def test_browser_cookie_lock(self):
        msg = downloader.translate_error_message("Could not copy Chrome cookie database", "bilibili")
        assert "锁定" in msg

    def test_douyin_risk_control(self):
        msg = downloader.translate_error_message("Fresh cookies are needed for douyin", "douyin")
        assert "风控" in msg

    def test_bilibili_412(self):
        msg = downloader.translate_error_message("HTTP Error 412: Precondition Failed", "bilibili")
        assert "412" in msg

    def test_403_and_unsupported(self):
        assert "403" in downloader.translate_error_message("403 Forbidden", "other")
        assert "不支持" in downloader.translate_error_message("Unsupported URL", "other")

    def test_invalid_and_unavailable(self):
        assert "格式无效" in downloader.translate_error_message("is not a valid URL", "other")
        assert "不可访问" in downloader.translate_error_message("Video unavailable", "other")

    def test_douyin_parse_failure_includes_original(self):
        msg = downloader.translate_error_message("Unable to extract jsc data", "douyin")
        assert "Unable to extract" in msg

    def test_unknown_error_passthrough(self):
        assert downloader.translate_error_message("weird error", "other") == "weird error"
