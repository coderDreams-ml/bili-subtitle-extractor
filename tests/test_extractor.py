#!/usr/bin/env python3
"""
bili-subtitle-extractor 单元测试（零网络、零第三方依赖）

怎么跑：
    python tests/test_extractor.py          # 或 python -m unittest discover -s tests

为什么只测这些：本工具的核心价值是「BV 号进去，SRT + TXT 出来」，
其中真正容易改坏、且不需要联网就能验的是纯函数层：
BV 号抽取、SRT 时间格式化、文件名消毒、字幕 body → SRT/TXT、
ASR 文本 → SRT/TXT、字幕择优、缓存读写与过期、SSL 上下文。
联网部分（B站 API / ASR）留给手工冒烟，CI 不碰，避免把网络抖动当成红灯。
"""

import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bili_subtitle_extractor as be  # noqa: E402


class TestExtractBvid(unittest.TestCase):
    def test_plain_bvid(self):
        self.assertEqual(be.extract_bvid("BV1xx411c7mD"), "BV1xx411c7mD")

    def test_bvid_from_url(self):
        url = "https://www.bilibili.com/video/BV1xx411c7mD/?p=2"
        self.assertEqual(be.extract_bvid(url), "BV1xx411c7mD")

    def test_bvid_from_url_with_query_and_spm(self):
        url = "https://www.bilibili.com/video/BV1xx411c7mD?spm_id_from=333.999"
        self.assertEqual(be.extract_bvid(url), "BV1xx411c7mD")

    def test_invalid_input_raises(self):
        with self.assertRaises(ValueError):
            be.extract_bvid("not-a-bvid")

    def test_regex_anchor(self):
        self.assertIsNotNone(be.BV_RE.match("BV1xx411c7mD"))
        self.assertIsNone(be.BV_RE.match("BV1xx411c7"))  # 只有 9 位，不能放行


class TestFmtSrtTime(unittest.TestCase):
    def test_zero(self):
        self.assertEqual(be.fmt_srt_time(0), "00:00:00,000")

    def test_hms_millis(self):
        self.assertEqual(be.fmt_srt_time(3661.5), "01:01:01,500")

    def test_comma_not_dot(self):
        # SRT 规范用逗号分隔毫秒，写成点会让播放器解析失败
        self.assertNotIn(".", be.fmt_srt_time(1.234))
        self.assertIn(",", be.fmt_srt_time(1.234))

    def test_padding(self):
        self.assertEqual(be.fmt_srt_time(5), "00:00:05,000")


class TestFmtElapsed(unittest.TestCase):
    def test_formats_ranges(self):
        self.assertEqual(be.fmt_elapsed(0.426), "0.43s")
        self.assertEqual(be.fmt_elapsed(12.34), "12.3s")
        self.assertEqual(be.fmt_elapsed(65.2), "1m 05.2s")
        self.assertEqual(be.fmt_elapsed(3723), "1h 02m 03s")
        self.assertEqual(be.fmt_elapsed(-1), "0.00s")


class TestSafeFilename(unittest.TestCase):
    def test_strip_illegal_chars(self):
        self.assertEqual(be.safe_filename('a/b:c*d?e"f<g>h|i'), "a_b_c_d_e_f_g_h_i")

    def test_truncate(self):
        self.assertEqual(len(be.safe_filename("x" * 100, max_len=10)), 10)

    def test_keep_chinese(self):
        self.assertEqual(be.safe_filename("视频标题"), "视频标题")


class TestBodyToSrt(unittest.TestCase):
    def setUp(self):
        self.body = [
            {"from": 0.0, "to": 2.0, "content": "第一句"},
            {"from": 2.0, "to": 4.5, "content": "第二句"},
        ]

    def test_srt_structure(self):
        srt, txt = be.body_to_srt(self.body)
        lines = srt.split("\n")
        self.assertEqual(lines[0], "1")
        self.assertEqual(lines[1], "00:00:00,000 --> 00:00:02,000")
        self.assertEqual(lines[2], "第一句")
        self.assertEqual(lines[4], "2")

    def test_txt_content(self):
        _, txt = be.body_to_srt(self.body)
        self.assertEqual(txt, "第一句\n第二句")

    def test_empty_content_skipped(self):
        body = [{"from": 0, "to": 1, "content": ""},
                {"from": 1, "to": 2, "content": "有字"}]
        srt, txt = be.body_to_srt(body)
        self.assertEqual(txt, "有字")
        self.assertNotIn("无", srt)

    def test_missing_to_defaults_to_from_plus_5(self):
        srt, _ = be.body_to_srt([{"from": 10.0, "content": "x"}])
        self.assertIn("00:00:10,000 --> 00:00:15,000", srt)


class TestAsrTextToSrt(unittest.TestCase):
    def test_sentence_split(self):
        srt, txt = be.asr_text_to_srt("这是一句足够长的句子用于测试断句。这是第二句足够长的句子。")
        self.assertIn("这是一句足够长的句子用于测试断句。", txt)
        self.assertTrue(srt.startswith("1\n"))

    def test_no_content_dropped(self):
        # 断句不能丢字：把所有条目的文字拼回去应与原文（去空白后）一致
        raw = "第一句话内容足够长。第二句话内容足够长。第三句话内容足够长。"
        srt, txt = be.asr_text_to_srt(raw)
        joined = "".join(txt.split("\n"))
        self.assertEqual(joined.replace(" ", ""), raw.replace(" ", ""))

    def test_empty_input(self):
        srt, txt = be.asr_text_to_srt("")
        self.assertEqual(srt, "")
        self.assertEqual(txt, "")

    def test_estimated_timestamps_increase(self):
        srt, _ = be.asr_text_to_srt("第一句话内容足够长。第二句话内容足够长。")
        starts = [ln.split(" --> ")[0] for ln in srt.split("\n") if " --> " in ln]
        self.assertTrue(len(starts) >= 2)
        self.assertLess(starts[0], starts[1])  # 估算时间戳必须递增，否则播放器会倒放


class TestSegmentsToSrt(unittest.TestCase):
    def test_exact_timestamps_and_txt(self):
        segments = [
            {"start": 1.25, "end": 3.5, "text": "第一句"},
            {"start": 4.0, "end": 6.75, "text": "第二句"},
        ]
        srt, txt = be.segments_to_srt(segments)
        lines = srt.split("\n")
        self.assertEqual(lines[0], "1")
        self.assertEqual(lines[1], "00:00:01,250 --> 00:00:03,500")
        self.assertEqual(lines[2], "第一句")
        self.assertEqual(lines[4], "2")
        self.assertEqual(lines[5], "00:00:04,000 --> 00:00:06,750")
        self.assertEqual(txt, "第一句\n第二句")

    def test_skip_empty_and_clamp_bounds(self):
        segments = [
            {"start": 0.0, "end": 1.0, "text": "   "},
            {"start": -2.0, "end": -5.0, "text": "有效句"},
        ]
        srt, txt = be.segments_to_srt(segments)
        self.assertEqual(txt, "有效句")
        self.assertIn("00:00:00,000 --> 00:00:00,000", srt)
        self.assertTrue(srt.startswith("1\n"))


class TestAsrProviderSelection(unittest.TestCase):
    def test_default_models(self):
        self.assertEqual(be.default_asr_model_for_provider("siliconflow"), be.SILICONFLOW_ASR_MODEL)
        self.assertEqual(be.default_asr_model_for_provider("faster-whisper"), be.LOCAL_ASR_DEFAULT_MODEL)

    def test_auto_prefers_siliconflow_when_key_present(self):
        self.assertEqual(
            be.resolve_asr_provider("auto", asr_key="sk-test", faster_whisper_available=True),
            "siliconflow",
        )

    def test_auto_falls_back_to_faster_whisper_when_installed(self):
        self.assertEqual(
            be.resolve_asr_provider("auto", asr_key="", faster_whisper_available=True),
            "faster-whisper",
        )

    def test_auto_raises_when_neither_available(self):
        with self.assertRaises(RuntimeError) as ctx:
            be.resolve_asr_provider("auto", asr_key="", faster_whisper_available=False)
        self.assertIn("faster-whisper", str(ctx.exception))

    def test_explicit_faster_whisper_overrides_key(self):
        self.assertEqual(
            be.resolve_asr_provider("faster-whisper", asr_key="sk-test", faster_whisper_available=True),
            "faster-whisper",
        )

    def test_invalid_provider_raises(self):
        with self.assertRaises(ValueError):
            be.resolve_asr_provider("unknown-engine")

    def test_check_faster_whisper_force_refresh(self):
        orig = be._FASTER_WHISPER_AVAILABLE
        self.addCleanup(setattr, be, "_FASTER_WHISPER_AVAILABLE", orig)
        be._FASTER_WHISPER_AVAILABLE = False
        with mock.patch("importlib.util.find_spec", return_value=object()):
            self.assertFalse(be.check_faster_whisper(force_refresh=False))
            self.assertTrue(be.check_faster_whisper(force_refresh=True))


class TestTranscribeFasterWhisper(unittest.TestCase):
    def setUp(self):
        be._WHISPER_MODELS.clear()
        self.addCleanup(be._WHISPER_MODELS.clear)

    def test_transcribe_caches_model_and_materializes_segments(self):
        created = []
        transcribe_calls = []

        class FakeSeg:
            def __init__(self, start, end, text):
                self.start = start
                self.end = end
                self.text = text

        class FakeInfo:
            language = "zh"
            language_probability = 0.99
            duration = 5.0

        class FakeWhisperModel:
            def __init__(self, model_name, **kwargs):
                created.append((model_name, kwargs))

            def transcribe(self, audio_path, **kwargs):
                transcribe_calls.append((audio_path, kwargs))
                return iter([FakeSeg(0.5, 2.0, " 你好 "), FakeSeg(2.0, 2.5, "   "), FakeSeg(2.5, 4.0, "世界")]), FakeInfo()

        fake_mod = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_mod}):
            txt1, segs1, meta1 = be.transcribe_faster_whisper(
                "demo.m4a",
                model_name="small",
                device="cpu",
                compute_type="auto",
                language="auto",
                vad_filter=True,
            )
            txt2, _, _ = be.transcribe_faster_whisper(
                "demo2.m4a",
                model_name="small",
                device="cpu",
                compute_type="default",
                language="auto",
                vad_filter=True,
            )

        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][1]["compute_type"], "default")
        self.assertIsNone(transcribe_calls[0][1]["language"])
        self.assertTrue(transcribe_calls[0][1]["vad_filter"])
        self.assertEqual(txt1, "你好\n世界")
        self.assertEqual(txt2, "你好\n世界")
        self.assertEqual(len(segs1), 2)
        self.assertEqual(segs1[0], {"start": 0.5, "end": 2.0, "text": "你好"})
        self.assertEqual(meta1["language"], "zh")

    def test_missing_dependency_raises_helpful_error(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            with self.assertRaises(RuntimeError) as ctx:
                be.transcribe_faster_whisper("demo.m4a")
        self.assertIn("pip install faster-whisper", str(ctx.exception))

    def test_clear_whisper_models(self):
        be._WHISPER_MODELS[("small", "cpu", "default", None)] = object()
        self.assertEqual(be.clear_whisper_models(), 1)
        self.assertEqual(len(be._WHISPER_MODELS), 0)
        self.assertEqual(be.clear_whisper_models(), 0)

    def test_metadata_errors_fallback_decodes_waveform(self):
        inputs = []
        fake_waveform = object()

        class FakeSeg:
            start = 0.0
            end = 1.2
            text = "兼容新版PyAV"

        class FakeInfo:
            language = "zh"
            language_probability = 0.98
            duration = 1.2

        class FakeWhisperModel:
            def __init__(self, model_name, **kwargs):
                pass

            def transcribe(self, audio, **kwargs):
                inputs.append(audio)
                if isinstance(audio, str):
                    raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")
                return iter([FakeSeg()]), FakeInfo()

        fake_mod = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with (
            mock.patch.dict(sys.modules, {"faster_whisper": fake_mod}),
            mock.patch.object(be, "_decode_audio_with_pyav", return_value=fake_waveform) as decode_mock,
        ):
            txt, segs, meta = be.transcribe_faster_whisper("demo.m4a", model_name="small", device="cpu")

        decode_mock.assert_called_once_with("demo.m4a")
        self.assertEqual(inputs[0], "demo.m4a")
        self.assertIs(inputs[1], fake_waveform)
        self.assertEqual(txt, "兼容新版PyAV")
        self.assertEqual(len(segs), 1)
        self.assertEqual(meta["language"], "zh")

    def test_auto_device_falls_back_to_cpu_when_cublas_missing(self):
        attempts = []

        class FakeSeg:
            start = 0.0
            end = 1.0
            text = "回退成功"

        class FakeInfo:
            language = "zh"
            language_probability = 0.99
            duration = 1.0

        class FakeWhisperModel:
            def __init__(self, model_name, **kwargs):
                self.device = kwargs["device"]
                self.compute_type = kwargs["compute_type"]
                attempts.append((self.device, self.compute_type))

            def transcribe(self, audio, **kwargs):
                if self.device == "auto":
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                return iter([FakeSeg()]), FakeInfo()

        fake_mod = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_mod}):
            txt, segs, meta = be.transcribe_faster_whisper(
                "demo.m4a",
                model_name="small",
                device="auto",
                compute_type="default",
            )

        self.assertEqual(attempts, [("auto", "default"), ("cpu", "int8")])
        self.assertEqual(txt, "回退成功")
        self.assertEqual(len(segs), 1)
        self.assertEqual(meta["device"], "cpu")
        self.assertEqual(meta["compute_type"], "int8")
        self.assertIn("cublas64_12.dll", meta["fallback_warning"])
        self.assertNotIn(("small", "auto", "default", None), be._WHISPER_MODELS)
        self.assertIn(("small", "cpu", "int8", None), be._WHISPER_MODELS)

    def test_explicit_cuda_missing_cublas_raises_actionable_error(self):
        class FakeWhisperModel:
            def __init__(self, model_name, **kwargs):
                pass

            def transcribe(self, audio, **kwargs):
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")

        fake_mod = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_mod}):
            with self.assertRaises(RuntimeError) as ctx:
                be.transcribe_faster_whisper("demo.m4a", model_name="small", device="cuda")
        self.assertIn("nvidia-cublas-cu12", str(ctx.exception))
        self.assertIn("cpu", str(ctx.exception))

    def test_resolve_whisper_language_simplified_and_traditional(self):
        self.assertEqual(be._resolve_whisper_language("auto"), (None, None))
        self.assertEqual(be._resolve_whisper_language("zh-hans"), ("zh", "以下是普通话的句子。"))
        self.assertEqual(be._resolve_whisper_language("zh_CN"), ("zh", "以下是普通话的句子。"))
        self.assertEqual(be._resolve_whisper_language("zh-hant"), ("zh", "以下是繁體中文的句子。"))
        self.assertEqual(be._resolve_whisper_language("en"), ("en", None))

    def test_transcribe_passes_simplified_initial_prompt(self):
        captured = {}

        class FakeSeg:
            start = 0.0
            end = 1.0
            text = "你好世界"

        class FakeInfo:
            language = "zh"
            language_probability = 0.99
            duration = 1.0

        class FakeWhisperModel:
            def __init__(self, model_name, **kwargs):
                pass

            def transcribe(self, audio, **kwargs):
                captured.update(kwargs)
                return iter([FakeSeg()]), FakeInfo()

        fake_mod = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake_mod}):
            be.transcribe_faster_whisper("demo.m4a", model_name="small", device="cpu", language="zh-hans")

        self.assertEqual(captured["language"], "zh")
        self.assertEqual(captured["initial_prompt"], "以下是普通话的句子。")

    def test_register_nvidia_dll_dirs_retains_handles_and_prepends_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "Lib", "site-packages", "nvidia", "cublas", "bin")
            os.makedirs(bin_dir)
            orig_dirs = set(be._NVIDIA_DLL_DIRS_REGISTERED)
            orig_handles = list(be._NVIDIA_DLL_HANDLES)
            orig_path = os.environ.get("PATH", "")
            self.addCleanup(lambda: be._NVIDIA_DLL_DIRS_REGISTERED.clear() or be._NVIDIA_DLL_DIRS_REGISTERED.update(orig_dirs))
            self.addCleanup(lambda: be._NVIDIA_DLL_HANDLES.__setitem__(slice(None), orig_handles))
            self.addCleanup(lambda: os.environ.__setitem__("PATH", orig_path))

            fake_cookie = object()
            with (
                mock.patch.object(be.sys, "platform", "win32"),
                mock.patch.object(be.sys, "prefix", tmp),
                mock.patch.object(be.sys, "base_prefix", tmp),
                mock.patch("os.add_dll_directory", create=True, return_value=fake_cookie) as add_mock,
            ):
                be._register_nvidia_dll_dirs()

            add_mock.assert_called_once_with(bin_dir)
            self.assertIn(fake_cookie, be._NVIDIA_DLL_HANDLES)
            self.assertTrue(os.environ["PATH"].startswith(bin_dir))


class TestExtractSubtitleLocalAsr(unittest.TestCase):
    def test_local_asr_writes_exact_srt_and_cleans_temp(self):
        fake_info = {
            "bvid": "BV1xx411c7mD",
            "aid": 42,
            "title": "本地转写测试",
            "author": "UP",
            "duration": 12,
            "pages": [{"page": 1, "cid": 888, "part": "P1", "duration": 12}],
        }

        def fake_download(_url, output_path, ssl_verify=True, proxy=None):
            with open(output_path, "wb") as f:
                f.write(b"fake-m4a")

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(be, "fetch_video_info", return_value=fake_info),
                mock.patch.object(be, "fetch_subtitle_list", return_value=[]),
                mock.patch.object(be, "check_faster_whisper", return_value=True),
                mock.patch.object(be, "fetch_audio_url", return_value={"url": "https://example.com/a.m4a"}),
                mock.patch.object(be, "download_audio_direct", side_effect=fake_download),
                mock.patch.object(
                    be,
                    "transcribe_faster_whisper",
                    return_value=("第一句\n第二句", [{"start": 0.0, "end": 1.5, "text": "第一句"}, {"start": 1.5, "end": 3.0, "text": "第二句"}], {"language": "zh"}),
                ),
            ):
                be.extract_subtitle("BV1xx411c7mD", output_dir=tmp, page=1, asr_provider="faster-whisper")

            temp_audio = os.path.join(tmp, ".temp", "BV1xx411c7mD_p1.m4a")
            self.assertFalse(os.path.exists(temp_audio))
            folder = os.path.join(tmp, "BV1xx411c7mD_p1_P1")
            with open(os.path.join(folder, "metadata.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            with open(os.path.join(folder, "subtitle.srt"), "r", encoding="utf-8") as f:
                srt = f.read()
            self.assertEqual(meta["source"], "asr_faster_whisper")
            self.assertEqual(meta["timestamp_mode"], "exact")
            self.assertEqual(meta["asr_model"], "small")
            self.assertEqual(meta["asr_language"], "zh")
            self.assertIsInstance(meta["elapsed_seconds"], float)
            self.assertIn("download_seconds", meta["timing"])
            self.assertIn("asr_seconds", meta["timing"])
            self.assertIn("total_seconds", meta["timing"])
            self.assertIn("00:00:01,500 --> 00:00:03,000", srt)

    def test_temp_audio_removed_on_asr_failure(self):
        fake_info = {
            "bvid": "BV1xx411c7mD",
            "aid": 42,
            "title": "异常清理测试",
            "author": "UP",
            "duration": 12,
            "pages": [{"page": 1, "cid": 888, "part": "P1", "duration": 12}],
        }

        def fake_download(_url, output_path, ssl_verify=True, proxy=None):
            with open(output_path, "wb") as f:
                f.write(b"fake-m4a")

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(be, "fetch_video_info", return_value=fake_info),
                mock.patch.object(be, "fetch_subtitle_list", return_value=[]),
                mock.patch.object(be, "check_faster_whisper", return_value=True),
                mock.patch.object(be, "fetch_audio_url", return_value={"url": "https://example.com/a.m4a"}),
                mock.patch.object(be, "download_audio_direct", side_effect=fake_download),
                mock.patch.object(be, "transcribe_faster_whisper", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaises(RuntimeError):
                    be.extract_subtitle("BV1xx411c7mD", output_dir=tmp, page=1, asr_provider="faster-whisper")

            temp_audio = os.path.join(tmp, ".temp", "BV1xx411c7mD_p1.m4a")
            self.assertFalse(os.path.exists(temp_audio))


class TestFindBestSubtitle(unittest.TestCase):
    def test_ai_zh_wins(self):
        subs = [{"lan": "en-US", "lan_doc": "英语"},
                {"lan": "ai-zh", "lan_doc": "中文（自动生成）"}]
        self.assertEqual(be.find_best_subtitle(subs)["lan"], "ai-zh")

    def test_chinese_doc_wins_over_other(self):
        subs = [{"lan": "ja", "lan_doc": "日语"},
                {"lan": "zh-Hans", "lan_doc": "中文（简体）"}]
        self.assertEqual(be.find_best_subtitle(subs)["lan"], "zh-Hans")

    def test_fallback_to_first(self):
        subs = [{"lan": "ko", "lan_doc": "韩语"}]
        self.assertEqual(be.find_best_subtitle(subs)["lan"], "ko")

    def test_empty_returns_none(self):
        self.assertIsNone(be.find_best_subtitle([]))


class TestCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = be.Cache(os.path.join(self.tmp.name, ".cache"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip(self):
        self.cache.set("BV1", 123, {"title": "t"})
        self.assertEqual(self.cache.get("BV1", 123)["title"], "t")

    def test_miss_returns_none(self):
        self.assertIsNone(self.cache.get("BVnope", 1))

    def test_expired_returns_none(self):
        self.cache.set("BV2", 1, {"title": "old"})
        p = os.path.join(self.cache.cache_dir, "BV2_1.json")
        import json
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["_cached_at"] = time.time() - (be.CACHE_TTL + 10)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f)
        self.assertIsNone(self.cache.get("BV2", 1))

    def test_corrupted_file_returns_none(self):
        os.makedirs(self.cache.cache_dir, exist_ok=True)
        with open(os.path.join(self.cache.cache_dir, "BV3_1.json"), "w", encoding="utf-8") as f:
            f.write("{ not json")
        self.assertIsNone(self.cache.get("BV3", 1))


class TestSslContext(unittest.TestCase):
    def test_verify_false_disables_checks(self):
        ctx = be.build_ssl_context(False)
        self.assertFalse(ctx.check_hostname)

    def test_default_verifies(self):
        ctx = be.build_ssl_context(True)
        self.assertTrue(ctx.check_hostname)

    def test_context_is_cached(self):
        self.assertIs(be.build_ssl_context(True), be.build_ssl_context(True))


class TestUgcSeason(unittest.TestCase):
    def _sample_raw_season(self):
        return {
            "id": 987654,
            "title": "Python: 入门到实战...",
            "mid": 42,
            "intro": "系列合集",
            "sections": [
                {
                    "id": 10,
                    "title": "正片",
                    "type": 1,
                    "episodes": [
                        {
                            "bvid": "BV1aa411c7m1",
                            "aid": 1,
                            "cid": 101,
                            "title": "第一集",
                            "arc": {"videos": 1, "durations": 120},
                            "page": {"duration": 120},
                        },
                        {
                            "bvid": "BV1bb411c7m2",
                            "aid": 2,
                            "cid": 102,
                            "title": "第二集（多P）",
                            "arc": {"videos": 3, "durations": 300},
                            "page": {"duration": 100},
                        },
                        {
                            "bvid": "invalid-bv",
                            "aid": 999,
                            "cid": 999,
                            "title": "脏数据应跳过",
                        },
                    ],
                },
                {
                    "id": 20,
                    "title": "番外",
                    "type": 2,
                    "episodes": [
                        {
                            "bvid": "BV1cc411c7m3",
                            "aid": 3,
                            "cid": 103,
                            "title": "花絮",
                            "arc": {"videos": 1, "durations": 60},
                        }
                    ],
                },
            ],
        }

    def test_parse_ugc_season_handles_empty_and_valid(self):
        self.assertIsNone(be.parse_ugc_season(None))
        self.assertIsNone(be.parse_ugc_season({}))
        self.assertIsNone(be.parse_ugc_season({"id": 1, "sections": []}))

        season = be.parse_ugc_season(self._sample_raw_season())
        self.assertEqual(season["id"], 987654)
        self.assertEqual(season["episode_count"], 3)
        self.assertEqual(len(season["sections"]), 2)
        self.assertEqual([e["index"] for e in season["episodes"]], [1, 2, 3])
        self.assertFalse(season["episodes"][0]["is_multi_page"])
        self.assertTrue(season["episodes"][1]["is_multi_page"])
        self.assertEqual(season["episodes"][1]["videos"], 3)
        self.assertEqual(season["episodes"][2]["section_title"], "番外")
        self.assertEqual(season["episodes"][2]["duration"], 60)

    def test_parse_episode_selection(self):
        self.assertEqual(be.parse_episode_selection("all", 4), [1, 2, 3, 4])
        self.assertEqual(be.parse_episode_selection("1-2, 4，2", 5), [1, 2, 4])
        for bad in ("0", "6", "3-2", "abc", "1-x", ","):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    be.parse_episode_selection(bad, 5)

    def test_season_folder_name_sanitizes_windows_trailing_dots(self):
        name = be.season_folder_name("Python: 入门... ", 987654)
        self.assertEqual(name, "Python_ 入门_season987654")
        self.assertEqual(be.season_folder_name("...", 7), "合集_season7")

    def test_extract_season_requires_ugc_season(self):
        no_season = {
            "bvid": "BV1aa411c7m1",
            "aid": 1,
            "title": "单视频",
            "author": "UP",
            "duration": 10,
            "pages": [{"page": 1, "cid": 101, "part": "P1", "duration": 10}],
            "season": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(be, "fetch_video_info", return_value=no_season):
                with self.assertRaises(ValueError):
                    be.extract_season("BV1aa411c7m1", output_dir=tmp)

    def test_extract_season_isolates_failure_and_writes_manifest(self):
        parsed_season = be.parse_ugc_season(self._sample_raw_season())
        info_map = {
            "BV1aa411c7m1": {
                "bvid": "BV1aa411c7m1",
                "aid": 1,
                "title": "第一集",
                "author": "UP",
                "duration": 120,
                "pages": [{"page": 1, "cid": 101, "part": "正片1", "duration": 120}],
                "season": parsed_season,
            },
            "BV1cc411c7m3": {
                "bvid": "BV1cc411c7m3",
                "aid": 3,
                "title": "花絮",
                "author": "UP",
                "duration": 60,
                "pages": [{"page": 1, "cid": 103, "part": "花絮1", "duration": 60}],
                "season": parsed_season,
            },
        }
        fetched_bvids = []

        def fake_fetch_info(bvid, ssl_verify=True, proxy=None):
            fetched_bvids.append(bvid)
            if bvid == "BV1bb411c7m2":
                raise RuntimeError("稿件已失效")
            return info_map[bvid]

        with tempfile.TemporaryDirectory() as tmp:
            cache = be.Cache(os.path.join(tmp, ".cache"))
            with (
                mock.patch.object(be, "fetch_video_info", side_effect=fake_fetch_info),
                mock.patch.object(
                    be,
                    "fetch_subtitle_list",
                    return_value=[{"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": "//example.com/s.json"}],
                ),
                mock.patch.object(
                    be,
                    "download_subtitle_json",
                    return_value=("测试字幕", [{"from": 0.0, "to": 1.0, "content": "测试字幕"}]),
                ),
            ):
                manifest = be.extract_season(
                    "BV1aa411c7m1",
                    output_dir=tmp,
                    episodes="all",
                    cache=cache,
                    request_delay=0.0,
                )

            # 种子视频只应请求一次 fetch_video_info
            self.assertEqual(fetched_bvids.count("BV1aa411c7m1"), 1)
            self.assertEqual(manifest["succeeded"], 2)
            self.assertEqual(manifest["cached"], 0)
            self.assertEqual(manifest["failed"], 1)
            self.assertEqual([e["status"] for e in manifest["episodes"]], ["ok", "failed", "ok"])

            sdir = os.path.join(tmp, be.season_folder_name(parsed_season["title"], parsed_season["id"]))
            self.assertTrue(os.path.isfile(os.path.join(sdir, "season_manifest.json")))
            self.assertTrue(os.path.isdir(os.path.join(sdir, "01_BV1aa411c7m1_p1_正片1")))
            self.assertTrue(os.path.isdir(os.path.join(sdir, "03_BV1cc411c7m3_p1_花絮1")))

            with open(os.path.join(sdir, "01_BV1aa411c7m1_p1_正片1", "metadata.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            self.assertEqual(meta["season"]["id"], 987654)
            self.assertEqual(meta["season"]["index"], 1)


class TestCliContract(unittest.TestCase):
    def test_version_constant_is_semver(self):
        parts = be.__version__.split(".")
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(p.isdigit() for p in parts))

    def test_asr_model_default(self):
        self.assertEqual(be.SILICONFLOW_ASR_MODEL, "FunAudioLLM/SenseVoiceSmall")


if __name__ == "__main__":
    unittest.main(verbosity=2)
