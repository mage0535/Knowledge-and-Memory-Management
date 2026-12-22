"""Enhanced video collection with subtitle extraction, ASR fallback, and proxy support.

Extraction priority:
1. YouTube Transcript API (fast, no media download) when applicable
2. yt-dlp subtitle extraction (auto + manual VTT -> timestamped segments)
3. faster-whisper ASR fallback when subtitles are missing (audio-only download -> CPU int8)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from runtime_support import CollectionResult
from .note_generator import generate_note


SUPPORTED_PLATFORMS = {
    "youtube": {"domain": "youtube.com", "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"]},
    "youtu_be": {"domain": "youtu.be", "subtitle_langs": ["zh-Hans", "zh", "en", "ja", "ko"]},
    "bilibili": {"domain": "bilibili.com", "subtitle_langs": ["zh-Hans", "zh", "en"]},
    "tiktok": {"domain": "tiktok.com", "subtitle_langs": ["en", "zh-Hans"]},
    "douyin": {"domain": "douyin.com", "subtitle_langs": ["zh-Hans", "zh"]},
}

URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>()\"'\]]+")
VTT_TAG_RE = re.compile(r"<[^>]+>")
VTT_TS_LINE_RE = re.compile(
    r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})"
)

_WHISPER_CACHE: dict[str, Any] = {}


def _resolve_proxy(explicit_proxy: str | None = None) -> str:
    if explicit_proxy is not None:
        return explicit_proxy.strip()
    return (
        os.environ.get("KMM_MEDIA_PROXY")
        or os.environ.get("KMM_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or ""
    ).strip()


def _base_ytdlp_cmd(proxy: str | None = None) -> list[str]:
    cmd = ["yt-dlp"]
    resolved = _resolve_proxy(proxy)
    if resolved:
        cmd.extend(["--proxy", resolved])
    return cmd


def _ts_to_seconds(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def detect_platform(url: str) -> str:
    lowered = (url or "").lower()
    for platform, info in SUPPORTED_PLATFORMS.items():
        if info["domain"] in lowered:
            return "youtube" if platform == "youtu_be" else platform
    return "generic"


def _extract_id_from_url(url: str) -> str:
    match = re.search(r"[?&]v=([^&]+)", url)
    if match:
        return match.group(1)
    match = re.search(r"/([^/]+?)(?:\?|$)", url)
    if match:
        return match.group(1)
    return url


def extract_metadata(url: str, *, proxy: str | None = None) -> dict[str, Any]:
    cmd = _base_ytdlp_cmd(proxy) + ["--dump-json", "--no-playlist", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if result.returncode == 0 and result.stdout.strip():
            data = json.loads(result.stdout.strip().splitlines()[0])
            data["_metadata_ok"] = True
            return data
    except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        pass
    return {"title": url, "id": _extract_id_from_url(url), "_metadata_ok": False}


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


def _extract_youtube_transcript_api(url: str, languages: list[str]) -> list[dict[str, Any]]:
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

    try:
        api = YouTubeTranscriptApi()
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
) -> list[dict[str, Any]]:
    langs = languages or ["zh-Hans", "zh", "en"]
    yt_api_segments = _extract_youtube_transcript_api(url, langs)
    if yt_api_segments:
        return yt_api_segments

    try:
        with tempfile.TemporaryDirectory(prefix="kmm-subs-") as tmpdir:
            cmd = _base_ytdlp_cmd(proxy) + [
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
            subprocess.run(cmd, capture_output=True, text=True, timeout=60)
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

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    _WHISPER_CACHE[model_size] = model
    return model


def transcribe_video_asr(
    url: str,
    *,
    model_size: str | None = None,
    proxy: str | None = None,
) -> list[dict[str, Any]]:
    """Fallback speech-to-text via yt-dlp audio extraction + faster-whisper."""
    try:
        model = _get_whisper_model(model_size or os.environ.get("KMM_WHISPER_MODEL", "small"))
    except ImportError:
        return []

    try:
        with tempfile.TemporaryDirectory(prefix="kmm-asr-") as tmpdir:
            audio_tpl = f"{tmpdir}/audio.%(ext)s"
            cmd = _base_ytdlp_cmd(proxy) + [
                "-x",
                "--audio-format",
                "mp3",
                "--max-filesize",
                "150M",
                "--no-playlist",
                "-o",
                audio_tpl,
                url,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                return []
            audio_files = [p for p in Path(tmpdir).iterdir() if p.is_file()]
            if not audio_files:
                return []
            segments_iter, _info = model.transcribe(str(audio_files[0]), vad_filter=True)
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
    platform = detect_platform(url)
    video_id = metadata.get("id") or _extract_id_from_url(url)
    title = (metadata.get("title") or f"video-{video_id}").strip()
    description = str(metadata.get("description") or "").strip()
    outbound_links = _extract_description_links(description)

    segments: list[dict[str, Any]] = []
    transcript_method = "none"
    if extract_subtitles_flag:
        langs = SUPPORTED_PLATFORMS.get(platform, {}).get("subtitle_langs", ["zh-Hans", "zh", "en"])
        segments = extract_subtitles(url, languages=langs, proxy=proxy)
        if segments:
            transcript_method = "subtitles"
        elif use_asr and metadata.get("_metadata_ok"):
            segments = transcribe_video_asr(url, proxy=proxy)
            if segments:
                transcript_method = "asr"

    transcript = "\n".join(seg.get("text", "") for seg in segments if isinstance(seg, dict)).strip()
    timeline_chunks: list[dict[str, Any]] = []
    if include_keyframes and metadata.get("_metadata_ok"):
        try:
            from .scene_detector import extract_remote_video_timeline
            timeline_chunks = extract_remote_video_timeline(
                url,
                transcript=transcript,
                segments=segments,
                proxy=_resolve_proxy(proxy),
            )
        except Exception:
            timeline_chunks = []

    parts = [
        f"Source: {url}",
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
        "source_ref": url,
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
            "source_ref": url,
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
