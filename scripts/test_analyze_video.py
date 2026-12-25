#!/usr/bin/env python3
from __future__ import annotations

import json
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import analyze_video as a
from url_safety import PublicOnlySession, UnsafeUrlError, ensure_public_http_url


def valid_result() -> dict:
    return {
        "schema_version": "1.0",
        "video": {"title": "demo", "duration_ms": 1000, "width": 720, "height": 1280},
        "evidence": [{"id": "ev1", "kind": "visual", "start_ms": 0, "end_ms": 1000, "text": "demo"}],
        "timeline": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "summary": "demo", "purpose": "demo", "evidence_refs": ["ev1"]}],
        "shots": [{"start_ms": 0, "end_ms": 1000, "visual": "demo", "speech_or_subtitle": "", "purpose": "demo", "evidence_refs": ["ev1"]}],
        "opening": {"text": "demo", "evidence_refs": ["ev1"]},
        "claims": [{"text": "demo", "evidence_refs": ["ev1"]}],
        "reusable_patterns": [{"text": "demo", "boundary": "demo", "evidence_refs": ["ev1"]}],
        "uncertainties": [],
    }


class AnalyzeVideoTests(unittest.TestCase):
    def test_parses_fenced_json_and_checks_refs(self) -> None:
        parsed = a.parse_json_result("```json\n" + json.dumps(valid_result()) + "\n```")
        self.assertEqual(parsed["schema_version"], "1.0")
        broken = valid_result()
        broken["claims"][0]["evidence_refs"] = ["missing"]
        with self.assertRaises(ValueError):
            a.parse_json_result(json.dumps(broken))

    def test_json_schema_rejects_incomplete_nested_objects(self) -> None:
        broken = valid_result()
        del broken["video"]["width"]
        with self.assertRaises(ValueError):
            a.parse_json_result(json.dumps(broken))

    def test_local_media_is_validated_and_copied(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "video.mp4"
            source.write_bytes(b"video")
            out = Path(temp) / "output"
            with mock.patch.object(a, "ffprobe_duration", return_value=1.0), mock.patch.object(a, "ffprobe_resolution", return_value=(720, 1280)):
                retained = a.retained_media(str(source), {}, out)
            self.assertEqual(retained, out / "retained-media" / "source.mp4")
            self.assertEqual(retained.read_bytes(), b"video")

    def test_local_media_over_200_mib_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "video.mp4"
            with source.open("wb") as stream:
                stream.truncate(a.MAX_RETAINED_BYTES + 1)
            with self.assertRaises(ValueError):
                a.retained_media(str(source), {}, Path(temp) / "output")

    def test_json_mode_uses_builtin_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"

            def run(command, **_kwargs):
                self.assertIn(a.JSON_PROMPT, command)
                summary = out / "analysis" / "summary.json"
                summary.parent.mkdir(parents=True)
                summary.write_text(json.dumps({"ok": True, "content": json.dumps(valid_result())}), encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(a.subprocess, "run", side_effect=run), redirect_stdout(io.StringIO()):
                self.assertEqual(a.main(["demo.mp4", "--out-dir", str(out), "--output-format", "json"]), 0)

    def test_failed_helper_does_not_echo_stderr(self) -> None:
        secret = "https://v.douyin.com/demo?secret=private"
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(
            a.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr=secret)
        ), redirect_stderr(io.StringIO()) as error:
            self.assertEqual(a.main(["demo.mp4", "--out-dir", temp]), 1)
        self.assertNotIn(secret, error.getvalue())

    def test_public_url_guard_blocks_private_network(self) -> None:
        with mock.patch("url_safety.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(UnsafeUrlError):
                ensure_public_http_url("https://example.com/video.mp4")

    def test_redirect_request_is_checked_before_send(self) -> None:
        session = PublicOnlySession()
        self.assertEqual(session.max_redirects, 5)
        request = mock.Mock(url="http://127.0.0.1/private")
        with self.assertRaises(UnsafeUrlError):
            session.send(request)


if __name__ == "__main__":
    unittest.main()
