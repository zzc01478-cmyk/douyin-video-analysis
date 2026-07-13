#!/usr/bin/env python3
"""Doubao/Volcano Ark video analysis helper.

Default stable path for local Douyin videos:
1) create a lightweight proxy mp4 when input is larger than threshold;
2) send proxy as base64 data URL to Ark Chat API;
3) record upload/response metrics;
4) emit parsed content and raw response paths.

Secrets are read from environment and never printed.
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from ark_files_responses_video_analyze import _looks_untrusted_video_answer, request_for_disk

DEFAULT_MODEL = os.environ.get("DOUBAO_VIDEO_MODEL", "doubao-seed-2-0-pro-260215")
# This video-understanding chain uses Ark's coding URI, not the standard /api/v3 URI.
DEFAULT_BASE = os.environ.get("DOUBAO_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding/v3").rstrip("/")
ARK_URL = DEFAULT_BASE + "/chat/completions"
CODING_UNSUPPORTED_MODELS = {
    "doubao-seed-2-1-pro-260628",
    "doubao-seed-2-1-turbo-260628",
}

PROMPT = """直接输出最终答案，不要展开思考。
请用中文分析这个短视频，输出：
1. 画面逐段
2. 口播/字幕
3. 前3秒信息
4. 内容结构
5. 关键观点/动作
6. 可复用表达骨架
如果画面不清晰，请明确说明不确定点。"""


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{p.stderr[-1000:]}")
    return p.stdout


def prepare_private_out_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def validate_coding_base() -> None:
    if not DEFAULT_BASE.startswith("https://") or "/api/coding/" not in DEFAULT_BASE:
        print(json.dumps({
            "ok": False,
            "blocked": True,
            "mode": "config_blocked",
            "error": "DOUBAO_BASE_URL must use HTTPS and contain /api/coding/ for the subscription-safe video chat path",
            "endpoint": ARK_URL,
        }, ensure_ascii=False, indent=2))
        sys.exit(2)


def validate_coding_model(model: str) -> None:
    if model not in CODING_UNSUPPORTED_MODELS:
        return
    print(json.dumps({
        "ok": False,
        "blocked": True,
        "mode": "coding_model_blocked",
        "model": model,
        "error": f"{model} is not supported by the Coding Plan chat-completions endpoint.",
        "endpoint": ARK_URL,
        "next_action": "Keep the default doubao-seed-2-0-pro-260215 for Coding Plan, or use ark_files_responses_video_analyze.py with standard Ark /api/v3/responses after activating the model and confirming billing.",
    }, ensure_ascii=False, indent=2))
    sys.exit(2)


def ffprobe_duration(path: Path) -> float:
    out = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ]).strip()
    try:
        return float(out)
    except Exception:
        return 0.0


def make_proxy(src: Path, out_dir: Path, max_mb: float, width: int, crf: int) -> Path:
    size_mb = src.stat().st_size / 1024 / 1024
    if size_mb <= max_mb:
        return src
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{src.stem}_proxy_{width}_crf{crf}.mp4"
    run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-vf", f"scale={width}:-2", "-c:v", "libx264", "-preset", "veryfast",
        "-crf", str(crf), "-c:a", "aac", "-b:a", "32k", str(dst)
    ])
    return dst


def post_json(req: dict, api_key: str, timeout: int, raw_path: Path, keep_request_body: bool = False):
    data = json.dumps(req, ensure_ascii=False).encode("utf-8")
    req_file = raw_path.with_suffix(".request-body.json")
    req_file.write_bytes(data)
    try:
        t0 = time.time()
        cmd = [
            "curl", "--http1.1", "--connect-timeout", "30", "--max-time", str(timeout),
            "-sS", ARK_URL,
            "-H", "Content-Type: application/json",
            "-H", f"Authorization: Bearer {api_key}",
            "--data-binary", f"@{req_file}",
            "-o", str(raw_path),
            "-w", "HTTP:%{http_code}\\nTIME_TOTAL:%{time_total}\\nTIME_STARTTRANSFER:%{time_starttransfer}\\nSIZE_UPLOAD:%{size_upload}\\nSIZE_DOWNLOAD:%{size_download}\\n",
        ]
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        elapsed = time.time() - t0
        body = raw_path.read_bytes() if raw_path.exists() else b""
        http = 0
        metrics = {}
        for line in p.stdout.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                metrics[k] = v
        try:
            http = int(metrics.get("HTTP", "0"))
        except Exception:
            http = 0
        if p.returncode != 0 and not body:
            raw_path.write_text(p.stderr[-1000:], encoding="utf-8")
            body = raw_path.read_bytes()
        return {"ok": p.returncode == 0 and 200 <= http < 300, "http": http, "elapsed": elapsed, "upload_bytes": len(data), "download_bytes": len(body), "body": body, "curl_exit": p.returncode, "metrics": metrics, "stderr": p.stderr[-500:]}
    finally:
        if not keep_request_body:
            req_file.unlink(missing_ok=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--out-dir", default="/tmp/doubao-video-analysis")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--max-mb-direct", type=float, default=2.0, help="Only send original directly when file is <= this size; otherwise create proxy.")
    ap.add_argument("--width", type=int, default=540)
    ap.add_argument("--crf", type=int, default=34)
    ap.add_argument("--fps", type=float, default=1.0)
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--prompt", default=PROMPT)
    ap.add_argument("--save-full-request", action="store_true", help="keep full base64 request files for debugging; default writes only redacted request metadata")
    args = ap.parse_args()

    validate_coding_base()
    validate_coding_model(args.model)

    api_key = os.environ.get("DOUBAO_API_KEY") or os.environ.get("ARK_API_KEY")
    if not api_key:
        print(json.dumps({"ok": False, "error": "missing DOUBAO_API_KEY/ARK_API_KEY"}, ensure_ascii=False))
        sys.exit(2)

    src = Path(args.video)
    out_dir = Path(args.out_dir)
    prepare_private_out_dir(out_dir)
    proxy = make_proxy(src, out_dir, args.max_mb_direct, args.width, args.crf)
    b64 = base64.b64encode(proxy.read_bytes()).decode("ascii")
    req = {
        "model": args.model,
        "messages": [{"role": "user", "content": [
            {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + b64, "fps": args.fps}},
            {"type": "text", "text": args.prompt},
        ]}],
        "thinking": {"type": "disabled"},
        "max_completion_tokens": 1600,
        "stream": False,
    }
    req_path = out_dir / "request.json"
    raw_path = out_dir / "response.json"
    req_path.write_text(json.dumps(request_for_disk(req, save_full=args.save_full_request), ensure_ascii=False, indent=2), encoding="utf-8")
    result = post_json(req, api_key, args.timeout, raw_path, keep_request_body=args.save_full_request)
    summary = {
        "ok": result["ok"],
        "http": result["http"],
        "elapsed_sec": round(result["elapsed"], 3),
        "source": str(src),
        "source_bytes": src.stat().st_size,
        "sent_video": str(proxy),
        "sent_video_bytes": proxy.stat().st_size,
        "request_bytes": result["upload_bytes"],
        "download_bytes": result["download_bytes"],
        "curl_exit": result.get("curl_exit"),
        "curl_metrics": result.get("metrics"),
        "duration_sec": round(ffprobe_duration(src), 3),
        "request_path": str(req_path),
        "response_path": str(raw_path),
    }
    try:
        obj = json.loads(result["body"].decode("utf-8"))
        summary["usage"] = obj.get("usage")
        content = obj.get("choices", [{}])[0].get("message", {}).get("content", "")
        finish_reason = obj.get("choices", [{}])[0].get("finish_reason")
        content_untrusted = _looks_untrusted_video_answer(content)
        summary["ok"] = result["ok"] and bool(content) and not content_untrusted and finish_reason != "length"
        summary["finish_reason"] = finish_reason
        summary["content"] = content
        summary["content_untrusted"] = content_untrusted
        summary["content_truncated"] = finish_reason == "length"
        summary["error"] = obj.get("error")
    except Exception:
        summary["raw_preview"] = result["body"][:300].decode("utf-8", "ignore")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
