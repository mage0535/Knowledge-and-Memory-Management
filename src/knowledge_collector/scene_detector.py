"""Video scene detection, aligned timeline chunks, and cached OCR pipeline."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from .video import _ts_to_seconds as _time_to_seconds

_OCR_ENGINE: Any = None
_OCR_BACKEND: str = ""


def _seconds_to_time(seconds: float) -> str:
    return f"{int(seconds // 3600):02d}:{int((seconds % 3600) // 60):02d}:{seconds % 60:06.3f}"


def detect_scenes(video_path: str, threshold: float = 27.0, min_scene_length: int = 15) -> list[dict[str, Any]]:
    if not video_path or not os.path.exists(video_path):
        return []
    try:
        res = subprocess.run(["scenedetect", "-i", video_path, "detect-content", "-t", str(threshold), "-m", str(min_scene_length), "list-scenes", "-q"], capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            return []
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    pat = re.compile(r"(\d+:\d{2}:\d{2}\.\d+)\s*\[.*?\]\s*->\s*(\d+:\d{2}:\d{2}\.\d+)")
    return [{"start": _time_to_seconds(m.group(1)), "end": _time_to_seconds(m.group(2)), "start_str": m.group(1), "end_str": m.group(2)} for ln in res.stdout.splitlines() if (m := pat.search(ln))]


def select_keyframes(video_path: str, scenes: list[dict[str, Any]], max_frames: int = 20, output_dir: str | Path | None = None) -> list[str]:
    if not scenes or not video_path or not os.path.exists(video_path):
        return []
    tdir = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="kmm-frames-"))
    tdir.mkdir(parents=True, exist_ok=True)
    frames = []
    for i, s in enumerate(scenes[:max_frames]):
        fp = str(tdir / f"frame_{i:04d}.jpg")
        try:
            if subprocess.run(["ffmpeg", "-ss", _seconds_to_time((float(s["start"]) + float(s["end"])) / 2.0), "-i", video_path, "-vframes", "1", "-q:v", "3", fp, "-y"], capture_output=True, text=True, timeout=30).returncode == 0 and os.path.exists(fp):
                frames.append(fp)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return frames


def _align_transcript_for_scene(s_start: float, s_end: float, transcript: str, segments: list[dict[str, Any]] | None, total_dur: float) -> str:
    if segments and (matched := [s.get("text", "").strip() for s in segments if isinstance(s, dict) and s.get("text") and float(s.get("end", 0)) >= s_start and float(s.get("start", 0)) <= s_end]):
        return " ".join(matched)[:800]
    if not transcript:
        return ""
    dur = max(total_dur, s_end, 1.0)
    idx = int((s_start / dur) * len(transcript))
    return transcript[idx : max(idx + 1, int((s_end / dur) * len(transcript)))][:800]


def extract_timeline_chunks(transcript: str, scenes: list[dict[str, Any]], keyframes: list[str], *, segments: list[dict[str, Any]] | None = None, max_frames: int = 12) -> list[dict[str, Any]]:
    if not scenes:
        return [{"start": 0, "end": 0, "summary": "No scenes detected.", "keyframe": "", "ocr_text": "", "transcript": (transcript or "")[:2000]}]
    dur = max(float(s.get("end", 0.0)) for s in scenes)
    return [
        {"start": s["start"], "end": s["end"], "timestamp": _seconds_to_time(float(s["start"])), "keyframe": keyframes[i] if i < len(keyframes) else "", "ocr_text": ocr_frame(keyframes[i]) if i < len(keyframes) else "", "transcript": _align_transcript_for_scene(float(s["start"]), float(s["end"]), transcript, segments, dur)}
        for i, s in enumerate(scenes[:max_frames])
    ]


def extract_scene_timeline(video_path: str, *, transcript: str = "", segments: list[dict[str, Any]] | None = None, max_frames: int = 12, keep_keyframes_dir: str | Path | None = None) -> list[dict[str, Any]]:
    if not (scenes := detect_scenes(video_path)):
        return extract_timeline_chunks(transcript, [], [], segments=segments, max_frames=max_frames)
    if keep_keyframes_dir is not None:
        out_dir = Path(keep_keyframes_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        return extract_timeline_chunks(transcript, scenes, select_keyframes(video_path, scenes, max_frames=max_frames, output_dir=out_dir), segments=segments, max_frames=max_frames)
    with tempfile.TemporaryDirectory(prefix="kmm-frames-") as tmpdir:
        chunks = extract_timeline_chunks(transcript, scenes, select_keyframes(video_path, scenes, max_frames=max_frames, output_dir=tmpdir), segments=segments, max_frames=max_frames)
        for c in chunks:
            c["keyframe"] = ""
        return chunks


def extract_remote_video_timeline(url: str, *, transcript: str = "", segments: list[dict[str, Any]] | None = None, max_frames: int = 10, proxy: str = "", platform: str = "generic", cookies_file: str | None = None, keep_keyframes_dir: str | Path | None = None) -> list[dict[str, Any]]:
    from .video import _base_ytdlp_cmd, _resolve_proxy_for_platform, _subprocess_env_for_platform
    rp = _resolve_proxy_for_platform(platform, proxy or None)
    with tempfile.TemporaryDirectory(prefix="kmm-vid-") as tmpdir:
        cmd = _base_ytdlp_cmd(rp, platform=platform, cookies_file=cookies_file) + ["-f", "bv*[height<=480]+ba/b[height<=480]/worst[height<=480]/best", "--max-filesize", "120M", "--no-playlist", "-o", f"{tmpdir}/video.%(ext)s", url]
        try:
            if subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=_subprocess_env_for_platform(platform, rp)).returncode != 0:
                return []
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return []
        return extract_scene_timeline(str(v[0]), transcript=transcript, segments=segments, max_frames=max_frames, keep_keyframes_dir=keep_keyframes_dir) if (v := [p for p in Path(tmpdir).iterdir() if p.is_file()]) else []


def _get_ocr_engine() -> tuple[str, Any]:
    global _OCR_ENGINE, _OCR_BACKEND
    if _OCR_ENGINE is not None:
        return _OCR_BACKEND, _OCR_ENGINE
    for mod, cls, name, kw in (("rapidocr", "RapidOCR", "rapidocr", {}), ("rapidocr_onnxruntime", "RapidOCR", "rapidocr_onnxruntime", {}), ("paddleocr", "PaddleOCR", "paddleocr", {"lang": "ch", "use_angle_cls": True, "show_log": False})):
        try:
            _OCR_ENGINE, _OCR_BACKEND = getattr(__import__(mod, fromlist=[cls]), cls)(**kw), name
            return _OCR_BACKEND, _OCR_ENGINE
        except ImportError:
            continue
    return "tesseract", None


def ocr_frame(frame_path: str) -> str:
    if not frame_path or not os.path.exists(frame_path):
        return ""
    backend, eng = _get_ocr_engine()
    try:
        if backend in {"rapidocr", "rapidocr_onnxruntime"} and eng is not None:
            res = eng(frame_path)
            if (txts := getattr(res, "txts", None)):
                return " ".join(str(t).strip() for t in txts if str(t).strip())
            if isinstance(res, tuple) and res[0]:
                return " ".join(str(ln[1]).strip() for ln in res[0] if len(ln) > 1 and ln[1])
        elif backend == "paddleocr" and eng is not None and (res := eng.ocr(frame_path)) and res[0]:
            return " ".join(ln[1][0] for ln in res[0] if len(ln) > 1)
    except Exception:
        pass
    try:
        r = subprocess.run(["tesseract", frame_path, "stdout", "-l", "chi_sim+eng"], capture_output=True, text=True, timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
