"""Enhanced video collection across YouTube, Bilibili, Douyin, TikTok, and Kuaishou.

Extraction priority:
1. Short-link canonicalization (v.douyin.com, b23.tv, v.kuaishou.com, vm/vt.tiktok.com)
   with CN-direct vs international-proxy routing
2. YouTube Transcript API (with proxy support) when applicable
3. yt-dlp subtitle extraction (--js-runtimes node, platform proxy & optional cookies)
4. CN SSR webpage fallback (Douyin / Kuaishou) for metadata & direct media URL
5. faster-whisper ASR fallback when subtitles are missing (audio-only download -> CPU int8)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup
import requests

from runtime_support import CollectionResult
from .channels._http import DEFAULT_HEADERS, http_get, http_post_json
from .note_generator import generate_note

IOS_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


SUPPORTED_PLATFORMS: dict[str, dict[str, Any]] = {
    "youtube": {
        "domain": "youtube.com",
        "domains": ("youtube.com", "youtu.be", "m.youtube.com"),
        "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"],
    },
    "youtu_be": {
        "domain": "youtu.be",
        "domains": ("youtu.be",),
        "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"],
    },
    "bilibili": {
        "domain": "bilibili.com",
        "domains": ("bilibili.com", "b23.tv", "m.bilibili.com"),
        "subtitle_langs": ["zh-Hans", "zh", "en"],
    },
    "tiktok": {
        "domain": "tiktok.com",
        "domains": ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"),
        "subtitle_langs": ["en", "zh-Hans"],
    },
    "douyin": {
        "domain": "douyin.com",
        "domains": ("douyin.com", "v.douyin.com", "iesdouyin.com"),
        "subtitle_langs": ["zh-Hans", "zh"],
    },
    "kuaishou": {
        "domain": "kuaishou.com",
        "domains": ("kuaishou.com", "v.kuaishou.com", "chenzhongtech.com"),
        "subtitle_langs": ["zh-Hans", "zh"],
    },
}

CN_DIRECT_PLATFORMS = {"bilibili", "douyin", "kuaishou"}
INTL_PROXY_PLATFORMS = {"youtube", "tiktok"}
SHORT_VIDEO_HOSTS = {
    "b23.tv",
    "v.douyin.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "v.kuaishou.com",
}

PLATFORM_COOKIE_ENV = {
    "youtube": ("KMM_YOUTUBE_COOKIES_FILE", "KMM_VIDEO_COOKIES_FILE"),
    "tiktok": ("KMM_TIKTOK_COOKIES_FILE", "KMM_VIDEO_COOKIES_FILE"),
    "douyin": ("KMM_DOUYIN_COOKIES_FILE", "DOUYIN_COOKIE_FILE", "KMM_VIDEO_COOKIES_FILE"),
    "bilibili": ("KMM_BILIBILI_COOKIES_FILE", "KMM_VIDEO_COOKIES_FILE"),
    "kuaishou": ("KMM_KUAISHOU_COOKIES_FILE", "KMM_VIDEO_COOKIES_FILE"),
}

VIDEO_BLOCK_MARKERS = ("安全验证", "验证码", "请登录后", "verify", "captcha", "sign in to confirm")

URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
VTT_TAG_RE = re.compile(r"<[^>]+>")
VTT_TS_LINE_RE = re.compile(
    r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})"
)

_WHISPER_CACHE: dict[str, Any] = {}


def _resolve_proxy_for_platform(platform: str, explicit_proxy: str | None = None) -> str:
    if explicit_proxy is not None:
        return explicit_proxy.strip()
    if platform in CN_DIRECT_PLATFORMS:
        return (os.environ.get("KMM_CN_VIDEO_PROXY") or "").strip()
    return (
        os.environ.get("KMM_VIDEO_PROXY")
        or os.environ.get("KMM_MEDIA_PROXY")
        or os.environ.get("KMM_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or ""
    ).strip()


def _resolve_proxy(explicit_proxy: str | None = None) -> str:
    return _resolve_proxy_for_platform("generic", explicit_proxy)


def _subprocess_env_for_platform(platform: str, resolved_proxy: str) -> dict[str, str]:
    env = os.environ.copy()
    if platform in CN_DIRECT_PLATFORMS and not resolved_proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env.pop(k, None)
    elif resolved_proxy:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[k] = resolved_proxy
    return env


def _resolve_cookies_file(platform: str, cookies_file: str | None = None) -> str:
    if cookies_file:
        p = Path(cookies_file).expanduser()
        if p.is_file():
            return str(p)
    for var_name in PLATFORM_COOKIE_ENV.get(platform, ("KMM_VIDEO_COOKIES_FILE",)):
        cand = (os.environ.get(var_name) or "").strip()
        if cand:
            p = Path(cand).expanduser()
            if p.is_file():
                return str(p)
    return ""


def _ytdlp_prefix() -> list[str]:
    """Resolve yt-dlp executable cleanly even inside minimal systemd PATH environments."""
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    sibling = Path(sys.executable).resolve().parent / "yt-dlp"
    if sibling.is_file():
        return [str(sibling)]
    return [sys.executable, "-m", "yt_dlp"]


def _ffmpeg_bin() -> str:
    """Resolve ffmpeg binary cleanly even inside minimal systemd PATH environments."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for candidate in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(candidate).is_file():
            return candidate
    return ""


def _base_ytdlp_cmd(
    proxy: str | None = None,
    *,
    platform: str = "generic",
    cookies_file: str | None = None,
    use_cookies: bool = True,
) -> list[str]:
    cmd = _ytdlp_prefix()
    ffmpeg_path = _ffmpeg_bin()
    if ffmpeg_path:
        cmd.extend(["--ffmpeg-location", ffmpeg_path])
    resolved = _resolve_proxy_for_platform(platform, proxy)
    if resolved:
        cmd.extend(["--proxy", resolved])
    elif platform in CN_DIRECT_PLATFORMS:
        cmd.extend(["--proxy", ""])
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    if use_cookies:
        ck = _resolve_cookies_file(platform, cookies_file)
        if ck:
            cmd.extend(["--cookies", ck])
    return cmd


def _ts_to_seconds(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def detect_platform(url: str) -> str:
    raw = (url or "").strip().lower()
    host = (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "").lower()
    for platform, info in SUPPORTED_PLATFORMS.items():
        domains = info.get("domains") or (info["domain"],)
        for d in domains:
            if host == d or host.endswith(f".{d}") or (not host and d in raw):
                return "youtube" if platform == "youtu_be" else platform
    return "generic"


def resolve_short_url(url: str, *, platform: str | None = None, proxy: str | None = None) -> str:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in SHORT_VIDEO_HOSTS:
        return url
    plat = platform or detect_platform(url)
    resolved_proxy = _resolve_proxy_for_platform(plat, proxy)
    sess = requests.Session()
    try:
        if plat in CN_DIRECT_PLATFORMS and not resolved_proxy:
            sess.trust_env = False
            proxies = None
        elif resolved_proxy:
            proxies = {"http": resolved_proxy, "https": resolved_proxy}
        else:
            proxies = None
        resp = sess.get(url, headers=DEFAULT_HEADERS, allow_redirects=True, stream=True, timeout=12, proxies=proxies)
        final_url = str(resp.url or url)
        resp.close()
        return final_url if final_url.startswith(("http://", "https://")) else url
    except Exception:
        return url
    finally:
        sess.close()


def _extract_id_from_url(url: str) -> str:
    match = re.search(r"[?&](?:v|photoId)=([^&]+)", url)
    if match:
        return match.group(1)
    for pat in (
        r"/(?:shorts|live|video|short-video|fw/photo|note)/([A-Za-z0-9_-]+)",
        r"/(BV[A-Za-z0-9]+)",
        r"youtu\.be/([A-Za-z0-9_-]+)",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    match = re.search(r"/([^/]+?)(?:\?|$)", url.rstrip("/"))
    if match:
        return match.group(1)
    return url


def _fetch_youtube_oembed(url: str, resolved_proxy: str) -> dict[str, Any] | None:
    oembed_url = f"https://www.youtube.com/oembed?url={url}&format=json"
    try:
        proxies = {"http": resolved_proxy, "https": resolved_proxy} if resolved_proxy else None
        resp = requests.get(oembed_url, headers=DEFAULT_HEADERS, timeout=6, proxies=proxies)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("title"):
                return data
    except Exception:
        pass
    return None


def _ms_to_seconds(raw_val: Any, *, threshold: float = 0.0) -> float | None:
    if raw_val in (None, ""):
        return None
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return None
    return round(val / 1000.0 if val > threshold else val, 2)


def _parse_douyin_payload(rdata: Any) -> tuple[str, str, str, float | None] | None:
    found = _find_first_dict_with_keys(rdata, ("desc", "video"))
    if not found:
        return None
    title = str(found.get("desc") or "").strip()
    author = str(((found.get("author") or {}).get("nickname")) or "").strip()
    direct_media_url = ""
    play_urls = (((found.get("video") or {}).get("play_addr") or {}).get("url_list")) or []
    if play_urls:
        direct_media_url = str(play_urls[0]).replace("playwm", "play")
    duration = _ms_to_seconds((found.get("video") or {}).get("duration"))
    return title, author, direct_media_url, duration


def _extract_douyin_mobile_share(url: str, *, resolved_proxy: str) -> dict[str, Any] | None:
    """Fetch Douyin H5 mobile share page without cookies via Safari iOS impersonation."""
    vid = _extract_id_from_url(url)
    if not vid or not vid.isdigit():
        return None
    share_url = f"https://www.iesdouyin.com/share/video/{vid}/"
    try:
        _code, final_url, html = http_get(
            share_url,
            timeout=15,
            impersonate="safari_ios",
            cookies_file=None,
            proxy=resolved_proxy,
            headers={"User-Agent": IOS_SAFARI_UA, "Referer": "https://www.iesdouyin.com/"},
        )
    except Exception:
        return None

    for pat, unescape in (
        (r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", False),
        (r'<script id="RENDER_DATA"[^>]*>(.*?)</script>', True),
    ):
        match = re.search(pat, html, flags=re.DOTALL)
        if not match:
            continue
        try:
            raw = unquote(match.group(1)) if unescape else match.group(1)
            parsed = _parse_douyin_payload(json.loads(raw))
        except ValueError:
            continue
        if parsed and (parsed[2] or (parsed[0] and len(parsed[0]) >= 4)):
            title, author, direct_media_url, duration = parsed
            return {
                "title": title or final_url,
                "id": vid,
                "uploader": author,
                "duration": duration,
                "description": title,
                "_canonical_url": share_url,
                "_direct_media_url": direct_media_url,
                "_metadata_ok": True,
                "_extraction_error": "",
            }
    return None


def _extract_kuaishou_graphql(
    url: str,
    *,
    cookies_file: str | None,
    resolved_proxy: str,
) -> dict[str, Any] | None:
    """Query Kuaishou visionVideoDetail GraphQL API using authenticated cookies."""
    photo_id = _extract_id_from_url(url)
    ck = _resolve_cookies_file("kuaishou", cookies_file) or None
    if not photo_id or "/" in photo_id or not ck:
        return None
    query = (
        "query visionVideoDetail($photoId: String, $type: String, $page: String, $webPageArea: String) { "
        "visionVideoDetail(photoId: $photoId, type: $type, page: $page, webPageArea: $webPageArea) { "
        "status type author { id name } photo { id duration caption photoUrl coverUrl } } }"
    )
    try:
        payload = http_post_json(
            "https://www.kuaishou.com/graphql",
            json_body={
                "operationName": "visionVideoDetail",
                "variables": {"photoId": photo_id, "page": "detail"},
                "query": query,
            },
            headers={
                "Origin": "https://www.kuaishou.com",
                "Referer": f"https://www.kuaishou.com/short-video/{photo_id}",
            },
            timeout=15,
            impersonate="chrome",
            cookies_file=ck,
            proxy=resolved_proxy,
        )
    except Exception:
        return None

    detail = ((payload or {}).get("data") or {}).get("visionVideoDetail")
    if not isinstance(detail, dict):
        return None
    photo = detail.get("photo") or {}
    if not isinstance(photo, dict):
        return None
    media_url = str(photo.get("photoUrl") or "").strip()
    caption = str(photo.get("caption") or "").strip()
    if not media_url and not caption:
        return None
    author = str(((detail.get("author") or {}).get("name")) or "").strip()
    duration = _ms_to_seconds(photo.get("duration"))
    return {
        "title": caption or url,
        "id": str(photo.get("id") or photo_id),
        "uploader": author,
        "duration": duration,
        "description": caption,
        "_canonical_url": url,
        "_direct_media_url": media_url,
        "_metadata_ok": True,
        "_extraction_error": "",
    }


def _extract_cn_short_video_ssr(
    url: str,
    *,
    platform: str,
    proxy: str | None = None,
    cookies_file: str | None = None,
) -> dict[str, Any] | None:
    """Fallback HTML/SSR/GraphQL/Mobile-Share extraction for Douyin and Kuaishou."""
    resolved_proxy = _resolve_proxy_for_platform(platform, proxy)
    ck = _resolve_cookies_file(platform, cookies_file) or None
    if platform == "douyin":
        mobile_hit = _extract_douyin_mobile_share(url, resolved_proxy=resolved_proxy)
        if mobile_hit is not None:
            return mobile_hit

    referer = "https://www.kuaishou.com/" if platform == "kuaishou" else "https://www.douyin.com/"
    html = ""
    final_url = url
    ssr_exc: str | None = None
    try:
        _code, final_url, html = http_get(
            url,
            timeout=15,
            impersonate=True,
            cookies_file=ck,
            proxy=resolved_proxy,
            headers={"Referer": referer},
        )
    except Exception as exc:
        ssr_exc = str(exc)

    title = ""
    author = ""
    description = ""
    direct_media_url = ""
    duration: float | None = None

    # Parse Douyin _ROUTER_DATA or RENDER_DATA
    if platform == "douyin" and html:
        router_m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, flags=re.DOTALL)
        if router_m:
            try:
                parsed = _parse_douyin_payload(json.loads(router_m.group(1)))
                if parsed:
                    title, author, direct_media_url, duration = parsed
                    description = title
            except ValueError:
                pass
        render_m = re.search(r'<script id="RENDER_DATA"[^>]*>(.*?)</script>', html, flags=re.DOTALL)
        if not title and render_m:
            try:
                parsed = _parse_douyin_payload(json.loads(unquote(render_m.group(1))))
                if parsed:
                    title, author, direct_media_url, duration = parsed
                    description = title
            except ValueError:
                pass

    # Parse Kuaishou __APOLLO_STATE__ or __INITIAL_STATE__
    if platform == "kuaishou" and html:
        for pat in (
            r"window\.__APOLLO_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>",
            r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>",
        ):
            m = re.search(pat, html, flags=re.DOTALL)
            if not m:
                continue
            try:
                kdata = json.loads(m.group(1))
                found = _find_first_dict_with_keys(kdata, ("caption", "photoUrl")) or _find_first_dict_with_keys(
                    kdata, ("caption", "mp4Url")
                )
                if found:
                    title = str(found.get("caption") or "").strip()
                    description = title
                    author = str(found.get("userName") or ((found.get("author") or {}).get("name")) or "").strip()
                    direct_media_url = str(found.get("photoUrl") or found.get("mp4Url") or "").strip()
                    if found.get("duration"):
                        dur_val = float(found["duration"])
                        duration = round(dur_val / 1000.0 if dur_val > 3600 else dur_val, 2)
                    break
            except ValueError:
                continue

    # Generic OpenGraph fallback
    if html:
        soup = BeautifulSoup(html, "html.parser")
        if not title:
            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                title = str(og_title["content"]).strip()
        if not description:
            og_desc = soup.find("meta", attrs={"property": "og:description"})
            if og_desc and og_desc.get("content"):
                description = str(og_desc["content"]).strip()
        if not direct_media_url:
            og_vid = soup.find("meta", attrs={"property": "og:video:url"}) or soup.find("meta", attrs={"property": "og:video"})
            if og_vid and og_vid.get("content"):
                direct_media_url = str(og_vid["content"]).strip()
        page_txt = soup.get_text(" ", strip=True)
    else:
        page_txt = ""

    if platform == "kuaishou" and not direct_media_url:
        gql_hit = _extract_kuaishou_graphql(final_url, cookies_file=ck, resolved_proxy=resolved_proxy)
        if gql_hit is not None:
            return gql_hit

    if ssr_exc and not html:
        return {"title": url, "id": _extract_id_from_url(url), "_metadata_ok": False, "_extraction_error": ssr_exc}

    if not direct_media_url and (not title or len(title) < 4) and any(m in page_txt.lower() for m in VIDEO_BLOCK_MARKERS):
        return {
            "title": f"{platform} verification required",
            "id": _extract_id_from_url(final_url),
            "_canonical_url": final_url,
            "_metadata_ok": False,
            "_extraction_error": f"{platform}_verification_or_cookie_required",
        }

    ok = bool(direct_media_url or (title and len(title) >= 4))
    return {
        "title": title or final_url,
        "id": _extract_id_from_url(final_url),
        "uploader": author,
        "duration": duration,
        "description": description,
        "_canonical_url": final_url,
        "_direct_media_url": direct_media_url,
        "_metadata_ok": ok,
        "_extraction_error": "" if ok else f"{platform}_metadata_not_found",
    }


def _find_first_dict_with_keys(obj: Any, required_keys: tuple[str, ...]) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if all(k in obj and obj[k] for k in required_keys):
            return obj
        for val in obj.values():
            hit = _find_first_dict_with_keys(val, required_keys)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for item in obj:
            hit = _find_first_dict_with_keys(item, required_keys)
            if hit is not None:
                return hit
    return None


def extract_metadata(url: str, *, proxy: str | None = None, cookies_file: str | None = None) -> dict[str, Any]:
    platform = detect_platform(url)
    canonical_url = resolve_short_url(url, platform=platform, proxy=proxy)
    resolved_proxy = _resolve_proxy_for_platform(platform, proxy)
    sub_env = _subprocess_env_for_platform(platform, resolved_proxy)

    last_err = ""
    if platform != "kuaishou":
        attempts = [
            (
                _base_ytdlp_cmd(proxy, platform=platform, cookies_file=cookies_file, use_cookies=True)
                + ["--dump-single-json", "--no-playlist", "--no-warnings", canonical_url],
                50,
            )
        ]
        # On YouTube, try client fallback without cookies if first run hits bot/cookie wall.
        if platform == "youtube":
            attempts.append(
                (
                    _base_ytdlp_cmd(proxy, platform=platform, cookies_file=None, use_cookies=False)
                    + [
                        "--extractor-args",
                        "youtube:player_client=tv,ios,web",
                        "--dump-single-json",
                        "--no-playlist",
                        "--no-warnings",
                        canonical_url,
                    ],
                    20,
                )
            )
        saw_yt_bot_check = False
        for cmd, cmd_timeout in attempts:
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=cmd_timeout, env=sub_env)
                if result.returncode == 0 and result.stdout.strip():
                    for line in result.stdout.strip().splitlines():
                        if line.startswith("{"):
                            data = json.loads(line)
                            data["_metadata_ok"] = True
                            data["_canonical_url"] = canonical_url
                            data["_platform"] = platform
                            return data
                err_txt = (result.stderr or result.stdout or "").strip()[:300]
                if "sign in to confirm" in err_txt.lower() or "not a bot" in err_txt.lower():
                    saw_yt_bot_check = True
                if err_txt:
                    last_err = err_txt
            except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
                if not saw_yt_bot_check:
                    last_err = str(exc)[:300]
                if isinstance(exc, FileNotFoundError):
                    break
        if saw_yt_bot_check:
            last_err = "youtube_bot_check_requires_cookies_or_residential_ip"

    if platform in {"douyin", "kuaishou"}:
        ssr_meta = _extract_cn_short_video_ssr(
            canonical_url,
            platform=platform,
            proxy=proxy,
            cookies_file=cookies_file,
        )
        if ssr_meta:
            ssr_meta["_platform"] = platform
            return ssr_meta

    oembed_title = url
    oembed_uploader = ""
    if platform == "youtube" and ("sign in" in last_err.lower() or "bot" in last_err.lower()):
        last_err = "youtube_bot_check_requires_cookies_or_residential_ip"
        oembed = _fetch_youtube_oembed(canonical_url, resolved_proxy)
        if oembed:
            oembed_title = str(oembed.get("title") or url)
            oembed_uploader = str(oembed.get("author_name") or "")

    return {
        "title": oembed_title,
        "id": _extract_id_from_url(canonical_url),
        "uploader": oembed_uploader,
        "_canonical_url": canonical_url,
        "_platform": platform,
        "_metadata_ok": False,
        "_extraction_error": last_err,
    }


def _parse_vtt(vtt_text: str) -> list[dict[str, Any]]:
    subtitles: list[dict[str, Any]] = []
    lines = vtt_text.splitlines()
    i = 0
    last_text = ""
    while i < len(lines):
        line = lines[i].strip()
        ts_match = VTT_TS_LINE_RE.search(line)
        if ts_match:
            start_str, end_str = ts_match.group(1), ts_match.group(2)
            text_lines: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip():
                cleaned = VTT_TAG_RE.sub("", lines[i]).strip()
                if cleaned:
                    text_lines.append(cleaned)
                i += 1
            joined = re.sub(r"\s+", " ", " ".join(text_lines)).strip()
            if joined and joined != last_text:
                subtitles.append(
                    {
                        "start": round(_ts_to_seconds(start_str), 2),
                        "end": round(_ts_to_seconds(end_str), 2),
                        "start_str": start_str,
                        "end_str": end_str,
                        "text": joined,
                    }
                )
                last_text = joined
        i += 1
    return subtitles


def _extract_youtube_transcript_api(url: str, languages: list[str], *, proxy: str | None = None) -> list[dict[str, Any]]:
    platform = detect_platform(url)
    if platform != "youtube":
        return []
    video_id = _extract_id_from_url(url)
    if not video_id or "/" in video_id:
        return []
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return []

    resolved_proxy = _resolve_proxy_for_platform("youtube", proxy)
    proxy_config = None
    if resolved_proxy:
        try:
            from youtube_transcript_api.proxies import GenericProxyConfig

            proxy_config = GenericProxyConfig(http_url=resolved_proxy, https_url=resolved_proxy)
        except Exception:
            proxy_config = None

    try:
        api = YouTubeTranscriptApi(proxy_config=proxy_config) if proxy_config is not None else YouTubeTranscriptApi()
        fetched = api.fetch(video_id, languages=languages)
        segments: list[dict[str, Any]] = []
        for entry in fetched:
            text = (getattr(entry, "text", None) or (entry.get("text") if isinstance(entry, dict) else "") or "").strip()
            if not text:
                continue
            start = float(getattr(entry, "start", None) if not isinstance(entry, dict) else entry.get("start", 0.0) or 0.0)
            dur = float(getattr(entry, "duration", None) if not isinstance(entry, dict) else entry.get("duration", 0.0) or 0.0)
            segments.append({"start": round(start, 2), "end": round(start + dur, 2), "text": text})
        return segments
    except Exception:
        return []


def extract_subtitles(
    url: str,
    languages: list[str] | None = None,
    *,
    proxy: str | None = None,
    cookies_file: str | None = None,
) -> list[dict[str, Any]]:
    langs = languages or ["zh-Hans", "zh", "en"]
    platform = detect_platform(url)
    yt_api_segments = _extract_youtube_transcript_api(url, langs, proxy=proxy)
    if yt_api_segments:
        return yt_api_segments
    if platform == "kuaishou" or (platform == "douyin" and not _resolve_cookies_file("douyin", cookies_file)):
        return []

    resolved_proxy = _resolve_proxy_for_platform(platform, proxy)
    sub_env = _subprocess_env_for_platform(platform, resolved_proxy)
    try:
        with tempfile.TemporaryDirectory(prefix="kmm-subs-") as tmpdir:
            cmd = _base_ytdlp_cmd(proxy, platform=platform, cookies_file=cookies_file) + [
                "--write-sub",
                "--write-auto-sub",
                "--sub-lang",
                ",".join(langs),
                "--sub-format",
                "vtt",
                "--skip-download",
                "--no-playlist",
                "-o",
                f"{tmpdir}/sub.%(ext)s",
                url,
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=sub_env)
            vtts = sorted(Path(tmpdir).rglob("*.vtt"))
            for lang in langs:
                for vf in vtts:
                    if f".{lang}." in vf.name:
                        return _parse_vtt(vf.read_text(encoding="utf-8", errors="replace"))
            if vtts:
                return _parse_vtt(vtts[0].read_text(encoding="utf-8", errors="replace"))
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return []


def _get_whisper_model(model_size: str):
    model = _WHISPER_CACHE.get(model_size)
    if model is not None:
        return model
    from faster_whisper import WhisperModel

    try:
        model = WhisperModel(model_size, device="cpu", compute_type="int8", local_files_only=True)
    except Exception:
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
    _WHISPER_CACHE[model_size] = model
    return model


def _decode_audio_pcm(audio_path: Path) -> Any:
    """Decode audio/video file to 16kHz float32 numpy array via ffmpeg, bypassing PyAV kwarg mismatch."""
    ffmpeg_bin = _ffmpeg_bin()
    if not ffmpeg_bin:
        return str(audio_path)
    try:
        import numpy as np
    except ImportError:
        return str(audio_path)

    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(audio_path),
                "-f",
                "f32le",
                "-acodec",
                "pcm_f32le",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-",
            ],
            capture_output=True,
            timeout=120,
        )
        if proc.returncode == 0 and proc.stdout:
            return np.frombuffer(proc.stdout, dtype=np.float32)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return str(audio_path)


def _stream_chunks_to_file(chunks: Any, dest: Path, limit_bytes: int = 150 * 1024 * 1024) -> None:
    total = 0
    with dest.open("wb") as fh:
        for chunk in chunks:
            if not chunk:
                continue
            total += len(chunk)
            if total > limit_bytes:
                break
            fh.write(chunk)


def _download_direct_media_for_asr(direct_media_url: str, platform: str, tmpdir: str, proxy: str | None) -> Path | None:
    resolved_proxy = _resolve_proxy_for_platform(platform, proxy)
    video_path = Path(tmpdir) / "source.mp4"
    audio_path = Path(tmpdir) / "audio.mp3"
    headers = dict(DEFAULT_HEADERS)
    if platform == "douyin":
        headers["User-Agent"] = IOS_SAFARI_UA
        headers["Referer"] = "https://www.iesdouyin.com/"
    elif platform == "kuaishou":
        headers["Referer"] = "https://www.kuaishou.com/"

    downloaded = False
    try:
        from curl_cffi import requests as cffi_requests  # type: ignore

        cffi_kwargs: dict[str, Any] = {
            "headers": headers,
            "stream": True,
            "timeout": 60,
            "impersonate": "safari_ios" if platform == "douyin" else "chrome",
        }
        if platform in CN_DIRECT_PLATFORMS and not resolved_proxy:
            cffi_kwargs["proxies"] = {"http": "", "https": ""}
        elif resolved_proxy:
            cffi_kwargs["proxies"] = {"http": resolved_proxy, "https": resolved_proxy}
        cffi_resp = cffi_requests.get(direct_media_url, **cffi_kwargs)
        try:
            cffi_resp.raise_for_status()
            _stream_chunks_to_file(cffi_resp.iter_content(chunk_size=65536), video_path)
            downloaded = True
        finally:
            try:
                cffi_resp.close()
            except Exception:
                pass
    except Exception:
        pass

    if not downloaded:
        sess = requests.Session()
        try:
            if platform in CN_DIRECT_PLATFORMS and not resolved_proxy:
                sess.trust_env = False
                proxies = None
            elif resolved_proxy:
                proxies = {"http": resolved_proxy, "https": resolved_proxy}
            else:
                proxies = None
            with sess.get(direct_media_url, headers=headers, stream=True, timeout=60, proxies=proxies) as resp:
                resp.raise_for_status()
                _stream_chunks_to_file(resp.iter_content(chunk_size=65536), video_path)
        except Exception:
            return None
        finally:
            sess.close()

    if not video_path.exists() or video_path.stat().st_size == 0:
        return None
    ffmpeg_bin = _ffmpeg_bin() or "ffmpeg"
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-f", "mp3", str(audio_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 0:
            return audio_path
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return video_path


def transcribe_video_asr(
    url: str,
    *,
    model_size: str | None = None,
    proxy: str | None = None,
    platform: str | None = None,
    direct_media_url: str | None = None,
    cookies_file: str | None = None,
) -> list[dict[str, Any]]:
    """Fallback speech-to-text via yt-dlp/direct audio extraction + faster-whisper."""
    try:
        model = _get_whisper_model(model_size or os.environ.get("KMM_WHISPER_MODEL", "small"))
    except ImportError:
        return []

    plat = platform or detect_platform(url)
    resolved_proxy = _resolve_proxy_for_platform(plat, proxy)
    sub_env = _subprocess_env_for_platform(plat, resolved_proxy)

    try:
        with tempfile.TemporaryDirectory(prefix="kmm-asr-") as tmpdir:
            audio_file: Path | None = None
            skip_ytdlp = (plat == "kuaishou") or (
                plat == "douyin" and bool(direct_media_url) and not _resolve_cookies_file("douyin", cookies_file)
            )
            if not skip_ytdlp:
                audio_tpl = f"{tmpdir}/audio.%(ext)s"
                cmd = _base_ytdlp_cmd(proxy, platform=plat, cookies_file=cookies_file) + [
                    "-f",
                    "bestaudio/best",
                    "--max-filesize",
                    "150M",
                    "--no-playlist",
                    "-o",
                    audio_tpl,
                    url,
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=sub_env)
                if proc.returncode == 0:
                    files = [p for p in Path(tmpdir).iterdir() if p.is_file()]
                    if files:
                        audio_file = files[0]

            if audio_file is None and direct_media_url:
                audio_file = _download_direct_media_for_asr(direct_media_url, plat, tmpdir, proxy)

            if audio_file is None:
                return []

            audio_input = _decode_audio_pcm(audio_file)
            try:
                segments_iter, _info = model.transcribe(audio_input, vad_filter=True)
            except TypeError:
                return []
            out: list[dict[str, Any]] = []
            for seg in segments_iter:
                text = (seg.text or "").strip()
                if text:
                    out.append(
                        {
                            "start": round(float(seg.start), 2),
                            "end": round(float(seg.end), 2),
                            "text": text,
                        }
                    )
            return out
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []


def _extract_description_links(description: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    links: list[dict[str, str]] = []
    for match in URL_IN_TEXT_RE.finditer(description or ""):
        u = match.group(0).rstrip(".,;:")
        if u not in seen:
            seen.add(u)
            links.append({"url": u, "text": ""})
    return links[:20]


def fetch_video_material(
    url: str,
    *,
    extract_subtitles_flag: bool = True,
    use_asr: bool = True,
    include_keyframes: bool = False,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Fetch video metadata, full timestamped subtitles/ASR, and optional keyframe OCR without generating a note."""
    metadata = extract_metadata(url, proxy=proxy)
    platform = str(metadata.get("_platform") or detect_platform(url))
    canonical_url = str(metadata.get("_canonical_url") or url)
    video_id = metadata.get("id") or _extract_id_from_url(canonical_url)
    title = (metadata.get("title") or f"video-{video_id}").strip()
    description = str(metadata.get("description") or "").strip()
    outbound_links = _extract_description_links(description)
    direct_media_url = str(metadata.get("_direct_media_url") or "").strip()

    segments: list[dict[str, Any]] = []
    transcript_method = "none"
    if extract_subtitles_flag:
        langs = SUPPORTED_PLATFORMS.get(platform, {}).get("subtitle_langs", ["zh-Hans", "zh", "en"])
        segments = extract_subtitles(canonical_url, languages=langs, proxy=proxy)
        if segments:
            transcript_method = "subtitles"
        elif use_asr and (metadata.get("_metadata_ok") or direct_media_url):
            if direct_media_url:
                segments = transcribe_video_asr(
                    canonical_url,
                    proxy=proxy,
                    platform=platform,
                    direct_media_url=direct_media_url,
                )
            else:
                segments = transcribe_video_asr(canonical_url, proxy=proxy)
            if segments:
                transcript_method = "asr"

    transcript = "\n".join(seg.get("text", "") for seg in segments if isinstance(seg, dict)).strip()
    timeline_chunks: list[dict[str, Any]] = []
    if include_keyframes and metadata.get("_metadata_ok"):
        try:
            from .scene_detector import extract_remote_video_timeline

            resolved_proxy = _resolve_proxy_for_platform(platform, proxy)
            timeline_chunks = extract_remote_video_timeline(
                canonical_url,
                transcript=transcript,
                segments=segments,
                proxy=resolved_proxy,
                platform=platform,
            )
        except Exception:
            timeline_chunks = []

    parts = [
        f"Source: {canonical_url}",
        f"Platform: {platform}",
        f"Uploader: {metadata.get('uploader', 'unknown')}",
        f"Duration: {metadata.get('duration', 'unknown')}",
    ]
    if description:
        parts.append(f"\n--- Description ---\n{description[:4000]}")
    if transcript:
        parts.append(f"\n--- Transcript ({transcript_method}, {len(segments)} segments) ---\n{transcript}")
    if timeline_chunks:
        frame_lines = [
            f"[{c.get('timestamp', '00:00:00')}] OCR: {c['ocr_text']}"
            for c in timeline_chunks
            if c.get("ocr_text")
        ]
        if frame_lines:
            parts.append("\n--- Keyframe OCR ---\n" + "\n".join(frame_lines))

    body = "\n".join(parts).strip()
    extractor = f"yt-dlp+{transcript_method}" if transcript_method != "none" else "yt-dlp"
    return {
        "title": title,
        "content": body,
        "transcript": transcript,
        "segments": segments,
        "timeline_chunks": timeline_chunks,
        "source_type": "video",
        "source_ref": canonical_url,
        "extractor": extractor,
        "metadata": {
            "platform": platform,
            "video_id": video_id,
            "duration": metadata.get("duration"),
            "uploader": metadata.get("uploader", ""),
            "subtitle_count": len(segments),
            "transcript_method": transcript_method,
            "transcript_chars": len(transcript),
            "outbound_links": outbound_links,
            "timeline_chunk_count": len(timeline_chunks),
            "_metadata_ok": bool(metadata.get("_metadata_ok")),
            "extraction_error": str(metadata.get("_extraction_error") or ""),
        },
    }


def enhanced_collect_video(
    url: str,
    extract_subtitles_flag: bool = True,
    *,
    use_asr: bool = True,
    include_keyframes: bool = False,
    proxy: str | None = None,
) -> CollectionResult:
    extracted = fetch_video_material(
        url,
        extract_subtitles_flag=extract_subtitles_flag,
        use_asr=use_asr,
        include_keyframes=include_keyframes,
        proxy=proxy,
    )
    note = generate_note(
        {
            "title": extracted["title"],
            "content": extracted["content"],
            "source_type": "video",
            "source_ref": extracted["source_ref"],
            "metadata": extracted["metadata"],
        },
        template="video",
    )
    return CollectionResult(
        source_type="video",
        title=extracted["title"],
        content_preview=extracted["content"][:500],
        url=url,
        note_path=note["note_path"],
        gbrain_slug=note["note_id"],
        extractor=extracted["extractor"],
        metadata=extracted["metadata"],
        subtitles=[s.get("text", "") for s in extracted["segments"] if isinstance(s, dict)],
    )


def collect_video(url: str, strategy: str = "auto") -> CollectionResult:
    return enhanced_collect_video(
        url,
        extract_subtitles_flag=(strategy != "metadata_only"),
        include_keyframes=(strategy in {"full", "keyframes"}),
    )
