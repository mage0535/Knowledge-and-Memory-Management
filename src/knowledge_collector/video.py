"""Enhanced video collection across YouTube, Bilibili, Douyin, TikTok, and Kuaishou."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any
from urllib.parse import quote, unquote, urlparse

from bs4 import BeautifulSoup

from runtime_support import CollectionResult
from .channels._http import DEFAULT_HEADERS, get_pooled_session, http_get, http_post_json, validate_public_url
from .note_generator import generate_note

IOS_SAFARI_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

SUPPORTED_PLATFORMS: dict[str, dict[str, Any]] = {
    "youtube": {"domain": "youtube.com", "domains": ("youtube.com", "youtu.be", "m.youtube.com"), "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"]},
    "youtu_be": {"domain": "youtu.be", "domains": ("youtu.be",), "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"]},
    "bilibili": {"domain": "bilibili.com", "domains": ("bilibili.com", "b23.tv", "m.bilibili.com"), "subtitle_langs": ["zh-Hans", "zh", "en"]},
    "tiktok": {"domain": "tiktok.com", "domains": ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"), "subtitle_langs": ["en", "zh-Hans"]},
    "douyin": {"domain": "douyin.com", "domains": ("douyin.com", "v.douyin.com", "iesdouyin.com"), "subtitle_langs": ["zh-Hans", "zh"]},
    "kuaishou": {"domain": "kuaishou.com", "domains": ("kuaishou.com", "v.kuaishou.com", "chenzhongtech.com"), "subtitle_langs": ["zh-Hans", "zh"]},
}

CN_DIRECT_PLATFORMS = {"bilibili", "douyin", "kuaishou"}
INTL_PROXY_PLATFORMS = {"youtube", "tiktok"}
SHORT_VIDEO_HOSTS = {"b23.tv", "v.douyin.com", "vm.tiktok.com", "vt.tiktok.com", "v.kuaishou.com"}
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
VTT_TS_LINE_RE = re.compile(r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})")
_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

_WHISPER_LOCK = threading.Lock()
_WHISPER_CACHE: dict[str, Any] = {}


def _resolve_proxy_for_platform(platform: str, explicit_proxy: str | None = None) -> str:
    if explicit_proxy is not None:
        return explicit_proxy.strip()
    if platform in CN_DIRECT_PLATFORMS:
        return (os.environ.get("KMM_CN_VIDEO_PROXY") or "").strip()
    return next(((os.environ.get(k) or "").strip() for k in ("KMM_VIDEO_PROXY", "KMM_MEDIA_PROXY", "KMM_PROXY", "HTTPS_PROXY", "https_proxy") if (os.environ.get(k) or "").strip()), "")


def _resolve_proxy(explicit_proxy: str | None = None) -> str:
    return _resolve_proxy_for_platform("generic", explicit_proxy)


def _subprocess_env_for_platform(platform: str, resolved_proxy: str) -> dict[str, str]:
    env = os.environ.copy()
    if platform in CN_DIRECT_PLATFORMS and not resolved_proxy:
        for k in _PROXY_ENV_KEYS:
            env.pop(k, None)
    elif resolved_proxy:
        for k in _PROXY_ENV_KEYS:
            env[k] = resolved_proxy
    return env


def _resolve_cookies_file(platform: str, cookies_file: str | None = None) -> str:
    for cand in (cookies_file, *(os.environ.get(v) or "" for v in PLATFORM_COOKIE_ENV.get(platform, ("KMM_VIDEO_COOKIES_FILE",)))):
        if cand and cand.strip() and (p := Path(cand.strip()).expanduser()).is_file():
            return str(p)
    return ""


def _ytdlp_prefix() -> list[str]:
    return [exe] if (exe := shutil.which("yt-dlp")) else ([str(s)] if (s := Path(sys.executable).resolve().parent / "yt-dlp").is_file() else [sys.executable, "-m", "yt_dlp"])


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or next((c for c in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg") if Path(c).is_file()), "")


def _base_ytdlp_cmd(proxy: str | None = None, *, platform: str = "generic", cookies_file: str | None = None, use_cookies: bool = True) -> list[str]:
    cmd = _ytdlp_prefix() + (["--ffmpeg-location", ff] if (ff := _ffmpeg_bin()) else [])
    if resolved := _resolve_proxy_for_platform(platform, proxy):
        cmd.extend(["--proxy", resolved])
    elif platform in CN_DIRECT_PLATFORMS:
        cmd.extend(["--proxy", ""])
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    if use_cookies and (ck := _resolve_cookies_file(platform, cookies_file)):
        cmd.extend(["--cookies", ck])
    return cmd


def _ts_to_seconds(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    return (int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])) if len(parts) == 3 else (int(parts[0]) * 60 + float(parts[1]) if len(parts) == 2 else float(parts[0]))


def detect_platform(url: str) -> str:
    raw = (url or "").strip().lower()
    host = (urlparse(raw if "://" in raw else f"https://{raw}").hostname or "").lower()
    for platform, info in SUPPORTED_PLATFORMS.items():
        if any(host == d or host.endswith(f".{d}") or (not host and d in raw) for d in (info.get("domains") or (info["domain"],))):
            return "youtube" if platform == "youtu_be" else platform
    return "generic"


def resolve_short_url(url: str, *, platform: str | None = None, proxy: str | None = None) -> str:
    validate_public_url(url, check_dns=False)
    host = (urlparse((url or "").strip()).hostname or "").lower()
    if host not in SHORT_VIDEO_HOSTS:
        return url
    plat = platform or detect_platform(url)
    rp = _resolve_proxy_for_platform(plat, proxy)
    sess = requests.Session()
    try:
        if plat in CN_DIRECT_PLATFORMS and not rp:
            sess.trust_env = False
            proxies = None
        else:
            proxies = {"http": rp, "https": rp} if rp else None
        resp = sess.get(url, headers=DEFAULT_HEADERS, allow_redirects=True, stream=True, timeout=12, proxies=proxies)
        final_url = str(resp.url or url)
        resp.close()
        validate_public_url(final_url)
        return final_url
    except Exception:
        return url
    finally:
        sess.close()


def _extract_id_from_url(url: str) -> str:
    for pat in (r"[?&](?:v|photoId)=([^&]+)", r"/(?:shorts|live|video|short-video|fw/photo|note)/([A-Za-z0-9_-]+)", r"/(BV[A-Za-z0-9]+)", r"youtu\.be/([A-Za-z0-9_-]+)", r"/([^/]+?)(?:\?|$)"):
        if m := re.search(pat, url.rstrip("/") if pat.endswith("$") else url):
            return m.group(1)
    return url


def _fetch_youtube_oembed(url: str, resolved_proxy: str) -> dict[str, Any] | None:
    try:
        oembed_url = f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json"
        validate_public_url(oembed_url, check_dns=False)
        proxies = {"http": resolved_proxy, "https": resolved_proxy} if resolved_proxy else None
        resp = get_pooled_session(force_direct=not bool(resolved_proxy), proxy=resolved_proxy).get(oembed_url, headers=DEFAULT_HEADERS, timeout=6, proxies=proxies)
        if resp.status_code == 200 and isinstance(data := resp.json(), dict) and data.get("title"):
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


def _find_first_dict_with_keys(obj: Any, required_keys: tuple[str, ...]) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if all(k in obj and obj[k] for k in required_keys):
            return obj
        for val in obj.values():
            if (hit := _find_first_dict_with_keys(val, required_keys)) is not None:
                return hit
    elif isinstance(obj, list):
        for item in obj:
            if (hit := _find_first_dict_with_keys(item, required_keys)) is not None:
                return hit
    return None


def _parse_douyin_payload(rdata: Any) -> tuple[str, str, str, float | None] | None:
    if not (found := _find_first_dict_with_keys(rdata, ("desc", "video"))):
        return None
    play_urls = (((found.get("video") or {}).get("play_addr") or {}).get("url_list")) or []
    return (
        str(found.get("desc") or "").strip(),
        str(((found.get("author") or {}).get("nickname")) or "").strip(),
        str(play_urls[0]).replace("playwm", "play") if play_urls else "",
        _ms_to_seconds((found.get("video") or {}).get("duration")),
    )


def _parse_douyin_html_data(html: str) -> tuple[str, str, str, float | None] | None:
    for pat, need_unquote in ((r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", False), (r'<script id="RENDER_DATA"[^>]*>(.*?)</script>', True)):
        if m := re.search(pat, html, flags=re.DOTALL):
            try:
                raw = unquote(m.group(1)) if need_unquote else m.group(1)
                if parsed := _parse_douyin_payload(json.loads(raw)):
                    return parsed
            except ValueError:
                continue
    return None


def _extract_douyin_mobile_share(url: str, *, resolved_proxy: str) -> dict[str, Any] | None:
    if not (vid := _extract_id_from_url(url)) or not vid.isdigit():
        return None
    share_url = f"https://www.iesdouyin.com/share/video/{vid}/"
    try:
        _c, final_url, html = http_get(share_url, timeout=15, impersonate="safari_ios", cookies_file=None, proxy=resolved_proxy, headers={"User-Agent": IOS_SAFARI_UA, "Referer": "https://www.iesdouyin.com/"})
    except Exception:
        return None
    parsed = _parse_douyin_html_data(html)
    if parsed and (parsed[2] or (parsed[0] and len(parsed[0]) >= 4)):
        t, a, mu, dur = parsed
        return {"title": t or final_url, "id": vid, "uploader": a, "duration": dur, "description": t, "_canonical_url": share_url, "_direct_media_url": mu, "_metadata_ok": True, "_extraction_error": ""}
    return None


def _extract_kuaishou_graphql(url: str, *, cookies_file: str | None, resolved_proxy: str) -> dict[str, Any] | None:
    pid, ck = _extract_id_from_url(url), _resolve_cookies_file("kuaishou", cookies_file) or None
    if not pid or "/" in pid or not ck:
        return None
    query = "query visionVideoDetail($photoId: String, $type: String, $page: String, $webPageArea: String) { visionVideoDetail(photoId: $photoId, type: $type, page: $page, webPageArea: $webPageArea) { status type author { id name } photo { id duration caption photoUrl coverUrl } } }"
    try:
        pl = http_post_json("https://www.kuaishou.com/graphql", json_body={"operationName": "visionVideoDetail", "variables": {"photoId": pid, "page": "detail"}, "query": query}, headers={"Origin": "https://www.kuaishou.com", "Referer": f"https://www.kuaishou.com/short-video/{pid}"}, timeout=15, impersonate="chrome", cookies_file=ck, proxy=resolved_proxy)
    except Exception:
        return None
    detail = ((pl or {}).get("data") or {}).get("visionVideoDetail")
    photo = detail.get("photo") if isinstance(detail, dict) else None
    if not isinstance(photo, dict):
        return None
    mu, cap = str(photo.get("photoUrl") or "").strip(), str(photo.get("caption") or "").strip()
    if not mu and not cap:
        return None
    return {"title": cap or url, "id": str(photo.get("id") or pid), "uploader": str(((detail.get("author") or {}).get("name")) or "").strip(), "duration": _ms_to_seconds(photo.get("duration")), "description": cap, "thumbnail": str(photo.get("coverUrl") or "").strip(), "_canonical_url": url, "_direct_media_url": mu, "_metadata_ok": True, "_extraction_error": ""}


def _extract_cn_short_video_ssr(url: str, *, platform: str, proxy: str | None = None, cookies_file: str | None = None) -> dict[str, Any] | None:
    rp = _resolve_proxy_for_platform(platform, proxy)
    ck = _resolve_cookies_file(platform, cookies_file) or None
    if platform == "douyin" and (hit := _extract_douyin_mobile_share(url, resolved_proxy=rp)) is not None:
        return hit
    html, final_url, ssr_exc = "", url, None
    try:
        _c, final_url, html = http_get(url, timeout=15, impersonate=True, cookies_file=ck, proxy=rp, headers={"Referer": f"https://www.{platform}.com/"})
    except Exception as exc:
        ssr_exc = str(exc)

    title = author = description = direct_media_url = ""
    duration: float | None = None
    if platform == "douyin" and html and (parsed := _parse_douyin_html_data(html)):
        title, author, direct_media_url, duration = parsed
        description = title
    elif platform == "kuaishou" and html:
        for pat in (r"window\.__APOLLO_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>"):
            if not (m := re.search(pat, html, flags=re.DOTALL)):
                continue
            try:
                kd = json.loads(m.group(1))
                found = _find_first_dict_with_keys(kd, ("caption", "photoUrl")) or _find_first_dict_with_keys(kd, ("caption", "mp4Url"))
                if found:
                    title = description = str(found.get("caption") or "").strip()
                    author = str(found.get("userName") or ((found.get("author") or {}).get("name")) or "").strip()
                    direct_media_url = str(found.get("photoUrl") or found.get("mp4Url") or "").strip()
                    duration = _ms_to_seconds(found.get("duration"), threshold=3600.0)
                    break
            except ValueError:
                continue

    if not html:
        return {"title": url, "id": _extract_id_from_url(url), "_metadata_ok": False, "_extraction_error": ssr_exc} if ssr_exc else (
            _extract_kuaishou_graphql(final_url, cookies_file=ck, resolved_proxy=rp) if platform == "kuaishou" and not direct_media_url else None
        ) or {"title": final_url, "id": _extract_id_from_url(final_url), "uploader": author, "duration": duration, "description": description, "_canonical_url": final_url, "_direct_media_url": direct_media_url, "_metadata_ok": False, "_extraction_error": f"{platform}_metadata_not_found"}
    soup = BeautifulSoup(html, "html.parser")
    og = lambda prop: (tag["content"].strip() if (tag := soup.find("meta", attrs={"property": prop})) and tag.get("content") else "")
    title, description = title or og("og:title"), description or og("og:description")
    direct_media_url = direct_media_url or og("og:video:url") or og("og:video")
    page_txt = soup.get_text(" ", strip=True)
    if platform == "kuaishou" and not direct_media_url and (gql := _extract_kuaishou_graphql(final_url, cookies_file=ck, resolved_proxy=rp)) is not None:
        return gql
    if not direct_media_url and (not title or len(title) < 4) and any(m in page_txt.lower() for m in VIDEO_BLOCK_MARKERS):
        return {"title": f"{platform} verification required", "id": _extract_id_from_url(final_url), "_canonical_url": final_url, "_metadata_ok": False, "_extraction_error": f"{platform}_verification_or_cookie_required"}
    ok = bool(direct_media_url or (title and len(title) >= 4))
    return {"title": title or final_url, "id": _extract_id_from_url(final_url), "uploader": author, "duration": duration, "description": description, "thumbnail": og("og:image"), "_canonical_url": final_url, "_direct_media_url": direct_media_url, "_metadata_ok": ok, "_extraction_error": "" if ok else f"{platform}_metadata_not_found"}


def extract_metadata(url: str, *, proxy: str | None = None, cookies_file: str | None = None) -> dict[str, Any]:
    plat = detect_platform(url)
    canonical = resolve_short_url(url, platform=plat, proxy=proxy)
    rp = _resolve_proxy_for_platform(plat, proxy)
    sub_env, last_err = _subprocess_env_for_platform(plat, rp), ""

    if plat != "kuaishou":
        attempts = [(_base_ytdlp_cmd(proxy, platform=plat, cookies_file=cookies_file, use_cookies=True) + ["--dump-single-json", "--no-playlist", "--no-warnings", canonical], 50)]
        if plat == "youtube":
            attempts.append((_base_ytdlp_cmd(proxy, platform=plat, cookies_file=None, use_cookies=False) + ["--extractor-args", "youtube:player_client=tv,ios,web", "--dump-single-json", "--no-playlist", "--no-warnings", canonical], 20))
        saw_bot = False
        for cmd, timeout_s in attempts:
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, env=sub_env)
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        if line.startswith("{"):
                            data = json.loads(line)
                            data.update({"_metadata_ok": True, "_canonical_url": canonical, "_platform": plat})
                            return data
                err = (res.stderr or res.stdout or "").strip()[:300]
                if "sign in to confirm" in err.lower() or "not a bot" in err.lower():
                    saw_bot = True
                if err:
                    last_err = err
            except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
                if not saw_bot:
                    last_err = str(exc)[:300]
                if isinstance(exc, FileNotFoundError):
                    break
        if saw_bot:
            last_err = "youtube_bot_check_requires_cookies_or_residential_ip"

    if plat in {"douyin", "kuaishou"} and (ssr := _extract_cn_short_video_ssr(canonical, platform=plat, proxy=proxy, cookies_file=cookies_file)):
        ssr["_platform"] = plat
        return ssr

    oembed_title, oembed_uploader = url, ""
    if plat == "youtube" and ("sign in" in last_err.lower() or "bot" in last_err.lower()):
        last_err = "youtube_bot_check_requires_cookies_or_residential_ip"
        if oem := _fetch_youtube_oembed(canonical, rp):
            oembed_title, oembed_uploader = str(oem.get("title") or url), str(oem.get("author_name") or "")
    return {"title": oembed_title, "id": _extract_id_from_url(canonical), "uploader": oembed_uploader, "_canonical_url": canonical, "_platform": plat, "_metadata_ok": False, "_extraction_error": last_err}


def _parse_vtt(vtt_text: str) -> list[dict[str, Any]]:
    subs, lines, i, last_text = [], vtt_text.splitlines(), 0, ""
    while i < len(lines):
        if m := VTT_TS_LINE_RE.search(lines[i].strip()):
            i += 1
            buf = []
            while i < len(lines) and lines[i].strip():
                if cleaned := VTT_TAG_RE.sub("", lines[i]).strip():
                    buf.append(cleaned)
                i += 1
            joined = re.sub(r"\s+", " ", " ".join(buf)).strip()
            if joined and joined != last_text:
                subs.append({"start": round(_ts_to_seconds(m.group(1)), 2), "end": round(_ts_to_seconds(m.group(2)), 2), "start_str": m.group(1), "end_str": m.group(2), "text": joined})
                last_text = joined
        i += 1
    return subs


def _extract_youtube_transcript_api(url: str, languages: list[str], *, proxy: str | None = None) -> list[dict[str, Any]]:
    if detect_platform(url) != "youtube" or not (vid := _extract_id_from_url(url)) or "/" in vid:
        return []
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return []
    proxy_cfg = None
    if rp := _resolve_proxy_for_platform("youtube", proxy):
        try:
            from youtube_transcript_api.proxies import GenericProxyConfig
            proxy_cfg = GenericProxyConfig(http_url=rp, https_url=rp)
        except Exception:
            pass
    try:
        api = YouTubeTranscriptApi(proxy_config=proxy_cfg) if proxy_cfg is not None else YouTubeTranscriptApi()
        out = []
        for e in api.fetch(vid, languages=languages):
            if txt := (getattr(e, "text", None) or (e.get("text") if isinstance(e, dict) else "") or "").strip():
                st = float(getattr(e, "start", None) if not isinstance(e, dict) else e.get("start", 0.0) or 0.0)
                dur = float(getattr(e, "duration", None) if not isinstance(e, dict) else e.get("duration", 0.0) or 0.0)
                out.append({"start": round(st, 2), "end": round(st + dur, 2), "text": txt})
        return out
    except Exception:
        return []


def extract_subtitles(url: str, languages: list[str] | None = None, *, proxy: str | None = None, cookies_file: str | None = None) -> list[dict[str, Any]]:
    langs, plat = languages or ["zh-Hans", "zh", "en"], detect_platform(url)
    if yt_segs := _extract_youtube_transcript_api(url, langs, proxy=proxy):
        return yt_segs
    if plat == "kuaishou" or (plat == "douyin" and not _resolve_cookies_file("douyin", cookies_file)):
        return []
    sub_env = _subprocess_env_for_platform(plat, _resolve_proxy_for_platform(plat, proxy))
    try:
        with tempfile.TemporaryDirectory(prefix="kmm-subs-") as tmpdir:
            cmd = _base_ytdlp_cmd(proxy, platform=plat, cookies_file=cookies_file) + ["--write-sub", "--write-auto-sub", "--sub-lang", ",".join(langs), "--sub-format", "vtt", "--skip-download", "--no-playlist", "-o", f"{tmpdir}/sub.%(ext)s", url]
            subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=sub_env)
            vtts = sorted(Path(tmpdir).rglob("*.vtt"))
            if chosen := next((vf for lang in langs for vf in vtts if f".{lang}." in vf.name), vtts[0] if vtts else None):
                return _parse_vtt(chosen.read_text(encoding="utf-8", errors="replace"))
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return []


def _get_whisper_model(model_size: str):
    with _WHISPER_LOCK:
        if (model := _WHISPER_CACHE.get(model_size)) is not None:
            return model
        from faster_whisper import WhisperModel
        try:
            model = WhisperModel(model_size, device="cpu", compute_type="int8", local_files_only=True)
        except Exception:
            model = WhisperModel(model_size, device="cpu", compute_type="int8")
        _WHISPER_CACHE[model_size] = model
        return model


def _decode_audio_pcm(audio_path: Path) -> Any:
    if not (ffmpeg_bin := _ffmpeg_bin()):
        return str(audio_path)
    try:
        import numpy as np
        proc = subprocess.run([ffmpeg_bin, "-y", "-i", str(audio_path), "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", "16000", "-"], capture_output=True, timeout=120)
        return np.frombuffer(proc.stdout, dtype=np.float32) if proc.returncode == 0 and proc.stdout else str(audio_path)
    except (ImportError, FileNotFoundError, subprocess.TimeoutExpired, OSError):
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
    validate_public_url(direct_media_url)
    rp = _resolve_proxy_for_platform(platform, proxy)
    video_path, audio_path = Path(tmpdir) / "source.mp4", Path(tmpdir) / "audio.mp3"
    headers = dict(DEFAULT_HEADERS)
    if platform == "douyin":
        headers.update({"User-Agent": IOS_SAFARI_UA, "Referer": "https://www.iesdouyin.com/"})
    elif platform == "kuaishou":
        headers["Referer"] = "https://www.kuaishou.com/"

    downloaded = False
    for via_cffi in (True, False):
        if downloaded:
            break
        try:
            if via_cffi:
                from curl_cffi import requests as cffi_requests  # type: ignore
                px = {"http": "", "https": ""} if (platform in CN_DIRECT_PLATFORMS and not rp) else ({"http": rp, "https": rp} if rp else None)
                resp = cffi_requests.get(direct_media_url, headers=headers, stream=True, timeout=60, impersonate="safari_ios" if platform == "douyin" else "chrome", **({"proxies": px} if px is not None else {}))
            else:
                sess = requests.Session()
                sess.trust_env = not (platform in CN_DIRECT_PLATFORMS and not rp)
                px = None if not sess.trust_env else ({"http": rp, "https": rp} if rp else None)
                resp = sess.get(direct_media_url, headers=headers, stream=True, timeout=60, proxies=px)
            try:
                resp.raise_for_status()
                _stream_chunks_to_file(resp.iter_content(chunk_size=65536), video_path)
                downloaded = True
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
                if not via_cffi:
                    sess.close()
        except Exception:
            continue
    if not downloaded:
        return None

    if not video_path.exists() or video_path.stat().st_size == 0:
        return None
    try:
        proc = subprocess.run([_ffmpeg_bin() or "ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-f", "mp3", str(audio_path)], capture_output=True, text=True, timeout=120)
        if proc.returncode == 0 and audio_path.exists() and audio_path.stat().st_size > 0:
            return audio_path
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return video_path


def transcribe_video_asr(url: str, *, model_size: str | None = None, proxy: str | None = None, platform: str | None = None, direct_media_url: str | None = None, cookies_file: str | None = None) -> list[dict[str, Any]]:
    try:
        model = _get_whisper_model(model_size or os.environ.get("KMM_WHISPER_MODEL", "small"))
    except ImportError:
        return []
    plat = platform or detect_platform(url)
    sub_env = _subprocess_env_for_platform(plat, _resolve_proxy_for_platform(plat, proxy))
    try:
        with tempfile.TemporaryDirectory(prefix="kmm-asr-") as tmpdir:
            audio_file: Path | None = None
            skip_ytdlp = (plat == "kuaishou") or (plat == "douyin" and bool(direct_media_url) and not _resolve_cookies_file("douyin", cookies_file))
            if not skip_ytdlp:
                cmd = _base_ytdlp_cmd(proxy, platform=plat, cookies_file=cookies_file) + ["-f", "bestaudio/best", "--max-filesize", "150M", "--no-playlist", "-o", f"{tmpdir}/audio.%(ext)s", url]
                if subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=sub_env).returncode == 0:
                    audio_file = next((p for p in Path(tmpdir).iterdir() if p.is_file()), None)
            if audio_file is None and direct_media_url:
                audio_file = _download_direct_media_for_asr(direct_media_url, plat, tmpdir, proxy)
            if audio_file is None:
                return []
            try:
                segs, _info = model.transcribe(_decode_audio_pcm(audio_file), vad_filter=True)
            except TypeError:
                return []
            return [{"start": round(float(s.start), 2), "end": round(float(s.end), 2), "text": t} for s in segs if (t := (s.text or "").strip())]
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []


def _extract_description_links(description: str) -> list[dict[str, str]]:
    seen, links = set(), []
    for match in URL_IN_TEXT_RE.finditer(description or ""):
        if (u := match.group(0).rstrip(".,;:")) not in seen:
            seen.add(u)
            links.append({"url": u, "text": ""})
    return links[:20]


def fetch_video_material(url: str, *, extract_subtitles_flag: bool = True, use_asr: bool = True, include_keyframes: bool = False, proxy: str | None = None, keep_keyframes_dir: str | Path | None = None) -> dict[str, Any]:
    validate_public_url(url, check_dns=False)
    metadata = extract_metadata(url, proxy=proxy)
    plat, canonical = str(metadata.get("_platform") or detect_platform(url)), str(metadata.get("_canonical_url") or url)
    video_id, description, direct_media = metadata.get("id") or _extract_id_from_url(canonical), str(metadata.get("description") or "").strip(), str(metadata.get("_direct_media_url") or "").strip()
    title = (metadata.get("title") or f"video-{video_id}").strip()
    segments, method = [], "none"
    if extract_subtitles_flag:
        langs = SUPPORTED_PLATFORMS.get(plat, {}).get("subtitle_langs", ["zh-Hans", "zh", "en"])
        if segments := extract_subtitles(canonical, languages=langs, proxy=proxy):
            method = "subtitles"
        elif use_asr and (metadata.get("_metadata_ok") or direct_media):
            segments = transcribe_video_asr(canonical, proxy=proxy, platform=plat, direct_media_url=direct_media) if direct_media else transcribe_video_asr(canonical, proxy=proxy)
            if segments:
                method = "asr"
    transcript = "\n".join(s.get("text", "") for s in segments if isinstance(s, dict)).strip()
    timeline = []
    if include_keyframes and metadata.get("_metadata_ok"):
        try:
            from .scene_detector import extract_remote_video_timeline
            timeline = extract_remote_video_timeline(canonical, transcript=transcript, segments=segments, proxy=_resolve_proxy_for_platform(plat, proxy), platform=plat, keep_keyframes_dir=keep_keyframes_dir)
        except Exception:
            timeline = []
    image_assets: list[dict[str, Any]] = []
    for c in timeline:
        if (kf := str(c.get("keyframe") or "").strip()) and Path(kf).is_file():
            ts = str(c.get("timestamp") or "").strip()
            image_assets.append({"path": kf, "caption": f"关键帧 {ts}".strip()})
    thumb = str(metadata.get("thumbnail") or "").strip()
    if thumb.startswith(("http://", "https://")) and not any(thumb == i.get("url") for i in image_assets):
        image_assets.append({"url": thumb, "caption": f"{title[:60]} 视频封面"})
    parts = [
        f"Source: {canonical}", f"Platform: {plat}", f"Uploader: {metadata.get('uploader', 'unknown')}", f"Duration: {metadata.get('duration', 'unknown')}",
        *([f"\n--- Description ---\n{description[:4000]}"] if description else []),
        *([f"\n--- Transcript ({method}, {len(segments)} segments) ---\n{transcript}"] if transcript else []),
        *([("\n--- Keyframe OCR ---\n" + "\n".join(fl))] if (fl := [f"[{c.get('timestamp', '00:00:00')}] OCR: {c['ocr_text']}" for c in timeline if c.get("ocr_text")]) else []),
    ]
    return {
        "title": title, "content": "\n".join(parts).strip(), "transcript": transcript, "segments": segments, "timeline_chunks": timeline, "image_assets": image_assets,
        "source_type": "video", "source_ref": canonical, "extractor": f"yt-dlp+{method}" if method != "none" else "yt-dlp",
        "metadata": {"platform": plat, "video_id": video_id, "duration": metadata.get("duration"), "uploader": metadata.get("uploader", ""), "thumbnail": thumb, "subtitle_count": len(segments), "transcript_method": method, "transcript_chars": len(transcript), "outbound_links": _extract_description_links(description), "timeline_chunk_count": len(timeline), "_metadata_ok": bool(metadata.get("_metadata_ok")), "extraction_error": str(metadata.get("_extraction_error") or "")},
    }


def enhanced_collect_video(url: str, extract_subtitles_flag: bool = True, *, use_asr: bool = True, include_keyframes: bool = False, proxy: str | None = None) -> CollectionResult:
    ext = fetch_video_material(url, extract_subtitles_flag=extract_subtitles_flag, use_asr=use_asr, include_keyframes=include_keyframes, proxy=proxy)
    note = generate_note({"title": ext["title"], "content": ext["content"], "source_type": "video", "source_ref": ext["source_ref"], "metadata": ext["metadata"]}, template="video")
    return CollectionResult(source_type="video", title=ext["title"], content_preview=ext["content"][:500], url=url, note_path=note["note_path"], gbrain_slug=note["note_id"], extractor=ext["extractor"], metadata=ext["metadata"], subtitles=[s.get("text", "") for s in ext["segments"] if isinstance(s, dict)])


def collect_video(url: str, strategy: str = "auto") -> CollectionResult:
    return enhanced_collect_video(url, extract_subtitles_flag=(strategy != "metadata_only"), include_keyframes=(strategy in {"full", "keyframes"}))
