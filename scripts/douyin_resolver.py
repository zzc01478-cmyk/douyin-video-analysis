"""Shared Douyin URL resolver for video ingestion scripts.

The resolver keeps the fast path focused on SSR metadata:
input URL -> aweme id -> iesdouyin router data -> final CDN URL.
It avoids full video GETs when probing candidates by trying HEAD first and
falling back to a one-byte Range request.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlparse

import requests

from url_safety import PublicOnlySession, ensure_public_http_url

MOBILE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


class DouyinResolveError(RuntimeError):
    """Structured resolver error suitable for diagnostics."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "details": self.details}


def is_douyin_share(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if _host_matches(host, "douyinvod.com"):
        return False
    if _host_matches(host, "snssdk.com") and "/aweme/v1/play" in parsed.path:
        return False
    return any(_host_matches(host, domain) for domain in ("douyin.com", "iesdouyin.com", "snssdk.com"))


def media_headers(referer: str | None = None, *, range_probe: bool = False) -> dict[str, str]:
    headers = {"User-Agent": BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    if range_probe:
        headers["Range"] = "bytes=0-0"
    return headers


def media_referer(url: str) -> str | None:
    host = urlparse(url).netloc.lower()
    if any(_host_matches(host, domain) for domain in ("douyinvod.com", "zjcdn.com", "pstatp.com", "snssdk.com", "douyin.com")):
        return "https://www.douyin.com/"
    return None


def parse_int(v: str | None) -> int | None:
    if not v:
        return None
    try:
        return int(v)
    except Exception:
        return None


def extract_aweme_id(text: str, final_url: str = "") -> str | None:
    candidates = re.findall(r"/(?:video|note)/(\d+)", final_url + "\n" + text[:5000])
    return candidates[0] if candidates else None


def is_note_url(text: str, final_url: str = "") -> bool:
    return bool(re.search(r"/note/\d+", final_url + "\n" + text[:5000]))


def load_router_data(html: str) -> dict[str, Any] | None:
    m = re.search(r"<script[^>]*>\s*window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not m:
        return None
    return json.loads(m.group(1))


def classify_html_without_router(html: str) -> str:
    text = html[:5000]
    if "window.byted_acrawler" in text or "argus-csp-token" in text:
        return "js_shell_or_acrawler"
    if "<body></body>" in text and "_$jsvmprt" in text:
        return "js_challenge_shell"
    if "captcha" in text.lower() or "verify" in text.lower():
        return "captcha_or_verify"
    if not text.strip():
        return "empty_html"
    return "router_missing"


def iter_video_url_candidates(video: dict[str, Any]) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    for key in ("play_addr", "download_addr", "play_addr_h264", "play_addr_bytevc1"):
        for u in video.get(key, {}).get("url_list", []) or []:
            if "playwm" in u:
                candidates.append((f"{key}.no_watermark", u.replace("playwm", "play")))
            candidates.append((key, u))
    for i, br in enumerate(video.get("bit_rate", []) or []):
        for u in br.get("play_addr", {}).get("url_list", []) or []:
            if "playwm" in u:
                candidates.append((f"bit_rate[{i}].play_addr.no_watermark", u.replace("playwm", "play")))
            candidates.append((f"bit_rate[{i}].play_addr", u))

    seen: set[str] = set()
    uniq: list[tuple[str, str]] = []
    for source, u in candidates:
        if not u or u in seen:
            continue
        seen.add(u)
        uniq.append((source, u))
    return uniq


def _looks_like_video_response(resp: requests.Response) -> bool:
    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" in content_type:
        return False
    if any(marker in content_type for marker in ("video/", "octet-stream", "application/octet")):
        return True
    final_host = urlparse(resp.url).netloc.lower()
    final_path = urlparse(resp.url).path.lower()
    return any(_host_matches(final_host, domain) for domain in ("douyinvod.com", "zjcdn.com", "pstatp.com")) or final_path.endswith(".mp4")


def probe_content_length(probe: dict[str, Any]) -> int | None:
    content_range = str(probe.get("content_range") or "")
    m = re.search(r"/(\d+)$", content_range)
    if m:
        return parse_int(m.group(1))
    if probe.get("probe_method") == "range_get":
        return None
    return parse_int(probe.get("content_length"))


def _probe_candidate(
    session: requests.Session,
    candidate_url: str,
    referer: str,
    timeout: int,
) -> dict[str, Any]:
    headers = media_headers(referer)
    for method, request_headers in (
        ("head", headers),
        ("range_get", media_headers(referer, range_probe=True)),
    ):
        attempt: dict[str, Any] = {"probe_method": method}
        try:
            if method == "head":
                resp = session.head(candidate_url, headers=request_headers, allow_redirects=True, timeout=timeout)
            else:
                resp = session.get(candidate_url, headers=request_headers, allow_redirects=True, timeout=timeout, stream=True)
            attempt.update({
                "http": resp.status_code,
                "final_url": resp.url,
                "content_type": resp.headers.get("Content-Type"),
                "content_length": resp.headers.get("Content-Length"),
                "content_range": resp.headers.get("Content-Range"),
            })
            ok = 200 <= resp.status_code < 400 and _looks_like_video_response(resp)
            resp.close()
            if ok:
                attempt["ok"] = True
                return attempt
        except Exception as e:
            attempt["error"] = f"{type(e).__name__}: {e}"
        finally:
            attempt.setdefault("ok", False)
        if method == "head" and attempt.get("http") not in {405, 403, 404, None} and attempt.get("ok"):
            return attempt
    return attempt


def resolve_first_working_video_url(
    session: requests.Session,
    candidates: list[tuple[str, str]],
    referer: str,
    timeout: int,
) -> tuple[str, str, str, int | None, list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    for source, candidate_url in candidates:
        attempt: dict[str, Any] = {"source": source, "url": candidate_url}
        probe = _probe_candidate(session, candidate_url, referer, timeout)
        attempt.update(probe)
        attempts.append(attempt)
        if attempt.get("ok"):
            content_length = probe_content_length(attempt)
            return source, candidate_url, str(attempt["final_url"]), content_length, attempts

    brief = [
        {
            "source": a.get("source"),
            "url": a.get("url"),
            "http": a.get("http"),
            "error": a.get("error"),
            "final_url": a.get("final_url"),
            "probe_method": a.get("probe_method"),
        }
        for a in attempts
    ]
    fallback = next(((source, u) for source, u in candidates if "no_watermark" in source), None)
    if fallback is None and candidates:
        fallback = candidates[0]
    details: dict[str, Any] = {
        "attempts": brief,
        "browser_current_src_recommended": bool(candidates),
    }
    if fallback is not None:
        details["unverified_fallback"] = {"source": fallback[0], "url": fallback[1]}
    raise DouyinResolveError(
        "E_VIDEO_CANDIDATES_UNVERIFIED",
        "video URL candidates were present but none verified as a playable video; browser currentSrc fallback may be required",
        details,
    )


def resolve_douyin(url: str, timeout: int, session: requests.Session | None = None) -> dict[str, Any]:
    if session is None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in {"http", "https"} or not any(_host_matches(host, domain) for domain in ("douyin.com", "iesdouyin.com")):
            raise DouyinResolveError("E_INPUT_DOMAIN_BLOCKED", "input URL is not an allowed Douyin share URL", {"input": url})
        try:
            ensure_public_http_url(url)
        except ValueError as exc:
            raise DouyinResolveError("E_INPUT_NETWORK_BLOCKED", str(exc), {"input": url}) from exc
        session = PublicOnlySession()
    headers = {"User-Agent": MOBILE_UA}
    timings: dict[str, float] = {}
    source_final_url = url
    html = ""

    t0 = time.time()
    if is_note_url(url, url):
        raise DouyinResolveError("E_NOTE_NOT_VIDEO", "Douyin note URL is not a video URL", {"input": url})

    aweme_id = extract_aweme_id(url, url)
    if not aweme_id:
        try:
            r = session.get(url, headers=headers, allow_redirects=True, timeout=timeout)
            r.raise_for_status()
        except Exception as e:
            raise DouyinResolveError("E_INPUT_FETCH_FAILED", "could not fetch input URL", {"input": url, "error": f"{type(e).__name__}: {e}"}) from e
        source_final_url = r.url
        html = r.text
        timings["input_fetch_sec"] = round(time.time() - t0, 3)
        if is_note_url(html, source_final_url):
            raise DouyinResolveError("E_NOTE_NOT_VIDEO", "Douyin note URL is not a video URL", {"input": url, "final_url": source_final_url})
        aweme_id = extract_aweme_id(html, source_final_url)
    else:
        timings["input_fetch_sec"] = 0.0

    if not aweme_id:
        raise DouyinResolveError("E_NO_AWEME_ID", "could not extract aweme id", {"input": url, "final_url": source_final_url})

    share_page = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    t1 = time.time()
    try:
        r2 = session.get(share_page, headers=headers, timeout=timeout)
        r2.raise_for_status()
    except Exception as e:
        raise DouyinResolveError("E_SHARE_PAGE_FETCH_FAILED", "could not fetch iesdouyin share page", {"share_page": share_page, "error": f"{type(e).__name__}: {e}"}) from e
    timings["share_fetch_sec"] = round(time.time() - t1, 3)

    t2 = time.time()
    try:
        router = load_router_data(r2.text)
    except Exception as e:
        raise DouyinResolveError("E_ROUTER_DATA_INVALID", "could not parse window._ROUTER_DATA JSON", {"share_page": share_page, "error": f"{type(e).__name__}: {e}"}) from e
    timings["router_parse_sec"] = round(time.time() - t2, 3)
    if not router:
        raise DouyinResolveError(
            "E_ROUTER_DATA_MISSING",
            "could not find window._ROUTER_DATA",
            {
                "share_page": share_page,
                "html_class": classify_html_without_router(r2.text),
                "html_length": len(r2.text),
            },
        )

    page = router.get("loaderData", {}).get("video_(id)/page", {})
    video_info = page.get("videoInfoRes", {})
    items = video_info.get("item_list", [])
    if not items:
        details = {
            "share_page": share_page,
            "filter_list": video_info.get("filter_list"),
            "status_code": video_info.get("status_code"),
            "status_msg": video_info.get("status_msg"),
        }
        filter_text = json.dumps(details, ensure_ascii=False)
        code = "E_STATUS_SELF_SEE" if "status_self_see" in filter_text else "E_ITEM_LIST_EMPTY"
        raise DouyinResolveError(code, "no item_list in router data", details)

    item = items[0]
    video = item.get("video", {}) or {}
    candidates = iter_video_url_candidates(video)
    if not candidates:
        raise DouyinResolveError("E_NO_VIDEO_CANDIDATES", "no video url candidates in item video data", {"aweme_id": aweme_id, "share_page": share_page})

    t3 = time.time()
    play_source, aweme_play_url, final_cdn_url, content_length, resolve_attempts = resolve_first_working_video_url(
        session, candidates, share_page, timeout
    )
    timings["candidate_probe_sec"] = round(time.time() - t3, 3)
    timings["total_resolve_sec"] = round(time.time() - t0, 3)

    return {
        "kind": "douyin",
        "aweme_id": aweme_id,
        "share_page": share_page,
        "source_final_url": source_final_url,
        "play_source": play_source,
        "aweme_play_url": aweme_play_url,
        "final_cdn_url": final_cdn_url,
        "content_length": content_length,
        "resolve_attempts": resolve_attempts,
        "diagnostics": {
            "timings": timings,
            "candidate_count": len(candidates),
            "attempt_count": len(resolve_attempts),
        },
        "item": item,
    }
