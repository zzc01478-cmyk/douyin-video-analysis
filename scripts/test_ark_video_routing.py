#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ark_files_responses_video_analyze as a


def args(**overrides):
    base = {
        "ark_base": "https://ark.cn-beijing.volces.com/api/v3",
        "chat_base": "https://ark.cn-beijing.volces.com/api/coding/v3",
        "small_url_api": "chat",
        "billing_profile": "subscription",
        "allow_files_api": False,
        "max_url_mib": 50.0,
        "max_local_chat_mib": 2.0,
        "max_chat_request_mib": 32.0,
        "max_files_mib": 512.0,
        "force_files": False,
        "prefer_files": False,
        "prefer_local_chat": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


class ArkVideoRoutingTests(unittest.TestCase):
    def test_chat_endpoint_keeps_coding_base(self) -> None:
        self.assertEqual(
            a._endpoint("https://ark.cn-beijing.volces.com/api/coding/v3", "/chat/completions"),
            "https://ark.cn-beijing.volces.com/api/coding/v3/chat/completions",
        )
        self.assertEqual(a._base_kind("https://ark.cn-beijing.volces.com/api/coding/v3"), "coding")

    def test_subscription_blocks_standard_chat_base(self) -> None:
        errors = a.config_errors(args(chat_base="https://ark.cn-beijing.volces.com/api/v3"))
        self.assertTrue(any("--chat-base" in error for error in errors))

    def test_non_https_api_bases_are_blocked(self) -> None:
        errors = a.config_errors(args(
            chat_base="http://ark.cn-beijing.volces.com/api/coding/v3",
            ark_base="http://ark.cn-beijing.volces.com/api/v3",
        ))
        self.assertTrue(any("--chat-base is not HTTPS" in error for error in errors))
        self.assertTrue(any("--ark-base is not HTTPS" in error for error in errors))

    def test_seed_2_1_is_blocked_on_coding_plan_chat(self) -> None:
        errors = a.config_errors(args(model="doubao-seed-2-1-pro-260628"))
        self.assertTrue(any("not supported by /api/coding" in error for error in errors))

    def test_seed_2_1_allowed_for_explicit_standard_responses_candidate(self) -> None:
        errors = a.config_errors(args(
            model="doubao-seed-2-1-pro-260628",
            small_url_api="responses",
            billing_profile="ark",
            allow_files_api=True,
        ))
        self.assertFalse(any("not supported by /api/coding" in error for error in errors))

    def test_files_api_requires_standard_ark_base_when_allowed(self) -> None:
        errors = a.config_errors(args(allow_files_api=True, ark_base="https://ark.cn-beijing.volces.com/api/coding/v3"))
        self.assertTrue(any("--ark-base" in error for error in errors))

    def test_files_routes_require_explicit_allow(self) -> None:
        self.assertTrue(any("requires --allow-files-api" in error for error in a.config_errors(args(force_files=True))))
        self.assertTrue(any("requires --allow-files-api" in error for error in a.config_errors(args(prefer_files=True))))
        self.assertTrue(any("requires --allow-files-api" in error for error in a.config_errors(args(small_url_api="responses"))))

    def test_small_url_defaults_to_video_url_chat(self) -> None:
        plan = a.build_plan(args(), {"kind": "url", "content_length": 49 * a.MI_B})
        self.assertEqual(plan["selected_mode"], "video_url_chat")
        self.assertFalse(plan["requires_files_api"])
        self.assertFalse(plan["will_block_without_allow_files_api"])

    def test_large_url_blocks_files_without_explicit_allow(self) -> None:
        plan = a.build_plan(args(), {"kind": "url", "content_length": 51 * a.MI_B})
        self.assertEqual(plan["selected_mode"], "download_then_files_api_responses")
        self.assertTrue(plan["requires_files_api"])
        self.assertTrue(plan["will_block_without_allow_files_api"])

    def test_unknown_url_size_is_blocked_plan(self) -> None:
        plan = a.build_plan(args(), {"kind": "url", "content_length": None})
        self.assertEqual(plan["selected_mode"], "blocked_unknown_remote_size")
        self.assertFalse(plan["requires_files_api"])

    def test_small_local_file_uses_base64_chat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "small.mp4"
            path.write_bytes(b"0" * 1024)
            plan = a.build_plan(args(), {"kind": "local", "content_length": path.stat().st_size}, path)
        self.assertEqual(plan["selected_mode"], "local_base64_chat")
        self.assertFalse(plan["requires_files_api"])

    def test_large_local_file_blocks_files_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "large.mp4"
            with path.open("wb") as f:
                f.truncate(3 * a.MI_B)
            plan = a.build_plan(args(), {"kind": "local", "content_length": path.stat().st_size}, path)
        self.assertEqual(plan["selected_mode"], "files_api_responses")
        self.assertTrue(plan["requires_files_api"])
        self.assertTrue(plan["will_block_without_allow_files_api"])

    def test_force_files_overrides_small_local_chat_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "small.mp4"
            path.write_bytes(b"0" * 1024)
            plan = a.build_plan(args(force_files=True), {"kind": "local", "content_length": path.stat().st_size}, path)
        self.assertEqual(plan["selected_mode"], "files_api_responses")
        self.assertTrue(plan["will_block_without_allow_files_api"])

    @unittest.skipIf(os.name == "nt", "POSIX directory modes are not portable to Windows")
    def test_output_directory_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "out"
            a._prepare_private_out_dir(path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_responses_small_url_is_marked_files_sensitive(self) -> None:
        plan = a.build_plan(args(small_url_api="responses"), {"kind": "url", "content_length": 1 * a.MI_B})
        self.assertEqual(plan["selected_mode"], "video_url_responses")
        self.assertTrue(plan["requires_files_api"])
        self.assertTrue(plan["will_block_without_allow_files_api"])

    def test_fake_video_answer_is_untrusted(self) -> None:
        self.assertTrue(a._looks_untrusted_video_answer("无法查看视频，请提供视频内容"))

    def test_files_api_fake_success_is_not_ok(self) -> None:
        ns = args()
        ns.fps = 0.3
        ns.upload_timeout = 1
        ns.process_timeout = 1
        ns.poll_interval = 0.1
        ns.response_timeout = 1
        ns.prompt = "分析"
        ns.model = "doubao"
        path = Path(tempfile.gettempdir()) / "fake-video.mp4"
        path.write_bytes(b"fake")
        try:
            with mock.patch.object(a, "upload_file", return_value=({"id": "file-1"}, {"http": 200})), \
                    mock.patch.object(a, "wait_file_active", return_value={"status": "active"}), \
                    mock.patch.object(a, "call_responses_file", return_value=({}, {"output_text": "无法查看视频"}, {"http": 200})):
                result = a.analyze_via_files(path, ns, "key")
        finally:
            path.unlink(missing_ok=True)
        self.assertFalse(result["ok"])
        self.assertTrue(result["content_untrusted"])

    def test_request_for_disk_redacts_base64_data_url(self) -> None:
        req = a.build_chat_video_url_request("data:video/mp4;base64,QUJD", "分析", "doubao", 0.3)
        redacted = a.request_for_disk(req)
        video = redacted["messages"][0]["content"][0]["video_url"]
        self.assertEqual(video["url"], "data:video/mp4;base64,<redacted>")
        self.assertTrue(video["data_url_redacted"])
        self.assertEqual(video["base64_chars"], 4)

    def test_load_resolved_json_reprobes_and_keeps_cached_length(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "resolved.json"
            path.write_text('{"aweme_id":"123","final_cdn_url":"https://example.com/v.mp4","content_length":123}', encoding="utf-8")
            with mock.patch.object(a, "content_length", return_value=49 * a.MI_B) as probe:
                source, url, n, referer = a.load_resolved_json(path, 3)
        self.assertEqual(url, "https://example.com/v.mp4")
        self.assertEqual(n, 49 * a.MI_B)
        self.assertEqual(source["cached_content_length"], 123)
        self.assertEqual(source["content_length"], 49 * a.MI_B)
        self.assertTrue(source["reused_resolved_json"])
        self.assertEqual(source["kind"], "douyin")
        self.assertEqual(referer, "https://www.douyin.com/")
        probe.assert_called_once()

    def test_resolved_json_probe_failure_blocks_unknown_size_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "resolved.json"
            path.write_text('{"aweme_id":"123","final_cdn_url":"https://example.com/v.mp4","content_length":123}', encoding="utf-8")
            with mock.patch.object(a, "content_length", return_value=None):
                source, _, _, _ = a.load_resolved_json(path, 3)
        plan = a.build_plan(args(), source)
        self.assertEqual(plan["selected_mode"], "blocked_unknown_remote_size")

    def test_resolved_json_large_fresh_size_still_blocks_files_without_allow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "resolved.json"
            path.write_text('{"aweme_id":"123","final_cdn_url":"https://example.com/v.mp4","content_length":123}', encoding="utf-8")
            with mock.patch.object(a, "content_length", return_value=51 * a.MI_B):
                source, _, _, _ = a.load_resolved_json(path, 3)
        plan = a.build_plan(args(), source)
        self.assertTrue(plan["requires_files_api"])
        self.assertTrue(plan["will_block_without_allow_files_api"])

    def test_resolved_json_prefers_saved_share_page_referer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "resolved.json"
            path.write_text(
                '{"aweme_id":"123","share_page":"https://v.douyin.com/abc/",'
                '"final_cdn_url":"https://example.com/v.mp4"}',
                encoding="utf-8",
            )
            with mock.patch.object(a, "content_length", return_value=1) as probe:
                _, _, _, referer = a.load_resolved_json(path, 3)
        self.assertEqual(referer, "https://v.douyin.com/abc/")
        probe.assert_called_once_with("https://example.com/v.mp4", 3, "https://v.douyin.com/abc/")


if __name__ == "__main__":
    unittest.main()
