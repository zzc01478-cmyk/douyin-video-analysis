#!/usr/bin/env python3
from __future__ import annotations

import unittest
from unittest import mock

import douyin_resolver as r


class DouyinResolverTests(unittest.TestCase):
    def test_extract_aweme_id_from_video_url(self) -> None:
        self.assertEqual(
            r.extract_aweme_id("https://example.invalid/video/123456789012345678"),
            "123456789012345678",
        )

    def test_note_url_is_not_video(self) -> None:
        self.assertTrue(r.is_note_url("https://example.invalid/note/123456789012345678"))

    def test_douyinvod_is_not_share_url(self) -> None:
        self.assertFalse(r.is_douyin_share("https://v3-dy-o.zjcdn.com/example/video.mp4"))

    def test_lookalike_domain_is_not_douyin(self) -> None:
        self.assertFalse(r.is_douyin_share("https://notdouyin.com/video/123"))

    def test_candidate_dedup_preserves_no_watermark_first(self) -> None:
        video = {
            "play_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=x"]},
            "download_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=x"]},
        }
        candidates = r.iter_video_url_candidates(video)
        self.assertEqual(candidates[0][0], "play_addr.no_watermark")
        self.assertIn("/play/?", candidates[0][1])
        self.assertEqual(len({url for _, url in candidates}), len(candidates))

    def test_range_probe_uses_total_content_range_size(self) -> None:
        self.assertEqual(
            r.probe_content_length({"content_length": "1", "content_range": "bytes 0-0/7596596"}),
            7596596,
        )

    def test_range_probe_without_content_range_does_not_trust_one_byte_length(self) -> None:
        self.assertIsNone(
            r.probe_content_length({"probe_method": "range_get", "content_length": "1"})
        )

    def test_classify_js_challenge_shell(self) -> None:
        html = '<html><body></body><script>var glb; glb._$jsvmprt=function(){}</script></html>'
        self.assertEqual(r.classify_html_without_router(html), "js_challenge_shell")

    def test_all_failed_candidates_raise_instead_of_returning_unverified_url(self) -> None:
        candidates = [("play_addr.no_watermark", "https://aweme.snssdk.com/aweme/v1/play/?video_id=x")]
        with mock.patch.object(r, "_probe_candidate", return_value={"probe_method": "range_get", "http": 404, "ok": False}):
            with self.assertRaises(r.DouyinResolveError) as cm:
                r.resolve_first_working_video_url(mock.Mock(), candidates, "https://www.douyin.com/", 1)
        self.assertEqual(cm.exception.code, "E_VIDEO_CANDIDATES_UNVERIFIED")
        self.assertTrue(cm.exception.details["browser_current_src_recommended"])
        self.assertIn("unverified_fallback", cm.exception.details)


if __name__ == "__main__":
    unittest.main()
