#!/usr/bin/env python3
from __future__ import annotations

import importlib
import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock


class DoubaoEndpointGuardTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX directory modes are not portable to Windows")
    def test_helper_output_directories_are_private(self) -> None:
        import doubao_video_analyze as local
        import douyin_url_doubao_analyze as remote
        with tempfile.TemporaryDirectory() as td:
            local_out = Path(td) / "local"
            remote_out = Path(td) / "remote"
            local.prepare_private_out_dir(local_out)
            remote._prepare_private_out_dir(remote_out)
            self.assertEqual(stat.S_IMODE(local_out.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(remote_out.stat().st_mode), 0o700)

    def test_local_base64_script_blocks_standard_ark_base(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/v3"}):
            import doubao_video_analyze as m
            importlib.reload(m)
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    m.validate_coding_base()
            self.assertEqual(cm.exception.code, 2)

    def test_legacy_helpers_block_non_https_api_base(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "http://example.invalid/api/coding/v3"}):
            import doubao_video_analyze as local
            import douyin_url_doubao_analyze as remote
            importlib.reload(local)
            importlib.reload(remote)
            for module in (local, remote):
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        module.validate_coding_base()
                self.assertEqual(cm.exception.code, 2)

    def test_local_base64_script_blocks_seed_2_1_on_coding_plan(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding/v3"}):
            import doubao_video_analyze as m
            importlib.reload(m)
            with redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as cm:
                    m.validate_coding_model("doubao-seed-2-1-pro-260628")
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("coding_model_blocked", out.getvalue())

    def test_douyin_url_script_blocks_standard_ark_base(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/v3"}):
            import douyin_url_doubao_analyze as m
            importlib.reload(m)
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    m.validate_coding_base()
            self.assertEqual(cm.exception.code, 2)

    def test_douyin_url_script_blocks_seed_2_1_on_coding_plan(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding/v3"}):
            import douyin_url_doubao_analyze as m
            importlib.reload(m)
            with redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as cm:
                    m.validate_coding_model("doubao-seed-2-1-pro-260628")
            self.assertEqual(cm.exception.code, 2)
            self.assertIn("coding_model_blocked", out.getvalue())

    def test_douyin_url_script_blocks_large_video_before_api_call(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding/v3"}):
            import douyin_url_doubao_analyze as m
            importlib.reload(m)
            resolved = {
                "item": {"video": {"duration": 1000}, "author": {}, "statistics": {}},
                "aweme_id": "123",
                "share_page": "https://www.iesdouyin.com/share/video/123/",
                "aweme_play_url": "https://aweme.snssdk.com/aweme/v1/play/?video_id=x",
                "final_cdn_url": "https://example.com/video.mp4",
                "content_length": 51 * 1024 * 1024,
            }
            with tempfile.TemporaryDirectory() as td:
                with mock.patch.object(m, "resolve_douyin", return_value=resolved), \
                        mock.patch.object(m, "call_doubao") as call, \
                        mock.patch.object(m.sys, "argv", ["prog", "https://v.douyin.com/x/", "--out-dir", td]), \
                        redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        m.main()
                summary = Path(td) / "summary.json"
                self.assertTrue(summary.exists())
        self.assertEqual(cm.exception.code, 1)
        call.assert_not_called()

    def test_douyin_url_fake_success_is_not_ok(self) -> None:
        with mock.patch.dict(os.environ, {"DOUBAO_BASE_URL": "https://ark.cn-beijing.volces.com/api/coding/v3", "DOUBAO_API_KEY": "test-key"}):
            import douyin_url_doubao_analyze as m
            importlib.reload(m)
            resolved = {
                "item": {"video": {"duration": 1000}, "author": {}, "statistics": {}},
                "aweme_id": "123",
                "share_page": "https://www.iesdouyin.com/share/video/123/",
                "aweme_play_url": "https://aweme.snssdk.com/aweme/v1/play/?video_id=x",
                "final_cdn_url": "https://example.com/video.mp4",
                "content_length": 1024,
            }
            response = {"choices": [{"message": {"content": "无法查看视频，请提供视频内容"}, "finish_reason": "stop"}]}
            with tempfile.TemporaryDirectory() as td:
                with mock.patch.object(m, "resolve_douyin", return_value=resolved), \
                        mock.patch.object(m, "call_doubao", return_value=({}, response, {"http": 200, "elapsed_sec": 0.1, "request_bytes": 1, "response_bytes": 1})), \
                        mock.patch.object(m.sys, "argv", ["prog", "https://v.douyin.com/x/", "--out-dir", td]), \
                        redirect_stdout(io.StringIO()):
                    m.main()
                text = (Path(td) / "summary.json").read_text(encoding="utf-8")
        self.assertIn('"ok": false', text)
        self.assertIn('"content_untrusted": true', text)


if __name__ == "__main__":
    unittest.main()
