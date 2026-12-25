#!/usr/bin/env python3
"""Stable CLI wrapper around the existing Ark/Doubao video analyzer."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from ark_files_responses_video_analyze import download_url, ffprobe_duration, ffprobe_resolution, media_referer


ROOT = Path(__file__).resolve().parent
HELPER = ROOT / "ark_files_responses_video_analyze.py"
REQUIRED_RESULT_KEYS = {
    "schema_version", "video", "evidence", "timeline", "shots", "opening",
    "claims", "reusable_patterns", "uncertainties",
}
MAX_RETAINED_BYTES = 200 * 1024 * 1024
JSON_PROMPT = """只输出一个 JSON 对象，不要 Markdown 或代码围栏。顶层键必须且只能是：
schema_version, video, evidence, timeline, shots, opening, claims, reusable_patterns, uncertainties。
schema_version 固定为 \"1.0\"。video 包含 title,duration_ms,width,height。
evidence 每项包含 id,kind,start_ms,end_ms,text；kind 只能是 visual,speech,subtitle,audio。
timeline 每项包含 id,start_ms,end_ms,summary,purpose,evidence_refs。
shots 每项包含 start_ms,end_ms,visual,speech_or_subtitle,purpose,evidence_refs。
opening 包含 text,evidence_refs。claims 每项包含 text,evidence_refs。
reusable_patterns 每项包含 text,boundary,evidence_refs。
uncertainties 每项包含 start_ms,end_ms,reason。
所有 evidence_refs 必须引用 evidence 中真实存在的 id；事实不足时写入 uncertainties，不要猜测。"""


def _object(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{label} does not match schema")
    return value


def _text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{label} must be text")
    return value


def _integer(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def _interval(item: dict[str, Any], label: str, duration_ms: int) -> None:
    start = _integer(item["start_ms"], f"{label}.start_ms")
    end = _integer(item["end_ms"], f"{label}.end_ms", minimum=1)
    if end <= start or end > duration_ms:
        raise ValueError(f"{label} has an invalid time range")


def _refs(value: Any, label: str, evidence_ids: set[str]) -> None:
    if not isinstance(value, list) or not value or any(not isinstance(ref, str) for ref in value):
        raise ValueError(f"{label} must contain evidence ids")
    if set(value) - evidence_ids:
        raise ValueError("result references unknown evidence")


def parse_json_result(text: str) -> dict[str, Any]:
    clean = text.strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.S)
    try:
        result = json.loads(clean)
    except json.JSONDecodeError as exc:
        raise ValueError("model output is not valid JSON") from exc
    if not isinstance(result, dict) or set(result) != REQUIRED_RESULT_KEYS or result.get("schema_version") != "1.0":
        raise ValueError("result does not match schema version 1.0")
    video = _object(result["video"], {"title", "duration_ms", "width", "height"}, "video")
    _text(video["title"], "video.title")
    duration_ms = _integer(video["duration_ms"], "video.duration_ms", minimum=1)
    _integer(video["width"], "video.width", minimum=1)
    _integer(video["height"], "video.height", minimum=1)
    evidence = result["evidence"]
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("result must contain evidence")
    evidence_ids: set[str] = set()
    for index, raw in enumerate(evidence):
        item = _object(raw, {"id", "kind", "start_ms", "end_ms", "text"}, f"evidence[{index}]")
        evidence_id = _text(item["id"], f"evidence[{index}].id")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", evidence_id):
            raise ValueError("evidence id is invalid")
        if item["kind"] not in {"visual", "speech", "subtitle", "audio"}:
            raise ValueError("evidence kind is invalid")
        _interval(item, f"evidence[{index}]", duration_ms)
        _text(item["text"], f"evidence[{index}].text")
        evidence_ids.add(evidence_id)
    if len(evidence_ids) != len(evidence):
        raise ValueError("evidence ids must be present and unique")
    opening = _object(result["opening"], {"text", "evidence_refs"}, "opening")
    _text(opening["text"], "opening.text")
    _refs(opening["evidence_refs"], "opening.evidence_refs", evidence_ids)
    schemas = {
        "timeline": {"id", "start_ms", "end_ms", "summary", "purpose", "evidence_refs"},
        "shots": {"start_ms", "end_ms", "visual", "speech_or_subtitle", "purpose", "evidence_refs"},
        "claims": {"text", "evidence_refs"},
        "reusable_patterns": {"text", "boundary", "evidence_refs"},
    }
    for key, keys in schemas.items():
        group = result[key]
        if not isinstance(group, list) or (key in {"timeline", "shots", "claims"} and not group):
            raise ValueError(f"{key} must be a list")
        for index, raw in enumerate(group):
            item = _object(raw, keys, f"{key}[{index}]")
            if "start_ms" in item:
                _interval(item, f"{key}[{index}]", duration_ms)
            for field in keys - {"start_ms", "end_ms", "evidence_refs"}:
                _text(item[field], f"{key}[{index}].{field}", allow_empty=field == "speech_or_subtitle")
            _refs(item["evidence_refs"], f"{key}[{index}].evidence_refs", evidence_ids)
    uncertainties = result["uncertainties"]
    if not isinstance(uncertainties, list):
        raise ValueError("uncertainties must be a list")
    for index, raw in enumerate(uncertainties):
        item = _object(raw, {"start_ms", "end_ms", "reason"}, f"uncertainties[{index}]")
        _interval(item, f"uncertainties[{index}]", duration_ms)
        _text(item["reason"], f"uncertainties[{index}].reason")
    return result


def validate_media(path: Path) -> None:
    size = path.stat().st_size
    if size <= 0 or size > MAX_RETAINED_BYTES:
        raise ValueError("retained media must be between 1 byte and 200 MiB")
    duration = ffprobe_duration(path)
    resolution = ffprobe_resolution(path)
    if duration is None or duration <= 0 or resolution is None:
        raise ValueError("retained media did not pass ffprobe validation")


def retained_media(source: str, summary: dict[str, Any], out_dir: Path) -> Path | None:
    local = Path(source).expanduser()
    candidate: Path | None = None
    downloaded = False
    if not source.startswith(("http://", "https://")) and local.is_file():
        candidate = local.resolve()
    else:
        local_video = summary.get("local_video")
        if isinstance(local_video, str) and Path(local_video).is_file():
            candidate = Path(local_video).resolve()
        else:
            source_info = summary.get("source") if isinstance(summary.get("source"), dict) else {}
            url = source_info.get("final_cdn_url")
            size = source_info.get("content_length")
            if not isinstance(url, str) or not isinstance(size, int) or size <= 0 or size > MAX_RETAINED_BYTES:
                return None
            raw_id = str(source_info.get("aweme_id") or "source")
            filename = f"{re.sub(r'[^A-Za-z0-9_-]+', '_', raw_id)[:80] or 'source'}.mp4"
            candidate = download_url(url, out_dir / "retained-media", filename, 900, referer=source_info.get("share_page") or media_referer(url), expected_bytes=size)
            downloaded = True
    try:
        validate_media(candidate)
    except (OSError, ValueError):
        if downloaded:
            candidate.unlink(missing_ok=True)
        raise
    target_dir = out_dir / "retained-media"
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = target_dir / f"source{candidate.suffix.lower() if candidate.suffix else '.mp4'}"
    if candidate != target:
        shutil.copy2(candidate, target)
    target.chmod(0o600)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze a video with stable Markdown or JSON output")
    parser.add_argument("source")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--output-format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--prompt")
    parser.add_argument("--retain-media", action="store_true")
    parser.add_argument("--dry-run-plan", action="store_true")
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out_dir, 0o700)
    command = [
        sys.executable, str(HELPER), args.source,
        "--out-dir", str(out_dir / "analysis"),
        "--prefer-local-chat",
        "--max-completion-tokens", "5000",
    ]
    prompt = args.prompt or (JSON_PROMPT if args.output_format == "json" else None)
    if prompt:
        command.extend(["--prompt", prompt])
    if args.dry_run_plan:
        command.append("--dry-run-plan")
    try:
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1200)
    except subprocess.TimeoutExpired:
        print(json.dumps({"ok": False, "error": "video_analysis_timeout"}), file=sys.stderr)
        return 1
    if args.dry_run_plan:
        sys.stdout.write(completed.stdout)
        return completed.returncode
    summary_path = out_dir / "analysis" / "summary.json"
    if completed.returncode != 0 or not summary_path.exists():
        print(json.dumps({"ok": False, "error": "video_analysis_failed"}), file=sys.stderr)
        return completed.returncode or 1
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print(json.dumps({"ok": False, "error": "analysis_summary_invalid"}), file=sys.stderr)
        return 1
    if not summary.get("ok") or summary.get("content_untrusted") or summary.get("content_truncated"):
        print(json.dumps({"ok": False, "error": "video_analysis_untrusted"}, ensure_ascii=False), file=sys.stderr)
        return 1
    content = str(summary.get("content") or "")
    if args.output_format == "markdown":
        print(content)
        return 0
    try:
        result = parse_json_result(content)
        media_path = retained_media(args.source, summary, out_dir) if args.retain_media else None
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({
        "ok": True,
        "schema_version": "1.0",
        "result": result,
        "media_path": str(media_path) if media_path else None,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
