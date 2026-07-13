#!/usr/bin/env python3
"""SiliconFlow ASR + local keyframe fallback for already-downloaded videos."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

DEFAULT_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"
DEFAULT_ASR_URL = "https://api.siliconflow.cn/v1/audio/transcriptions"


def prepare_private_out_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def run(cmd: list[str], timeout: int | None = None) -> str:
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{p.stderr[-1500:]}")
    return p.stdout


def ffprobe_duration(path: Path) -> float | None:
    try:
        out = run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path)
        ], timeout=30).strip()
        return round(float(out), 3)
    except Exception:
        return None


def ffprobe_resolution(path: Path) -> list[int] | None:
    try:
        out = run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)
        ], timeout=30).strip()
        if "x" in out:
            w, h = out.split("x", 1)
            return [int(w), int(h)]
    except Exception:
        return None
    return None


def extract_audio(video: Path, audio: Path, timeout: int) -> None:
    audio.parent.mkdir(parents=True, exist_ok=True)
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(audio)
    ], timeout=timeout)


def transcribe(audio: Path, api_key: str, model: str, endpoint: str, timeout: int) -> tuple[dict[str, Any], dict[str, Any]]:
    t0 = time.time()
    with audio.open("rb") as fh:
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (audio.name, fh, "audio/wav")},
            data={"model": model},
            timeout=timeout,
        )
    try:
        obj = resp.json()
    except Exception:
        obj = {"raw": resp.text[:3000]}
    metrics = {
        "provider": "SiliconFlow",
        "model": model,
        "http": resp.status_code,
        "elapsed_sec": round(time.time() - t0, 3),
        "response_bytes": len(resp.content),
    }
    return obj, metrics


def extract_frames(video: Path, frames_dir: Path, interval_sec: float, width: int, timeout: int) -> list[Path]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    for old in frames_dir.glob("frame_*.jpg"):
        old.unlink()
    fps = 1.0 / interval_sec if interval_sec > 0 else 1.0 / 5.0
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video),
        "-vf", f"fps={fps},scale={width}:-1",
        "-q:v", "3",
        str(frames_dir / "frame_%03d.jpg"),
    ], timeout=timeout)
    return sorted(frames_dir.glob("frame_*.jpg"))


def make_contact_sheet(frames: list[Path], out_path: Path, columns: int = 4) -> Path | None:
    if not frames:
        return None
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    images = [Image.open(p).convert("RGB") for p in frames]
    w = max(img.width for img in images)
    h = max(img.height for img in images)
    label_h = 24
    rows = (len(images) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * w, rows * (h + label_h)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (path, img) in enumerate(zip(frames, images)):
        x = (i % columns) * w
        y = (i // columns) * (h + label_h)
        sheet.paste(img, (x, y))
        draw.text((x + 6, y + h + 4), path.stem, fill=(0, 0, 0))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=88)
    for img in images:
        img.close()
    return out_path


def blocked(reason: str, out_dir: Path, source: str, message: str) -> int:
    prepare_private_out_dir(out_dir)
    summary = {
        "ok": False,
        "blocked": True,
        "mode": "siliconflow_asr_keyframes",
        "reason": reason,
        "source_video": source,
        "message": message,
    }
    write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Local video fallback: SiliconFlow ASR plus keyframes")
    ap.add_argument("video", help="local video file path")
    ap.add_argument("--out-dir", default="/tmp/douyin-asr-keyframes")
    ap.add_argument("--asr-model", default=DEFAULT_ASR_MODEL)
    ap.add_argument("--asr-endpoint", default=DEFAULT_ASR_URL)
    ap.add_argument("--audio-timeout", type=int, default=600)
    ap.add_argument("--asr-timeout", type=int, default=300)
    ap.add_argument("--frame-timeout", type=int, default=600)
    ap.add_argument("--frame-interval-sec", type=float, default=5.0)
    ap.add_argument("--frame-width", type=int, default=360)
    ap.add_argument("--skip-frames", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    video = Path(args.video).expanduser().resolve()
    if not video.exists() or not video.is_file():
        return blocked("local_file_required", out_dir, str(video), "ASR fallback requires an existing local video file.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return blocked("missing_ffmpeg", out_dir, str(video), "ffmpeg and ffprobe are required for audio extraction and keyframes.")
    api_key = os.environ.get("SILI_FLOW_API_KEY")
    if not api_key:
        return blocked("missing_sili_flow_api_key", out_dir, str(video), "SILI_FLOW_API_KEY is required and was not found in the current environment.")
    if urlparse(args.asr_endpoint).scheme != "https":
        return blocked("insecure_asr_endpoint", out_dir, str(video), "ASR endpoint must use HTTPS because it receives SILI_FLOW_API_KEY.")

    prepare_private_out_dir(out_dir)
    audio_path = out_dir / "audio.wav"
    transcription_path = out_dir / "transcription.json"
    transcript_path = out_dir / "transcript.txt"
    frames_dir = out_dir / "frames"
    contact_sheet_path = out_dir / "contact_sheet.jpg"

    try:
        extract_audio(video, audio_path, args.audio_timeout)
        transcription, asr_metrics = transcribe(audio_path, api_key, args.asr_model, args.asr_endpoint, args.asr_timeout)
        write_json(transcription_path, transcription)
        text = str(transcription.get("text") or "")
        transcript_path.write_text(text, encoding="utf-8")
        frames: list[Path] = []
        contact_sheet: Path | None = None
        frames_ok = False
        frames_error = None
        if not args.skip_frames:
            try:
                frames = extract_frames(video, frames_dir, args.frame_interval_sec, args.frame_width, args.frame_timeout)
                contact_sheet = make_contact_sheet(frames, contact_sheet_path)
                frames_ok = bool(frames)
            except Exception as e:
                frames_error = f"{type(e).__name__}: {e}"
        ok = 200 <= int(asr_metrics["http"]) < 300 and bool(text)
        summary = {
            "ok": ok,
            "blocked": False,
            "mode": "siliconflow_asr_keyframes",
            "source_video": str(video),
            "source_bytes": video.stat().st_size,
            "duration_sec": ffprobe_duration(video),
            "resolution": ffprobe_resolution(video),
            "audio_path": str(audio_path),
            "transcription_json": str(transcription_path),
            "transcript_txt": str(transcript_path),
            "frames_dir": str(frames_dir) if frames else None,
            "frame_count": len(frames),
            "frames_ok": frames_ok,
            "frames_error": frames_error,
            "contact_sheet": str(contact_sheet) if contact_sheet else None,
            "asr": {**asr_metrics, "text_chars": len(text)},
            "analysis_source_notice": "未走豆包；依据是 SiliconFlow ASR 转写 + 本地关键帧/contact sheet，画面细节只作有限判断。",
            "error": transcription.get("error") if isinstance(transcription, dict) else None,
        }
    except Exception as e:
        summary = {
            "ok": False,
            "blocked": False,
            "mode": "siliconflow_asr_keyframes",
            "source_video": str(video),
            "reason": "fallback_failed",
            "error": f"{type(e).__name__}: {e}",
        }
    write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
