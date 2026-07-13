#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import asr_keyframes_fallback as f


class AsrKeyframesFallbackTests(unittest.TestCase):
    def test_missing_key_blocks_before_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / "v.mp4"
            video.write_bytes(b"fake")
            out = Path(td) / "out"
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(f.shutil, "which", return_value="/usr/bin/tool"), \
                    mock.patch.object(f.requests, "post") as post, \
                    mock.patch.object(f, "Path", wraps=Path), \
                    mock.patch("sys.argv", ["prog", str(video), "--out-dir", str(out)]), \
                    redirect_stdout(io.StringIO()):
                code = f.main()
            self.assertEqual(code, 1)
            post.assert_not_called()
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["reason"], "missing_sili_flow_api_key")
            self.assertNotIn("fake-key", json.dumps(summary))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)

    def test_success_writes_transcript_and_summary_without_secret(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / "v.mp4"
            video.write_bytes(b"fake")
            out = Path(td) / "out"
            response = mock.Mock()
            response.status_code = 200
            response.content = b'{"text":"hello transcript"}'
            response.json.return_value = {"text": "hello transcript"}
            def fake_extract_audio(_video: Path, audio: Path, _timeout: int) -> None:
                audio.parent.mkdir(parents=True, exist_ok=True)
                audio.write_bytes(b"wav")
            with mock.patch.dict(os.environ, {"SILI_FLOW_API_KEY": "fake-key"}), \
                    mock.patch.object(f.shutil, "which", return_value="/usr/bin/tool"), \
                    mock.patch.object(f, "extract_audio", side_effect=fake_extract_audio), \
                    mock.patch.object(f, "ffprobe_duration", return_value=1.23), \
                    mock.patch.object(f, "ffprobe_resolution", return_value=[320, 240]), \
                    mock.patch.object(f.requests, "post", return_value=response), \
                    mock.patch("sys.argv", ["prog", str(video), "--out-dir", str(out), "--skip-frames"]), \
                    redirect_stdout(io.StringIO()):
                code = f.main()
            self.assertEqual(code, 0)
            self.assertEqual((out / "transcript.txt").read_text(encoding="utf-8"), "hello transcript")
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["asr"]["http"], 200)
            self.assertNotIn("fake-key", json.dumps(summary))

    def test_non_https_asr_endpoint_blocks_before_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            video = Path(td) / "v.mp4"
            video.write_bytes(b"fake")
            out = Path(td) / "out"
            with mock.patch.dict(os.environ, {"SILI_FLOW_API_KEY": "fake-key"}), \
                    mock.patch.object(f.shutil, "which", return_value="/usr/bin/tool"), \
                    mock.patch.object(f.requests, "post") as post, \
                    mock.patch("sys.argv", ["prog", str(video), "--out-dir", str(out), "--asr-endpoint", "http://example.invalid/asr"]), \
                    redirect_stdout(io.StringIO()):
                code = f.main()
            self.assertEqual(code, 1)
            post.assert_not_called()
            summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["reason"], "insecure_asr_endpoint")


if __name__ == "__main__":
    unittest.main()
