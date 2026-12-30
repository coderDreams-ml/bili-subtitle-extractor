#!/usr/bin/env python3
"""
web_app.py 单元测试与本地 HTTP 集成测试（零网络、零第三方依赖）。

运行方式：
    python tests/test_web_app.py
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import web_app  # noqa: E402

SAMPLE_FULL_URL = (
    "https://www.bilibili.com/video/BV1xx411c7mD/"
    "?trackid=demo_track_0.router.000&vd_source=00000000000000000000000000000000"
)


class TestParseVideoInput(unittest.TestCase):
    def test_sample_full_tracking_url(self):
        res = web_app.parse_video_input(SAMPLE_FULL_URL)
        self.assertEqual(res["bvid"], "BV1xx411c7mD")
        self.assertEqual(res["input_type"], "url")
        self.assertIsNone(res["page"])
        self.assertEqual(res["canonical_url"], "https://www.bilibili.com/video/BV1xx411c7mD")

    def test_full_url_with_page_param(self):
        url = "https://www.bilibili.com/video/BV1xx411c7mD/?p=3&vd_source=demo"
        res = web_app.parse_video_input(url)
        self.assertEqual(res["bvid"], "BV1xx411c7mD")
        self.assertEqual(res["input_type"], "url")
        self.assertEqual(res["page"], 3)

    def test_plain_bvid(self):
        res = web_app.parse_video_input("  BV1xx411c7mD  ")
        self.assertEqual(res["bvid"], "BV1xx411c7mD")
        self.assertEqual(res["input_type"], "bvid")
        self.assertIsNone(res["page"])

    def test_free_text_containing_bvid(self):
        res = web_app.parse_video_input("推荐看看这个视频 BV1xx411c7mD 很不错")
        self.assertEqual(res["bvid"], "BV1xx411c7mD")
        self.assertEqual(res["input_type"], "text")

    def test_invalid_inputs_raise(self):
        bad_inputs = [
            "",
            "   ",
            "https://www.bilibili.com/",
            "https://b23.tv/abcdefg",
            "BV12345",
            "BV1xx411c7mDExtra",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    web_app.parse_video_input(raw)


class TestOutputSecurityAndHistory(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_selected_dir_token_lifecycle(self):
        for bad in (None, "", "   ", "nonexistent-token"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    web_app.resolve_selected_dir(bad)

        token = web_app.register_selected_dir(self.base)
        self.assertEqual(web_app.resolve_selected_dir(token), self.base.resolve())
        self.assertEqual(web_app.display_folder_name(self.base), self.base.name)

    def test_tk_pick_script_compiles(self):
        compile(web_app._TK_PICK_SCRIPT, "<tk_pick>", "exec")

    def test_safe_resolve_rejects_traversal(self):
        for bad in ("", ".", "..", "../secret", "a/b", "a\\b", ".cache"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    web_app.safe_resolve_output_folder(self.base, bad)

    def test_history_and_read_folder_hides_absolute_path(self):
        folder = self.base / "BV1xx411c7mD_p1_测试"
        folder.mkdir()
        (folder / "subtitle.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
        (folder / "subtitle.txt").write_text("你好", encoding="utf-8")
        (folder / "metadata.json").write_text(
            json.dumps(
                {
                    "bvid": "BV1xx411c7mD",
                    "title": "测试",
                    "author": "UP",
                    "page": 1,
                    "source": "bilibili_subtitle",
                    "output_dir": str(folder),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 隐藏目录应被忽略
        (self.base / ".cache").mkdir()

        items = web_app.list_history(self.base)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["bvid"], "BV1xx411c7mD")

        detail = web_app.read_result_folder(folder)
        self.assertEqual(detail["txt"], "你好")
        self.assertIn("00:00:00,000", detail["srt"])
        self.assertTrue(detail["has_srt"])
        self.assertTrue(detail["has_txt"])
        self.assertNotIn("output_dir", detail)
        self.assertNotIn("output_dir", detail["metadata"])


class TestRunExtractionMocked(unittest.TestCase):
    def test_extract_and_cache_hit_and_missing_folder_refetch(self):
        fake_info = {
            "bvid": "BV1xx411c7mD",
            "aid": 12345,
            "title": "测试视频",
            "author": "测试UP",
            "duration": 60,
            "pages": [{"page": 1, "cid": 999, "part": "第一讲", "duration": 60}],
        }
        fake_subs = [{"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": "//example.com/sub.json"}]
        fake_body = [{"from": 0.0, "to": 2.0, "content": "欢迎收看"}]

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            with (
                mock.patch("web_app.be.fetch_video_info", return_value=fake_info),
                mock.patch("web_app.be.fetch_subtitle_list", return_value=fake_subs),
                mock.patch("web_app.be.download_subtitle_json", return_value=("欢迎收看", fake_body)) as dl_mock,
            ):
                # 首次提取
                res1 = web_app.run_extraction(SAMPLE_FULL_URL, output_dir=out_dir, page=1, use_cache=True)
                self.assertEqual(len(res1["results"]), 1)
                self.assertFalse(res1["results"][0]["cached"])
                self.assertEqual(res1["results"][0]["txt"], "欢迎收看")
                self.assertNotIn("output_root", res1)
                self.assertNotIn("output_dir", res1["results"][0])
                self.assertEqual(dl_mock.call_count, 1)

                # 第二次命中缓存，不应再次下载字幕
                res2 = web_app.run_extraction("BV1xx411c7mD", output_dir=out_dir, page=1, use_cache=True)
                self.assertTrue(res2["results"][0]["cached"])
                self.assertEqual(res2["results"][0]["txt"], "欢迎收看")
                self.assertEqual(dl_mock.call_count, 1)

                # 删除已落盘目录后，缓存应自动失效并重新提取
                folder = out_dir / res1["results"][0]["folder_name"]
                for f in folder.iterdir():
                    f.unlink()
                folder.rmdir()

                res3 = web_app.run_extraction("BV1xx411c7mD", output_dir=out_dir, page=1, use_cache=True)
                self.assertFalse(res3["results"][0]["cached"])
                self.assertEqual(dl_mock.call_count, 2)

    def test_no_subtitle_without_asr_key_raises_value_error(self):
        fake_info = {
            "bvid": "BV1xx411c7mD",
            "aid": 1,
            "title": "无字幕视频",
            "author": "UP",
            "duration": 10,
            "pages": [{"page": 1, "cid": 111, "part": "P1", "duration": 10}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("web_app.be.fetch_video_info", return_value=fake_info),
                mock.patch("web_app.be.fetch_subtitle_list", return_value=[]),
            ):
                with self.assertRaises(ValueError):
                    web_app.run_extraction("BV1xx411c7mD", output_dir=Path(tmp), page=1, asr_key="")


class TestHttpServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp.name)
        folder = self.out_dir / "BV1xx411c7mD_p1_Demo"
        folder.mkdir()
        (folder / "subtitle.txt").write_text("测试文本", encoding="utf-8")
        (folder / "subtitle.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n测试文本\n", encoding="utf-8")
        (folder / "metadata.json").write_text(
            json.dumps({"bvid": "BV1xx411c7mD", "title": "Demo", "author": "UP", "page": 1, "source": "bilibili_subtitle"}),
            encoding="utf-8",
        )

        self.server = web_app.create_server(host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.folder_token = web_app.register_selected_dir(self.out_dir)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _request(self, method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_static_assets(self):
        for path, ctype in [("/", "text/html"), ("/styles.css", "text/css"), ("/app.js", "application/javascript")]:
            status, headers, body = self._request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(ctype, headers.get("Content-Type", ""))
            self.assertTrue(len(body) > 0)

        # 防止静态路径穿越
        status, _, _ = self._request("GET", "/../bili_subtitle_extractor.py")
        self.assertEqual(status, 404)

    def test_config_endpoint_hides_paths_and_secrets(self):
        status, _, body = self._request("GET", "/api/config")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertIn("version", data)
        self.assertIn("ytdlp_available", data)
        self.assertNotIn("default_output_dir", data)
        self.assertNotIn("SILICONFLOW_API_KEY", data)

    def test_extract_bvid_endpoint(self):
        status, _, body = self._request("POST", "/api/extract-bvid", {"input": SAMPLE_FULL_URL})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["bvid"], "BV1xx411c7mD")
        self.assertEqual(data["input_type"], "url")

        status, _, body = self._request("POST", "/api/extract-bvid", {"input": "invalid-input"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

    def test_select_folder_endpoint(self):
        with mock.patch("web_app.pick_output_folder", return_value=self.out_dir):
            status, _, body = self._request("POST", "/api/select-folder", {})
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertTrue(data["ok"])
            self.assertFalse(data["cancelled"])
            self.assertEqual(data["folder_name"], self.out_dir.name)
            self.assertTrue(data["folder_token"])
            self.assertNotIn(str(self.out_dir), body.decode("utf-8"))

        with mock.patch("web_app.pick_output_folder", return_value=None):
            status, _, body = self._request("POST", "/api/select-folder", {})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["cancelled"])

        with mock.patch("web_app.pick_output_folder", side_effect=RuntimeError("FOLDER_PICKER_BUSY")):
            status, _, body = self._request("POST", "/api/select-folder", {})
            self.assertEqual(status, 409)
            self.assertFalse(json.loads(body)["ok"])

        with mock.patch("web_app.pick_output_folder", side_effect=RuntimeError("picker failed")):
            status, _, body = self._request("POST", "/api/select-folder", {})
            self.assertEqual(status, 500)
            self.assertFalse(json.loads(body)["ok"])

    def test_extract_requires_folder_token_and_valid_input(self):
        status, _, body = self._request("POST", "/api/extract", {"input": "BV1xx411c7mD"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

        status, _, body = self._request("POST", "/api/extract", {"input": "BV1xx411c7mD", "folder_token": "bad-token"})
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

        status, _, body = self._request(
            "POST", "/api/extract", {"input": "no-bv-here", "folder_token": self.folder_token}
        )
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

    def test_history_and_download_require_folder_token(self):
        status, _, _ = self._request("GET", "/api/history")
        self.assertEqual(status, 400)

        tok_q = urllib.parse.quote(self.folder_token)
        status, _, body = self._request("GET", f"/api/history?folder_token={tok_q}")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertNotIn("output_root", payload)
        items = payload["items"]
        self.assertEqual(len(items), 1)
        folder = urllib.parse.quote(items[0]["folder_name"])

        status, _, _ = self._request("GET", f"/api/history/item?folder={folder}")
        self.assertEqual(status, 400)

        status, _, _ = self._request("GET", f"/api/download?folder={folder}&file=subtitle.txt")
        self.assertEqual(status, 400)

        status, headers, body = self._request(
            "GET", f"/api/download?folder_token={tok_q}&folder={folder}&file=subtitle.txt"
        )
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        self.assertEqual(body.decode("utf-8"), "测试文本")

        status, _, _ = self._request(
            "GET", f"/api/download?folder_token={tok_q}&folder={folder}&file=secret.env"
        )
        self.assertEqual(status, 400)

        status, _, _ = self._request(
            "GET", f"/api/download?folder_token={tok_q}&folder=..&file=subtitle.txt"
        )
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
