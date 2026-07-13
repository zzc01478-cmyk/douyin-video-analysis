#!/usr/bin/env python3
"""Analyze a Douyin share/video URL with Doubao video understanding.

Stable path discovered in production:
1. Resolve v.douyin.com to iesdouyin share page.
2. Parse window._ROUTER_DATA for metadata and aweme play URL.
3. Locally follow the aweme.snssdk.com play URL redirect to the final douyinvod CDN URL.
4. Send the final CDN URL to Doubao/Volcano Ark chat-completions.

This avoids large base64 uploads, which can stall before the request body is fully uploaded.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests

from douyin_resolver import DouyinResolveError, resolve_douyin
from ark_files_responses_video_analyze import MI_B, _looks_untrusted_video_answer

DEFAULT_MODEL = os.environ.get("DOUBAO_VIDEO_MODEL", "doubao-seed-2-0-pro-260215")
DEFAULT_BASE = os.environ.get("DOUBAO_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding/v3").rstrip("/")
ARK_URL = DEFAULT_BASE + "/chat/completions"
CODING_UNSUPPORTED_MODELS = {
    "doubao-seed-2-1-pro-260628",
    "doubao-seed-2-1-turbo-260628",
}

PROMPT = """直接输出最终答案，不要展开思考过程。请用中文分析这条抖音视频：
1. 原视频在讲什么
2. 画面/口播/字幕核心
3. 前3秒钩子
4. 内容结构
5. 最值钱的部分
6. 可复用 SOP 或迁移建议
如果有不确定内容，请明确标注。"""


def _prepare_private_out_dir(path: Path) -> None:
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
            "error": "DOUBAO_BASE_URL must use HTTPS and contain /api/coding/ for the subscription-safe Douyin video_url path",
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


def call_doubao(video_url: str, prompt: str, api_key: str, model: str, timeout: int, fps: float | None, max_completion_tokens: int) -> tuple[dict[str, Any], dict[str, Any], float]:
    content: list[dict[str, Any]] = [{"type": "video_url", "video_url": {"url": video_url}}]
    if fps is not None:
        content[0]["video_url"]["fps"] = fps
    content.append({"type": "text", "text": prompt})
    req = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "thinking": {"type": "disabled"},
        "max_completion_tokens": max_completion_tokens,
        "stream": False,
    }
    t0 = time.time()
    resp = requests.post(
        ARK_URL,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        data=json.dumps(req, ensure_ascii=False).encode("utf-8"),
        timeout=timeout,
    )
    elapsed = time.time() - t0
    try:
        obj = resp.json()
    except Exception:
        obj = {"raw": resp.text[:2000]}
    metrics = {
        "http": resp.status_code,
        "elapsed_sec": round(elapsed, 3),
        "request_bytes": len(json.dumps(req, ensure_ascii=False).encode("utf-8")),
        "response_bytes": len(resp.content),
    }
    return req, obj, metrics


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", help="Douyin share URL or video URL")
    ap.add_argument("--out-dir", default="/tmp/douyin-url-doubao-analysis")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--connect-timeout", type=int, default=30)
    ap.add_argument("--fps", type=float, default=0.5, help="Frames per second hint for Doubao URL reading; set <=0 to omit")
    ap.add_argument("--max-url-mib", type=float, default=50.0, help="block direct video_url calls when resolved Content-Length is larger than this")
    ap.add_argument("--max-completion-tokens", type=int, default=1800, help="completion budget for Doubao URL reading")
    ap.add_argument("--prompt", default=PROMPT)
    ap.add_argument("--resolve-only", action="store_true", help="only resolve Douyin metadata and write resolved.json")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    _prepare_private_out_dir(out_dir)

    try:
        resolved = resolve_douyin(args.url, args.connect_timeout)
    except DouyinResolveError as e:
        (out_dir / "diagnostics.json").write_text(json.dumps(e.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": False, "error": e.to_dict()}, ensure_ascii=False))
        sys.exit(1)

    (out_dir / "meta.json").write_text(json.dumps(resolved["item"], ensure_ascii=False, indent=2), encoding="utf-8")
    safe_resolved = {k: v for k, v in resolved.items() if k != "item"}
    (out_dir / "resolved.json").write_text(json.dumps(safe_resolved, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.resolve_only:
        print(json.dumps({"ok": True, "source": safe_resolved}, ensure_ascii=False, indent=2))
        return

    validate_coding_base()
    validate_coding_model(args.model)
    content_length = resolved.get("content_length")
    if content_length is None:
        summary = {
            "ok": False,
            "blocked": True,
            "mode": "unknown_remote_size_blocked",
            "error": "resolved Content-Length is unknown; use ark_files_responses_video_analyze.py --dry-run-plan or provide a local file",
            "paths": {"resolved": str(out_dir / "resolved.json")},
        }
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        sys.exit(1)
    if content_length > args.max_url_mib * MI_B:
        summary = {
            "ok": False,
            "blocked": True,
            "mode": "remote_video_exceeds_video_url_limit",
            "content_length": content_length,
            "max_url_mib": args.max_url_mib,
            "error": "resolved video is larger than the subscription-safe direct video_url limit; use ark_files_responses_video_analyze.py to plan proxy/ASR/explicit Files API routing",
            "paths": {"resolved": str(out_dir / "resolved.json")},
        }
        (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        sys.exit(1)

    api_key = os.environ.get("DOUBAO_API_KEY") or os.environ.get("ARK_API_KEY")
    if not api_key:
        print(json.dumps({"ok": False, "error": "missing DOUBAO_API_KEY/ARK_API_KEY", "paths": {"resolved": str(out_dir / "resolved.json")}}, ensure_ascii=False))
        sys.exit(2)

    fps = args.fps if args.fps and args.fps > 0 else None
    req, obj, metrics = call_doubao(resolved["final_cdn_url"], args.prompt, api_key, args.model, args.timeout, fps, args.max_completion_tokens)

    (out_dir / "request.json").write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
    (out_dir / "response.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

    choice = obj.get("choices", [{}])[0] if isinstance(obj, dict) else {}
    msg = choice.get("message", {}) if isinstance(choice, dict) else {}
    content = msg.get("content", "")
    content_untrusted = _looks_untrusted_video_answer(content)
    finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
    content_truncated = finish_reason == "length"
    item = resolved["item"]
    summary = {
        "ok": 200 <= metrics["http"] < 300 and bool(content) and not content_untrusted and not content_truncated,
        **metrics,
        "aweme_id": resolved["aweme_id"],
        "author": item.get("author", {}).get("nickname"),
        "desc": item.get("desc"),
        "duration_sec": round((item.get("video", {}).get("duration") or 0) / 1000, 3),
        "statistics": item.get("statistics"),
        "url_chain": {
            "share_page": resolved["share_page"],
            "aweme_play_host": re.sub(r"^(https?://[^/]+).*$", r"\1", resolved["aweme_play_url"]),
            "final_cdn_host": re.sub(r"^(https?://[^/]+).*$", r"\1", resolved["final_cdn_url"]),
        },
        "usage": obj.get("usage") if isinstance(obj, dict) else None,
        "finish_reason": finish_reason,
        "content": content,
        "content_untrusted": content_untrusted,
        "content_truncated": content_truncated,
        "error": obj.get("error") if isinstance(obj, dict) else None,
        "paths": {
            "out_dir": str(out_dir),
            "meta": str(out_dir / "meta.json"),
            "resolved": str(out_dir / "resolved.json"),
            "response": str(out_dir / "response.json"),
        },
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
