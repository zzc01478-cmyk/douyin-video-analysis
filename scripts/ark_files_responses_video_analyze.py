#!/usr/bin/env python3
"""Ark/Doubao video understanding with subscription-safe defaults.

By default this script uses the Coding Plan chat endpoint for video_url/Base64
inputs and blocks the standard Ark Files/Responses path unless explicitly
allowed. It accepts a local MP4/MOV/AVI file or a public video URL. For Douyin
share URLs it resolves iesdouyin SSR metadata to the final douyinvod CDN URL
first.

Secrets are read from env and never printed.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from douyin_resolver import (
    DouyinResolveError,
    is_douyin_share,
    media_headers,
    media_referer,
    parse_int,
    resolve_douyin,
)
from url_safety import PublicOnlySession

MI_B = 1024 * 1024
DEFAULT_MODEL = os.environ.get("DOUBAO_VIDEO_MODEL", "doubao-seed-2-0-pro-260215")
DEFAULT_ARK_BASE = os.environ.get("ARK_BASE_URL") or os.environ.get("VOLCENGINE_ARK_BASE_URL") or "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_CHAT_BASE = os.environ.get("DOUBAO_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding/v3")
CODING_BASE_MARKER = "/api/coding/"
STANDARD_ARK_BASE_MARKER = "/api/v3"
CODING_UNSUPPORTED_MODELS = {
    "doubao-seed-2-1-pro-260628",
    "doubao-seed-2-1-turbo-260628",
}

PROMPT = """直接输出最终答案，不要展开思考过程。请用中文分析这条视频：
1. 原视频在讲什么
2. 画面/口播/字幕核心
3. 前3秒钩子
4. 内容结构
5. 最值钱的部分
6. 可复用 SOP 或迁移建议
如果有不确定内容，请明确标注。"""

MEDIA_SESSION = PublicOnlySession()


def _endpoint(base: str, suffix: str) -> str:
    base = base.rstrip("/")
    return base if base.endswith(suffix) else base + suffix


def _base_kind(base: str) -> str:
    if CODING_BASE_MARKER in base:
        return "coding"
    if STANDARD_ARK_BASE_MARKER in base:
        return "standard_ark"
    return "custom"


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _prepare_private_out_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _request_bytes(req: dict[str, Any]) -> int:
    return len(json.dumps(req, ensure_ascii=False).encode("utf-8"))


def _looks_untrusted_video_answer(content: str) -> bool:
    text = content.strip()
    if not text:
        return True
    markers = [
        "无法查看视频",
        "无法直接观看视频",
        "无法访问视频",
        "未提供视频",
        "请提供视频",
        "没有提供视频",
        "作为文本模型",
        "我不能观看",
        "仅根据你提供的文字",
        "无法播放",
    ]
    return any(m in text for m in markers)


def _chat_finish_reason(obj: dict[str, Any]) -> str | None:
    try:
        reason = obj.get("choices", [{}])[0].get("finish_reason")
        return str(reason) if reason is not None else None
    except Exception:
        return None


def _redact_data_urls(obj: Any) -> Any:
    if isinstance(obj, dict):
        redacted: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "url" and isinstance(v, str) and v.startswith("data:") and ";base64," in v:
                prefix, b64 = v.split(";base64,", 1)
                redacted[k] = prefix + ";base64,<redacted>"
                redacted["data_url_redacted"] = True
                redacted["base64_chars"] = len(b64)
                redacted["base64_sha256"] = hashlib.sha256(b64.encode("ascii", "ignore")).hexdigest()
                redacted["estimated_video_bytes"] = (len(b64) * 3) // 4
            else:
                redacted[k] = _redact_data_urls(v)
        return redacted
    if isinstance(obj, list):
        return [_redact_data_urls(v) for v in obj]
    return obj


def request_for_disk(req: dict[str, Any], *, save_full: bool = False) -> dict[str, Any]:
    if save_full:
        return copy.deepcopy(req)
    return _redact_data_urls(req)


def write_request_json(path: Path, req: dict[str, Any], *, save_full: bool = False) -> None:
    _write_json(path, request_for_disk(req, save_full=save_full))


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _files_allowed(args: argparse.Namespace) -> bool:
    return bool(args.allow_files_api or _env_truthy("DOUBAO_ALLOW_FILES_API"))


def config_warnings(args: argparse.Namespace) -> list[str]:
    warnings: list[str] = []
    if args.billing_profile == "subscription" and _base_kind(args.chat_base) != "coding":
        warnings.append("subscription profile expects --chat-base to contain /api/coding/ so requests use Coding Plan quota")
    if _files_allowed(args) and _base_kind(args.ark_base) == "coding":
        warnings.append("Files API requires the standard Ark /api/v3 base, not the /api/coding/ chat base")
    if args.small_url_api == "responses":
        warnings.append("--small-url-api responses uses standard Ark /api/v3/responses, not the Coding Plan chat endpoint")
    model = getattr(args, "model", DEFAULT_MODEL)
    if model in CODING_UNSUPPORTED_MODELS:
        warnings.append(f"{model} is a Seed 2.1 candidate for standard Ark /api/v3/responses, but it is not compatible with the Coding Plan chat-completions endpoint")
    return warnings


def config_errors(args: argparse.Namespace) -> list[str]:
    errors: list[str] = []
    if urlparse(args.chat_base).scheme != "https":
        errors.append("refusing to send API credentials because --chat-base is not HTTPS")
    if urlparse(args.ark_base).scheme != "https":
        errors.append("refusing to send API credentials because --ark-base is not HTTPS")
    if args.billing_profile == "subscription" and _base_kind(args.chat_base) != "coding":
        errors.append("refusing subscription run because --chat-base is not a /api/coding/ endpoint")
    if _files_allowed(args) and _base_kind(args.ark_base) == "coding":
        errors.append("refusing Files API run because --ark-base points at /api/coding/ instead of /api/v3")
    if (args.force_files or args.prefer_files) and not _files_allowed(args):
        errors.append("--force-files/--prefer-files requires --allow-files-api or DOUBAO_ALLOW_FILES_API=1")
    if args.small_url_api == "responses" and not _files_allowed(args):
        errors.append("--small-url-api responses requires --allow-files-api or DOUBAO_ALLOW_FILES_API=1")
    model = getattr(args, "model", DEFAULT_MODEL)
    if model in CODING_UNSUPPORTED_MODELS:
        uses_coding_chat = args.small_url_api == "chat" or args.prefer_local_chat or (
            args.billing_profile == "subscription" and not _files_allowed(args)
        )
        if uses_coding_chat:
            errors.append(f"refusing Coding Plan chat run because {model} is not supported by /api/coding/v3/chat/completions")
    return errors


def _json_response(resp: requests.Response) -> dict[str, Any]:
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text[:3000]}


def _run(cmd: list[str], timeout: int | None = None) -> str:
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd)}\n{p.stderr[-1500:]}")
    return p.stdout


def _is_url(s: str) -> bool:
    return s.startswith("http://") or s.startswith("https://")


def content_length(url: str, timeout: int, referer: str | None = None) -> int | None:
    headers = media_headers(referer or media_referer(url))
    for method in ("head", "range_get", "get"):
        try:
            if method == "head":
                r = MEDIA_SESSION.head(url, headers=headers, allow_redirects=True, timeout=timeout)
            elif method == "range_get":
                r = MEDIA_SESSION.get(url, headers=media_headers(referer or media_referer(url), range_probe=True), allow_redirects=True, timeout=timeout, stream=True)
            else:
                r = MEDIA_SESSION.get(url, headers=headers, allow_redirects=True, timeout=timeout, stream=True)
            if 200 <= r.status_code < 400:
                content_range = r.headers.get("Content-Range")
                n = None
                if content_range:
                    m = re.search(r"/(\d+)$", content_range)
                    if m:
                        n = parse_int(m.group(1))
                if n is None and method != "range_get":
                    n = parse_int(r.headers.get("Content-Length"))
                r.close()
                if n is not None:
                    return n
            r.close()
        except Exception:
            continue
    return None


def load_resolved_json(path: Path, timeout: int) -> tuple[dict[str, Any], str, int | None, str | None]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if obj.get("error"):
        raise ValueError(f"resolved json contains an error state: {json.dumps(obj.get('error'), ensure_ascii=False)[:500]}")
    url = obj.get("final_cdn_url") or obj.get("url")
    if not isinstance(url, str) or not _is_url(url):
        raise ValueError("resolved json must contain a public final_cdn_url")
    referer = obj.get("share_page") or ("https://www.douyin.com/" if obj.get("aweme_id") else media_referer(url))
    cached_n = obj.get("content_length") if isinstance(obj.get("content_length"), int) else None
    n = content_length(url, timeout, referer)
    source_info = {k: v for k, v in obj.items() if k != "item"}
    source_info.setdefault("kind", "douyin" if source_info.get("aweme_id") else "url")
    source_info["input"] = str(path)
    source_info["resolved_json"] = str(path)
    source_info["final_cdn_url"] = url
    source_info["cached_content_length"] = cached_n
    source_info["content_length"] = n
    source_info["reused_resolved_json"] = True
    return source_info, url, n, referer


def download_url(url: str, out_dir: Path, filename: str | None, timeout: int, referer: str | None = None, expected_bytes: int | None = None, retries: int = 2) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if not filename:
        path_name = Path(urlparse(url).path).name or "video.mp4"
        filename = re.sub(r"[^A-Za-z0-9._-]+", "_", path_name)[:120] or "video.mp4"
        if "." not in filename:
            filename += ".mp4"
    dst = out_dir / filename
    tmp = out_dir / f"{filename}.part"
    if expected_bytes is not None and dst.exists() and dst.stat().st_size == expected_bytes:
        return dst
    headers = media_headers(referer or media_referer(url))
    last_error: str | None = None
    for attempt in range(max(1, retries + 1)):
        if tmp.exists():
            tmp.unlink()
        try:
            with MEDIA_SESSION.get(url, headers=headers, allow_redirects=True, stream=True, timeout=timeout) as r:
                r.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
            got = tmp.stat().st_size
            if expected_bytes is not None and got != expected_bytes:
                raise IOError(f"downloaded {got} bytes, expected {expected_bytes}")
            tmp.replace(dst)
            return dst
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            if tmp.exists():
                tmp.unlink()
            if attempt < retries:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"download failed after {retries + 1} attempts: {last_error}")


def ffprobe_resolution(path: Path) -> tuple[int, int] | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = _run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)
        ], timeout=30).strip()
        if "x" in out:
            w, h = out.split("x", 1)
            return int(w), int(h)
    except Exception:
        return None
    return None


def ffprobe_duration(path: Path) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = _run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path)
        ], timeout=30).strip()
        return round(float(out), 3)
    except Exception:
        return None


def make_proxy(src: Path, out_dir: Path, height: int, crf: int) -> Path:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found; cannot create proxy video")
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"proxy_h{height}_crf{crf}"
    dst = out_dir / f"{src.stem}_{suffix}.mp4"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
    ]
    cmd += ["-c:a", "aac", "-b:a", "48k"]
    cmd.append(str(dst))
    _run(cmd, timeout=1800)
    return dst


def build_chat_video_url_request(url: str, prompt: str, model: str, fps: float | None, max_tokens: int = 1800) -> dict[str, Any]:
    video_obj: dict[str, Any] = {"url": url}
    if fps and fps > 0:
        video_obj["fps"] = fps
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "video_url", "video_url": video_obj},
            {"type": "text", "text": prompt},
        ]}],
        "thinking": {"type": "disabled"},
        "max_completion_tokens": max_tokens,
        "stream": False,
    }


def build_chat_base64_request(path: Path, prompt: str, model: str, fps: float | None, max_tokens: int = 1800) -> dict[str, Any]:
    mime = mimetypes.guess_type(str(path))[0] or "video/mp4"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return build_chat_video_url_request(f"data:{mime};base64,{b64}", prompt, model, fps, max_tokens=max_tokens)


def extract_chat_content(obj: dict[str, Any]) -> str:
    try:
        return obj.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
    except Exception:
        return ""


def extract_responses_text(obj: dict[str, Any]) -> str:
    if isinstance(obj.get("output_text"), str):
        return obj["output_text"]
    texts: list[str] = []
    for item in obj.get("output", []) or []:
        if isinstance(item, dict):
            for c in item.get("content", []) or []:
                if isinstance(c, dict):
                    if c.get("type") in {"output_text", "text"} and c.get("text"):
                        texts.append(str(c.get("text")))
                    elif c.get("type") == "refusal" and c.get("refusal"):
                        texts.append(str(c.get("refusal")))
    return "\n".join(texts)


def call_chat_video_url(url: str, prompt: str, api_key: str, model: str, chat_base: str, timeout: int, fps: float | None, max_tokens: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    req = build_chat_video_url_request(url, prompt, model, fps, max_tokens=max_tokens)
    return post_chat_request(req, api_key, chat_base, timeout)


def call_chat_base64(path: Path, prompt: str, api_key: str, model: str, chat_base: str, timeout: int, fps: float | None, max_tokens: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    req = build_chat_base64_request(path, prompt, model, fps, max_tokens=max_tokens)
    return post_chat_request(req, api_key, chat_base, timeout)


def post_chat_request(req: dict[str, Any], api_key: str, chat_base: str, timeout: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    endpoint = _endpoint(chat_base, "/chat/completions")
    t0 = time.time()
    resp = requests.post(
        endpoint,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        data=json.dumps(req, ensure_ascii=False).encode("utf-8"),
        timeout=timeout,
    )
    obj = _json_response(resp)
    metrics = {
        "http": resp.status_code,
        "elapsed_sec": round(time.time() - t0, 3),
        "request_bytes": _request_bytes(req),
        "response_bytes": len(resp.content),
        "endpoint_kind": _base_kind(chat_base),
    }
    return req, obj, metrics


def call_responses_video_url(url: str, prompt: str, api_key: str, model: str, ark_base: str, timeout: int, fps: float | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    endpoint = _endpoint(ark_base, "/responses")
    video_obj: dict[str, Any] = {"type": "input_video", "video_url": url}
    if fps and fps > 0:
        video_obj["fps"] = fps
    req = {
        "model": model,
        "input": [{"role": "user", "content": [
            video_obj,
            {"type": "input_text", "text": prompt},
        ]}],
        "stream": False,
    }
    t0 = time.time()
    resp = requests.post(
        endpoint,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        data=json.dumps(req, ensure_ascii=False).encode("utf-8"),
        timeout=timeout,
    )
    obj = _json_response(resp)
    metrics = {
        "http": resp.status_code,
        "elapsed_sec": round(time.time() - t0, 3),
        "request_bytes": _request_bytes(req),
        "response_bytes": len(resp.content),
        "endpoint_kind": _base_kind(ark_base),
    }
    return req, obj, metrics


def upload_file(path: Path, api_key: str, ark_base: str, fps: float, timeout: int) -> tuple[dict[str, Any], dict[str, Any]]:
    endpoint = _endpoint(ark_base, "/files")
    mime = mimetypes.guess_type(str(path))[0] or "video/mp4"
    data = {"purpose": "user_data", "preprocess_configs[video][fps]": str(fps)}
    t0 = time.time()
    with path.open("rb") as fh:
        resp = requests.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            data=data,
            files={"file": (path.name, fh, mime)},
            timeout=timeout,
        )
    obj = _json_response(resp)
    metrics = {
        "http": resp.status_code,
        "elapsed_sec": round(time.time() - t0, 3),
        "sent_video_bytes": path.stat().st_size,
        "endpoint_kind": _base_kind(ark_base),
    }
    if not (200 <= resp.status_code < 300) or not obj.get("id"):
        raise RuntimeError(f"Files API upload failed: http={resp.status_code} body={json.dumps(obj, ensure_ascii=False)[:1000]}")
    return obj, metrics


def wait_file_active(file_id: str, api_key: str, ark_base: str, timeout: int, interval: float) -> dict[str, Any]:
    endpoint = _endpoint(ark_base, f"/files/{file_id}")
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        resp = requests.get(endpoint, headers={"Authorization": f"Bearer {api_key}"}, timeout=60)
        obj = _json_response(resp)
        last = obj
        status = str(obj.get("status", "")).lower()
        if status == "active":
            return obj
        if status in {"failed", "error", "expired", "deleted"}:
            raise RuntimeError(f"file processing failed: {json.dumps(obj, ensure_ascii=False)[:1000]}")
        time.sleep(interval)
    raise TimeoutError(f"file did not become active in {timeout}s; last={json.dumps(last, ensure_ascii=False)[:1000]}")


def call_responses_file(file_id: str, prompt: str, api_key: str, model: str, ark_base: str, timeout: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    endpoint = _endpoint(ark_base, "/responses")
    req = {
        "model": model,
        "input": [{"role": "user", "content": [
            {"type": "input_video", "file_id": file_id},
            {"type": "input_text", "text": prompt},
        ]}],
        "stream": False,
    }
    t0 = time.time()
    resp = requests.post(
        endpoint,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        data=json.dumps(req, ensure_ascii=False).encode("utf-8"),
        timeout=timeout,
    )
    obj = _json_response(resp)
    metrics = {"http": resp.status_code, "elapsed_sec": round(time.time() - t0, 3), "response_bytes": len(resp.content), "endpoint_kind": _base_kind(ark_base)}
    return req, obj, metrics


def analyze_via_files(path: Path, args: argparse.Namespace, api_key: str) -> dict[str, Any]:
    upload_obj, upload_metrics = upload_file(path, api_key, args.ark_base, args.fps, args.upload_timeout)
    file_id = upload_obj["id"]
    active_obj = wait_file_active(file_id, api_key, args.ark_base, args.process_timeout, args.poll_interval)
    req, obj, resp_metrics = call_responses_file(file_id, args.prompt, api_key, args.model, args.ark_base, args.response_timeout)
    content = extract_responses_text(obj)
    content_untrusted = _looks_untrusted_video_answer(content)
    return {
        "mode": "files_api_responses",
        "file_id": file_id,
        "upload": upload_obj,
        "upload_metrics": upload_metrics,
        "active": active_obj,
        "request": req,
        "response": obj,
        "response_metrics": resp_metrics,
        "content": content,
        "content_untrusted": content_untrusted,
        "ok": 200 <= resp_metrics["http"] < 300 and bool(content) and not content_untrusted,
    }


def analyze_local_via_chat(path: Path, args: argparse.Namespace, api_key: str) -> dict[str, Any]:
    req, obj, metrics = call_chat_base64(path, args.prompt, api_key, args.model, args.chat_base, args.response_timeout, args.fps, args.max_completion_tokens)
    content = extract_chat_content(obj)
    finish_reason = _chat_finish_reason(obj)
    content_untrusted = _looks_untrusted_video_answer(content)
    return {
        "mode": "local_base64_chat",
        "request": req,
        "response": obj,
        "response_metrics": metrics,
        "content": content,
        "finish_reason": finish_reason,
        "ok": 200 <= metrics["http"] < 300 and bool(content) and not content_untrusted and finish_reason != "length",
        "content_untrusted": content_untrusted,
        "content_truncated": finish_reason == "length",
    }


def _files_blocked_summary(args: argparse.Namespace, source_info: dict[str, Any], reason: str, local_path: Path | None = None, send_path: Path | None = None) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "ok": False,
        "blocked": True,
        "mode": "files_api_responses_blocked",
        "reason": reason,
        "billing_profile": args.billing_profile,
        "message": "Files API uses the standard Ark /api/v3/files + /api/v3/responses path. It is blocked by default to avoid bypassing the Coding Plan subscription endpoint. Re-run with --allow-files-api only after confirming billing.",
        "source": source_info,
        "endpoints": {
            "files": _endpoint(args.ark_base, "/files"),
            "responses": _endpoint(args.ark_base, "/responses"),
            "chat": _endpoint(args.chat_base, "/chat/completions"),
        },
        "endpoint_kinds": {
            "ark_base": _base_kind(args.ark_base),
            "chat_base": _base_kind(args.chat_base),
        },
        "warnings": config_warnings(args),
        "next_steps": [
            "Use --prefer-local-chat to send a compressed/base64 proxy through /api/coding/v3/chat/completions.",
            "Use ASR + keyframes when video is too large for the subscription-safe request body.",
            "Use --allow-files-api only when standard Ark billing is acceptable.",
        ],
    }
    if local_path is not None:
        summary["local_video"] = str(local_path)
        summary["source_bytes"] = local_path.stat().st_size
    if send_path is not None:
        summary["sent_video"] = str(send_path)
        summary["sent_video_bytes"] = send_path.stat().st_size
    return summary


def process_remote_source(
    args: argparse.Namespace,
    out_dir: Path,
    source_info: dict[str, Any],
    url: str,
    n: int | None,
    filename: str | None,
    referer: str | None,
    api_key: str | None,
) -> Path:
    (out_dir / "resolved.json").write_text(json.dumps(source_info, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.resolve_only:
        print(json.dumps({"ok": True, "source": source_info}, ensure_ascii=False, indent=2))
        raise SystemExit(0)
    if args.dry_run_plan:
        plan = build_plan(args, source_info)
        _write_json(out_dir / "plan.json", plan)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        raise SystemExit(0)
    if (not args.force_files) and (not args.prefer_files) and n is None:
        summary = {
            "ok": False,
            "blocked": True,
            "mode": "unknown_remote_size_blocked",
            "source": source_info,
            "message": "Remote Content-Length is unknown, so the script will not send a model request by default. Re-run with --dry-run-plan, provide a local file, or explicitly choose --prefer-files with --allow-files-api after confirming billing.",
        }
        _write_json(out_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        raise SystemExit(1)
    if (not args.force_files) and (not args.prefer_files) and n > args.max_url_mib * MI_B and not _files_allowed(args) and not args.prefer_local_chat:
        summary = _files_blocked_summary(args, source_info, "remote_video_exceeds_video_url_limit", None, None)
        _write_json(out_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        raise SystemExit(1)
    if (not args.force_files) and (not args.prefer_files) and n <= args.max_url_mib * MI_B:
        try:
            if args.small_url_api == "responses":
                if args.billing_profile == "subscription" and not _files_allowed(args):
                    raise RuntimeError("--small-url-api responses uses standard Ark /api/v3/responses and is blocked unless --allow-files-api is set")
                req, obj, metrics = call_responses_video_url(url, args.prompt, api_key, args.model, args.ark_base, args.response_timeout, args.fps)
                content = extract_responses_text(obj)
                mode = "video_url_responses"
            else:
                req, obj, metrics = call_chat_video_url(url, args.prompt, api_key, args.model, args.chat_base, args.response_timeout, args.fps, args.max_completion_tokens)
                content = extract_chat_content(obj)
                mode = "video_url_chat"
        except Exception as e:
            source_info["video_url_error"] = str(e)
        else:
            write_request_json(out_dir / "request.json", req, save_full=args.save_full_request)
            (out_dir / "response.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            content_untrusted = _looks_untrusted_video_answer(content)
            finish_reason = _chat_finish_reason(obj) if mode == "video_url_chat" else None
            content_truncated = finish_reason == "length"
            summary = {
                "ok": 200 <= metrics["http"] < 300 and bool(content) and not content_untrusted and not content_truncated,
                "mode": mode,
                "billing_profile": args.billing_profile,
                "source": source_info,
                "metrics": metrics,
                "finish_reason": finish_reason,
                "endpoints": {
                    "chat": _endpoint(args.chat_base, "/chat/completions"),
                    "responses": _endpoint(args.ark_base, "/responses"),
                },
                "usage": obj.get("usage") if isinstance(obj, dict) else None,
                "content": content,
                "content_untrusted": content_untrusted,
                "content_truncated": content_truncated,
                "error": obj.get("error") if isinstance(obj, dict) else None,
                "paths": {"out_dir": str(out_dir), "response": str(out_dir / "response.json")},
            }
            (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            if summary["ok"]:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                raise SystemExit(0)
            source_info["video_url_error"] = json.dumps({
                "http": metrics.get("http"),
                "error": summary.get("error"),
                "content_preview": content[:500],
            }, ensure_ascii=False)

    return download_url(url, out_dir / "download", filename, args.download_timeout, referer=referer, expected_bytes=n)


def build_plan(args: argparse.Namespace, source_info: dict[str, Any], local_path: Path | None = None) -> dict[str, Any]:
    n = source_info.get("content_length")
    source_kind = source_info.get("kind")
    plan: dict[str, Any] = {
        "ok": True,
        "dry_run": True,
        "billing_profile": args.billing_profile,
        "source": source_info,
        "limits": {
            "max_url_mib": args.max_url_mib,
            "max_chat_request_mib": args.max_chat_request_mib,
            "max_files_mib": args.max_files_mib,
        },
        "endpoints": {
            "chat": _endpoint(args.chat_base, "/chat/completions"),
            "responses": _endpoint(args.ark_base, "/responses"),
            "files": _endpoint(args.ark_base, "/files"),
        },
        "endpoint_kinds": {
            "chat_base": _base_kind(args.chat_base),
            "ark_base": _base_kind(args.ark_base),
        },
        "allow_files_api": _files_allowed(args),
        "warnings": config_warnings(args),
    }
    if source_kind in {"douyin", "url"}:
        if args.force_files or args.prefer_files:
            selected = "download_then_files_api_responses"
            billable = True
        elif n is None:
            selected = "blocked_unknown_remote_size"
            billable = False
        elif n <= args.max_url_mib * MI_B:
            selected = "video_url_chat" if args.small_url_api == "chat" else "video_url_responses"
            billable = args.small_url_api == "responses"
        else:
            selected = "download_then_files_api_responses"
            billable = True
    else:
        size = local_path.stat().st_size if local_path else n
        if args.force_files or args.prefer_files:
            selected = "files_api_responses"
            billable = True
        elif args.prefer_local_chat and size is not None:
            selected = "local_base64_chat_or_proxy"
            billable = False
        elif size is not None and size <= args.max_local_chat_mib * MI_B:
            selected = "local_base64_chat"
            billable = False
        else:
            selected = "files_api_responses"
            billable = True
    plan["selected_mode"] = selected
    plan["requires_files_api"] = billable
    plan["will_block_without_allow_files_api"] = bool(billable and not _files_allowed(args))
    if local_path is not None:
        plan["local_video"] = str(local_path)
        plan["source_bytes"] = local_path.stat().st_size
        plan["duration_sec"] = ffprobe_duration(local_path)
        plan["resolution"] = ffprobe_resolution(local_path)
    return plan


def main() -> None:
    ap = argparse.ArgumentParser(description="Doubao/Ark video understanding with subscription-safe defaults")
    ap.add_argument("source", help="local video path, public video URL, or Douyin share URL")
    ap.add_argument("--out-dir", default="/tmp/ark-video-understand")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--ark-base", default=DEFAULT_ARK_BASE.rstrip("/"), help="official Ark base for /files and /responses")
    ap.add_argument("--chat-base", default=DEFAULT_CHAT_BASE.rstrip("/"), help="base for small video_url chat completions")
    ap.add_argument("--fps", type=float, default=0.3, help="sampling fps; long talking videos usually 0.2-0.5")
    ap.add_argument("--max-url-mib", type=float, default=50.0, help="use video_url only when remote Content-Length is <= this")
    ap.add_argument("--max-local-chat-mib", type=float, default=2.0, help="send local files through subscription-safe base64 chat only when <= this")
    ap.add_argument("--max-chat-request-mib", type=float, default=32.0, help="maximum JSON body size for subscription-safe base64 chat")
    ap.add_argument("--max-files-mib", type=float, default=512.0, help="Files API file size limit before proxying")
    ap.add_argument("--proxy-height", type=int, default=720)
    ap.add_argument("--proxy-crf", type=int, default=28)
    ap.add_argument("--force-files", action="store_true", help="force downloading URL and using Files API even when <=50MiB")
    ap.add_argument("--prefer-files", action="store_true", help="download URL and use Files API when remote size is unknown instead of trying video_url")
    ap.add_argument("--allow-files-api", action="store_true", help="allow standard Ark /api/v3/files + /responses calls; may not use Coding Plan subscription quota")
    ap.add_argument("--billing-profile", choices=["subscription", "ark"], default=os.environ.get("DOUBAO_BILLING_PROFILE", "subscription"), help="subscription blocks Files API by default; ark permits it when --allow-files-api is set")
    ap.add_argument("--prefer-local-chat", action="store_true", help="try compressed/base64 chat via /api/coding/v3 before Files API for local/downloaded videos")
    ap.add_argument("--force-proxy", action="store_true", help="force creating a 720p proxy before Files API")
    ap.add_argument("--auto-proxy-highres", action="store_true", help="proxy first when ffprobe sees width>=1920 or height>=1080")
    ap.add_argument("--retry-proxy", action="store_true", default=True, help="retry with proxy if original Files API path fails")
    ap.add_argument("--no-retry-proxy", dest="retry_proxy", action="store_false")
    ap.add_argument("--connect-timeout", type=int, default=30)
    ap.add_argument("--download-timeout", type=int, default=900)
    ap.add_argument("--upload-timeout", type=int, default=1200)
    ap.add_argument("--process-timeout", type=int, default=600)
    ap.add_argument("--response-timeout", type=int, default=300)
    ap.add_argument("--small-url-api", choices=["chat", "responses"], default="chat", help="API for <=50MiB public URL: chat keeps legacy tested path; responses uses official /api/v3/responses input_video.video_url")
    ap.add_argument("--max-completion-tokens", type=int, default=1800, help="completion budget for chat video understanding")
    ap.add_argument("--save-full-request", action="store_true", help="write full request JSON including base64 data URLs; default redacts embedded video bytes")
    ap.add_argument("--poll-interval", type=float, default=2.0)
    ap.add_argument("--prompt", default=PROMPT)
    ap.add_argument("--resolve-only", action="store_true", help="only resolve Douyin/source URL metadata and write resolved.json")
    ap.add_argument("--resolved-json", type=Path, help="reuse an existing resolved.json and re-probe its final_cdn_url instead of fetching Douyin SSR again")
    ap.add_argument("--dry-run-plan", action="store_true", help="write and print the selected route without model, upload, or download calls beyond metadata probing")
    args = ap.parse_args()

    api_key = os.environ.get("ARK_API_KEY") or os.environ.get("DOUBAO_API_KEY")
    if not api_key and not args.dry_run_plan and not args.resolve_only:
        print(json.dumps({"ok": False, "error": "missing ARK_API_KEY/DOUBAO_API_KEY"}, ensure_ascii=False))
        sys.exit(2)
    errors = config_errors(args)
    if errors and not args.dry_run_plan and not args.resolve_only:
        print(json.dumps({
            "ok": False,
            "blocked": True,
            "mode": "config_blocked",
            "errors": errors,
            "warnings": config_warnings(args),
            "endpoints": {
                "chat": _endpoint(args.chat_base, "/chat/completions"),
                "files": _endpoint(args.ark_base, "/files"),
                "responses": _endpoint(args.ark_base, "/responses"),
            },
        }, ensure_ascii=False, indent=2))
        sys.exit(2)

    out_dir = Path(args.out_dir)
    _prepare_private_out_dir(out_dir)
    source = args.source
    source_info: dict[str, Any] = {"input": source}
    local_path: Path | None = None

    if args.resolved_json:
        source_info, url, n, referer = load_resolved_json(args.resolved_json.expanduser(), args.connect_timeout)
        filename = f"{source_info.get('aweme_id') or 'resolved'}.mp4"
        local_path = process_remote_source(args, out_dir, source_info, url, n, filename, referer, api_key)
    elif _is_url(source):
        referer = None
        if is_douyin_share(source):
            try:
                resolved = resolve_douyin(source, args.connect_timeout)
            except DouyinResolveError as e:
                source_info.update({"kind": "douyin", "error": e.to_dict()})
                (out_dir / "resolved.json").write_text(json.dumps(source_info, ensure_ascii=False, indent=2), encoding="utf-8")
                (out_dir / "diagnostics.json").write_text(json.dumps(e.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
                print(json.dumps({"ok": False, "source": source_info}, ensure_ascii=False, indent=2))
                sys.exit(1)
            item = resolved.get("item", {})
            url = resolved["final_cdn_url"]
            referer = "https://www.douyin.com/"
            n = resolved.get("content_length") or content_length(url, args.connect_timeout, referer)
            source_info.update({k: v for k, v in resolved.items() if k != "item"})
            source_info["content_length"] = n
            source_info["author"] = item.get("author", {}).get("nickname")
            source_info["desc"] = item.get("desc")
            source_info["duration_sec"] = round((item.get("video", {}).get("duration") or 0) / 1000, 3)
            filename = f"{resolved.get('aweme_id') or 'douyin'}.mp4"
        else:
            url = source
            n = content_length(url, args.connect_timeout)
            source_info.update({"kind": "url", "final_cdn_url": url, "content_length": n})
            filename = None

        local_path = process_remote_source(args, out_dir, source_info, url, n, filename, referer, api_key)
    else:
        local_path = Path(source).expanduser().resolve()
        if not local_path.exists():
            raise FileNotFoundError(str(local_path))
        source_info.update({"kind": "local", "path": str(local_path), "content_length": local_path.stat().st_size})
        (out_dir / "resolved.json").write_text(json.dumps(source_info, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.dry_run_plan:
            plan = build_plan(args, source_info, local_path)
            _write_json(out_dir / "plan.json", plan)
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return

    if local_path is None:
        raise RuntimeError("video source did not resolve to a local file")
    send_path = local_path
    resolution = ffprobe_resolution(send_path)
    files_requested = args.force_files or args.prefer_files
    use_local_chat = not files_requested and (
        args.prefer_local_chat
        or send_path.stat().st_size <= args.max_local_chat_mib * MI_B
        or (args.billing_profile == "subscription" and not _files_allowed(args))
    )
    should_proxy = args.force_proxy or (not use_local_chat and send_path.stat().st_size > args.max_files_mib * MI_B)
    if args.auto_proxy_highres and resolution and (resolution[0] >= 1920 or resolution[1] >= 1080):
        should_proxy = True
    if should_proxy:
        send_path = make_proxy(local_path, out_dir / "proxy", args.proxy_height, args.proxy_crf)
        if args.prefer_local_chat:
            use_local_chat = True

    if use_local_chat:
        if send_path.stat().st_size > args.max_local_chat_mib * MI_B and send_path == local_path:
            send_path = make_proxy(local_path, out_dir / "proxy", args.proxy_height, args.proxy_crf)
        estimated_request_bytes = int(send_path.stat().st_size * 4 / 3) + 8192
        if estimated_request_bytes <= args.max_chat_request_mib * MI_B:
            result = analyze_local_via_chat(send_path, args, api_key)
            write_request_json(out_dir / "request.json", result.get("request") or {}, save_full=args.save_full_request)
            (out_dir / "response.json").write_text(json.dumps(result.get("response"), ensure_ascii=False, indent=2), encoding="utf-8")
            summary = {
                "ok": result["ok"],
                "mode": result["mode"],
                "billing_profile": args.billing_profile,
                "source": source_info,
                "local_video": str(local_path),
                "sent_video": str(send_path),
                "source_bytes": local_path.stat().st_size,
                "sent_video_bytes": send_path.stat().st_size,
                "resolution": resolution,
                "duration_sec": ffprobe_duration(local_path),
                "response_metrics": result.get("response_metrics"),
                "finish_reason": result.get("finish_reason"),
                "endpoints": {"chat": _endpoint(args.chat_base, "/chat/completions")},
                "usage": result.get("response", {}).get("usage") if isinstance(result.get("response"), dict) else None,
                "content": result.get("content", ""),
                "content_untrusted": result.get("content_untrusted"),
                "content_truncated": result.get("content_truncated"),
                "error": result.get("response", {}).get("error") if isinstance(result.get("response"), dict) else None,
                "paths": {"out_dir": str(out_dir), "response": str(out_dir / "response.json")},
            }
            _write_json(out_dir / "summary.json", summary)
            if summary["ok"]:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                return
            source_info["local_chat_error"] = json.dumps({
                "http": result.get("response_metrics", {}).get("http"),
                "error": summary.get("error"),
                "content_preview": str(summary.get("content", ""))[:500],
            }, ensure_ascii=False)
        else:
            source_info["local_chat_error"] = f"estimated request body {estimated_request_bytes} exceeds --max-chat-request-mib"

    if not _files_allowed(args):
        summary = _files_blocked_summary(args, source_info, source_info.get("local_chat_error") or "files_api_requires_explicit_allow", local_path, send_path)
        _write_json(out_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        sys.exit(1)

    try:
        result = analyze_via_files(send_path, args, api_key)
    except Exception as e:
        if args.retry_proxy and send_path == local_path:
            proxy_path = make_proxy(local_path, out_dir / "proxy", args.proxy_height, args.proxy_crf)
            result = analyze_via_files(proxy_path, args, api_key)
            result["retry_after_error"] = str(e)
            send_path = proxy_path
        else:
            raise

    (out_dir / "upload.json").write_text(json.dumps(result.get("upload"), ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "active.json").write_text(json.dumps(result.get("active"), ensure_ascii=False, indent=2), encoding="utf-8")
    write_request_json(out_dir / "request.json", result.get("request") or {}, save_full=args.save_full_request)
    (out_dir / "response.json").write_text(json.dumps(result.get("response"), ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        "ok": result["ok"],
        "mode": result["mode"],
        "billing_profile": args.billing_profile,
        "source": source_info,
        "local_video": str(local_path),
        "sent_video": str(send_path),
        "source_bytes": local_path.stat().st_size,
        "sent_video_bytes": send_path.stat().st_size,
        "resolution": resolution,
        "duration_sec": ffprobe_duration(local_path),
        "file_id": result.get("file_id"),
        "upload_metrics": result.get("upload_metrics"),
        "response_metrics": result.get("response_metrics"),
        "endpoints": {
            "files": _endpoint(args.ark_base, "/files"),
            "responses": _endpoint(args.ark_base, "/responses"),
            "chat": _endpoint(args.chat_base, "/chat/completions"),
        },
        "usage": result.get("response", {}).get("usage") if isinstance(result.get("response"), dict) else None,
        "content": result.get("content", ""),
        "content_untrusted": result.get("content_untrusted", _looks_untrusted_video_answer(result.get("content", ""))),
        "error": result.get("response", {}).get("error") if isinstance(result.get("response"), dict) else None,
        "retry_after_error": result.get("retry_after_error"),
        "paths": {"out_dir": str(out_dir), "response": str(out_dir / "response.json")},
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
