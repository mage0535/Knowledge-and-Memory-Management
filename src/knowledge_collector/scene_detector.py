"""Video scene detection, timestamp-aligned timeline chunks, and cached OCR pipeline.

Optional dependencies: PySceneDetect (CLI), RapidOCR (rapidocr / rapidocr-onnxruntime),
PaddleOCR, tesseract (CLI), ffmpeg (CLI).
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any


_OCR_ENGINE: Any = None
_OCR_BACKEND: str = ""


def detect_scenes(video_path: str, threshold: float = 27.0, min_scene_length: int = 15) -> list[dict[str, Any]]:
    if not video_path or not os.path.exists(video_path):
        return []
    try:
        result = subprocess.run(
            [
                "scenedetect",
                "-i",
                video_path,
                "detect-content",
                "-t",
                str(threshold),
                "-m",
                str(min_scene_length),
                "list-scenes",
                "-q",
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            return []
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []

    scenes: list[dict[str, Any]] = []
    pattern = re.compile(r"(\d+:\d{2}:\d{2}\.\d+)\s*\[.*?\]\s*->\s*(\d+:\d{2}:\d{2}\.\d+)")
    for line in result.stdout.splitlines():
        match = pattern.search(line)
        if match:
            scenes.append(
                {
                    "start": _time_to_seconds(match.group(1)),
                    "end": _time_to_seconds(match.group(2)),
                    "start_str": match.group(1),
                    "end_str": match.group(2),
                }
            )
    return scenes


def select_keyframes(
    video_path: str,
    scenes: list[dict[str, Any]],
    max_frames: int = 20,
    output_dir: str | Path | None = None,
) -> list[str]:
    """Extract midpoint keyframes for each scene into output_dir (preserving files for OCR)."""
    if not scenes or not video_path or not os.path.exists(video_path):
        return []

    target_dir = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="kmm-frames-"))
    target_dir.mkdir(parents=True, exist_ok=True)
    keyframes: list[str] = []
    for i, scene in enumerate(scenes[:max_frames]):
        mid = (float(scene["start"]) + float(scene["end"])) / 2.0
        mid_str = _seconds_to_time(mid)
        frame_path = str(target_dir / f"frame_{i:04d}.jpg")
        try:
            result = subprocess.run(
                ["ffmpeg", "-ss", mid_str, "-i", video_path, "-vframes", "1", "-q:v", "3", frame_path, "-y"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0 and os.path.exists(frame_path):
                keyframes.append(frame_path)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return keyframes


def _align_transcript_for_scene(
    scene_start: float,
    scene_end: float,
    transcript: str,
    segments: list[dict[str, Any]] | None,
    total_duration: float,
) -> str:
    if segments:
        matched = [
            seg.get("text", "").strip()
            for seg in segments
            if isinstance(seg, dict)
            and seg.get("text")
            and float(seg.get("end", 0.0)) >= scene_start
            and float(seg.get("start", 0.0)) <= scene_end
        ]
        if matched:
            return " ".join(matched)[:800]
    if not transcript:
        return ""
    dur = max(total_duration, scene_end, 1.0)
    s_idx = int((scene_start / dur) * len(transcript))
    e_idx = max(s_idx + 1, int((scene_end / dur) * len(transcript)))
    return transcript[s_idx:e_idx][:800]


def extract_timeline_chunks(
    transcript: str,
    scenes: list[dict[str, Any]],
    keyframes: list[str],
    *,
    segments: list[dict[str, Any]] | None = None,
    max_frames: int = 12,
) -> list[dict[str, Any]]:
    if not scenes:
        return [
            {
                "start": 0,
                "end": 0,
                "summary": "No scenes detected.",
                "keyframe": "",
                "ocr_text": "",
                "transcript": (transcript or "")[:2000],
            }
        ]

    total_duration = max(float(s.get("end", 0.0)) for s in scenes) if scenes else 1.0
    chunks: list[dict[str, Any]] = []
    for i, scene in enumerate(scenes[:max_frames]):
        ocr_text = ocr_frame(keyframes[i]) if i < len(keyframes) else ""
        scene_transcript = _align_transcript_for_scene(
            float(scene["start"]),
            float(scene["end"]),
            transcript,
            segments,
            total_duration,
        )
        chunks.append(
            {
                "start": scene["start"],
                "end": scene["end"],
                "timestamp": _seconds_to_time(float(scene["start"])),
                "keyframe": keyframes[i] if i < len(keyframes) else "",
                "ocr_text": ocr_text,
                "transcript": scene_transcript,
            }
        )
    return chunks


def extract_scene_timeline(
    video_path: str,
    *,
    transcript: str = "",
    segments: list[dict[str, Any]] | None = None,
    max_frames: int = 12,
) -> list[dict[str, Any]]:
    """Run scene detection, keyframe extraction, OCR, and cleanup cleanly in one scoped tempdir."""
    scenes = detect_scenes(video_path)
    if not scenes:
        return extract_timeline_chunks(transcript, [], [], segments=segments, max_frames=max_frames)
    with tempfile.TemporaryDirectory(prefix="kmm-frames-") as tmpdir:
        keyframes = select_keyframes(video_path, scenes, max_frames=max_frames, output_dir=tmpdir)
        chunks = extract_timeline_chunks(transcript, scenes, keyframes, segments=segments, max_frames=max_frames)
        for chunk in chunks:
            chunk["keyframe"] = ""
        return chunks


def extract_remote_video_timeline(
    url: str,
    *,
    transcript: str = "",
    segments: list[dict[str, Any]] | None = None,
    max_frames: int = 10,
    proxy: str = "",
    platform: str = "generic",
    cookies_file: str | None = None,
) -> list[dict[str, Any]]:
    """Download low-res video (<=480p) briefly into TemporaryDirectory, extract scene OCR chunks, then delete video."""
    from .video import _base_ytdlp_cmd, _resolve_proxy_for_platform, _subprocess_env_for_platform

    resolved_proxy = _resolve_proxy_for_platform(platform, proxy or None) if proxy else _resolve_proxy_for_platform(platform)
    sub_env = _subprocess_env_for_platform(platform, resolved_proxy)
    with tempfile.TemporaryDirectory(prefix="kmm-vid-") as tmpdir:
        cmd = _base_ytdlp_cmd(resolved_proxy, platform=platform, cookies_file=cookies_file)
        cmd.extend(
            [
                "-f",
                "bv*[height<=480]+ba/b[height<=480]/worst[height<=480]/best",
                "--max-filesize",
                "120M",
                "--no-playlist",
                "-o",
                f"{tmpdir}/video.%(ext)s",
                url,
            ]
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=sub_env)
            if proc.returncode != 0:
                return []
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return []
        vids = [p for p in Path(tmpdir).iterdir() if p.is_file()]
        if not vids:
            return []
        return extract_scene_timeline(str(vids[0]), transcript=transcript, segments=segments, max_frames=max_frames)


def _get_ocr_engine() -> tuple[str, Any]:
    global _OCR_ENGINE, _OCR_BACKEND
    if _OCR_ENGINE is not None:
        return _OCR_BACKEND, _OCR_ENGINE

    try:
        from rapidocr import RapidOCR
        _OCR_ENGINE = RapidOCR()
        _OCR_BACKEND = "rapidocr"
        return _OCR_BACKEND, _OCR_ENGINE
    except ImportError:
        pass

    try:
        from rapidocr_onnxruntime import RapidOCR as RapidOCROnnx
        _OCR_ENGINE = RapidOCROnnx()
        _OCR_BACKEND = "rapidocr_onnxruntime"
        return _OCR_BACKEND, _OCR_ENGINE
    except ImportError:
        pass

    try:
        from paddleocr import PaddleOCR
        _OCR_ENGINE = PaddleOCR(lang="ch", use_angle_cls=True, show_log=False)
        _OCR_BACKEND = "paddleocr"
        return _OCR_BACKEND, _OCR_ENGINE
    except ImportError:
        pass

    return "tesseract", None


def ocr_frame(frame_path: str) -> str:
    if not frame_path or not os.path.exists(frame_path):
        return ""
    backend, engine = _get_ocr_engine()
    try:
        if backend in {"rapidocr", "rapidocr_onnxruntime"} and engine is not None:
            res = engine(frame_path)
            txts = getattr(res, "txts", None)
            if txts:
                return " ".join(str(t).strip() for t in txts if str(t).strip())
            if isinstance(res, tuple) and res[0]:
                return " ".join(str(line[1]).strip() for line in res[0] if len(line) > 1 and line[1])
        elif backend == "paddleocr" and engine is not None:
            result = engine.ocr(frame_path)
            if result and result[0]:
                return " ".join(line[1][0] for line in result[0] if len(line) > 1)
    except Exception:
        pass

    try:
        result = subprocess.run(
            ["tesseract", frame_path, "stdout", "-l", "chi_sim+eng"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ""


def _time_to_seconds(ts: str) -> float:
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _seconds_to_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"
