"""Local image archiving and batched VLM diagram captioning for KMM v0.5.0."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any
from urllib.parse import urlparse

from .channels._http import DEFAULT_HEADERS, get_pooled_session, is_no_proxy_host, read_limited_bytes, validate_public_url

logger = logging.getLogger("kmm.media_assets")

_EXT_MAP = {"JPEG": "jpg", "JPG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
_MAGIC_SIGS = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


def _referer_for(source_url: str, img_url: str) -> str:
    host = (urlparse(source_url or img_url).hostname or "").lower()
    if "weixin.qq.com" in host or "qpic.cn" in (urlparse(img_url).hostname or "").lower():
        return "https://mp.weixin.qq.com/"
    if "zhihu.com" in host or "zhimg.com" in (urlparse(img_url).hostname or "").lower():
        return "https://www.zhihu.com/"
    if "x.com" in host or "twitter.com" in host or "twimg.com" in (urlparse(img_url).hostname or "").lower():
        return "https://x.com/"
    if "xiaohongshu.com" in host or "xhscdn.com" in (urlparse(img_url).hostname or "").lower():
        return "https://www.xiaohongshu.com/"
    if "juejin.cn" in host:
        return "https://juejin.cn/"
    return source_url or img_url


def _sniff_image_info(data: bytes) -> tuple[str, int, int] | None:
    if not data or len(data) < 64:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im2:
            fmt = str(im2.format or "").upper()
            if fmt not in _EXT_MAP:
                return None
            w, h = im2.size
            return _EXT_MAP[fmt], int(w), int(h)
    except ImportError:
        for sig, ext in _MAGIC_SIGS:
            if data.startswith(sig):
                return ext, 0, 0
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp", 0, 0
        return None
    except Exception:
        return None


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _normalize_entries(image_entries: list[dict[str, Any] | str]) -> list[dict[str, Any]]:
    seen, out = set(), []
    for raw in image_entries or ():
        item = {"url": raw} if isinstance(raw, str) else dict(raw) if isinstance(raw, dict) else {}
        url = str(item.get("url") or "").strip()
        local_src = str(item.get("path") or item.get("local_path") or "").strip()
        key = url or local_src
        if not key or url.startswith("data:") or key in seen:
            continue
        seen.add(key)
        out.append({"url": url, "local_src": local_src, "caption": str(item.get("caption") or "").strip(), "order": len(out)})
    return out


def download_article_images(
    image_entries: list[dict[str, Any] | str],
    assets_dir: Path,
    *,
    source_url: str = "",
    max_images: int = 15,
    max_bytes: int = 5 * 1024 * 1024,
    min_dim: int = 120,
    timeout: float = 15.0,
    budget_seconds: float = 28.0,
) -> list[dict[str, Any]]:
    """Download validated article images (or copy local keyframes) into assets_dir cleanly, deduplicating by SHA-256."""
    cap = max(0, min(int(max_images), 25))
    candidates = _normalize_entries(image_entries)[:cap]
    if not candidates:
        return []

    def _fetch_one(cand: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        url, local_src = cand["url"], cand["local_src"]
        try:
            if local_src and not url:
                p = Path(local_src)
                if not p.is_file() or p.stat().st_size > max_bytes:
                    return cand["order"], None
                data = p.read_bytes()
            else:
                validate_public_url(url, check_dns=False)
                headers = {
                    "User-Agent": DEFAULT_HEADERS["User-Agent"],
                    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*,*/*;q=0.8",
                    "Referer": _referer_for(source_url, url),
                }
                sess = get_pooled_session(force_direct=is_no_proxy_host(url))
                resp = sess.get(url, headers=headers, timeout=timeout, stream=True)
                resp.raise_for_status()
                data = read_limited_bytes(resp, max_bytes=max_bytes)
            info = _sniff_image_info(data)
            if info is None:
                return cand["order"], None
            ext, w, h = info
            if w and h and w < min_dim and h < min_dim:
                return cand["order"], None
            digest = hashlib.sha256(data).hexdigest()
            return cand["order"], {"url": url or local_src, "caption": cand["caption"], "ext": ext, "width": w, "height": h, "data": data, "sha256": digest}
        except Exception as exc:
            logger.debug("Image fetch skipped (%s): %s", url or local_src, exc)
            return cand["order"], None

    fetched: list[tuple[int, dict[str, Any]]] = []
    deadline = time.monotonic() + max(2.0, budget_seconds)
    pool = ThreadPoolExecutor(max_workers=min(4, len(candidates)))
    try:
        futs = [pool.submit(_fetch_one, c) for c in candidates]
        try:
            for fut in as_completed(futs, timeout=max(1.0, deadline - time.monotonic())):
                order, res = fut.result()
                if res is not None:
                    fetched.append((order, res))
        except TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    fetched.sort(key=lambda pair: pair[0])
    seen_hashes: set[str] = set()
    saved: list[dict[str, Any]] = []
    for _, item in fetched:
        if item["sha256"] in seen_hashes:
            continue
        seen_hashes.add(item["sha256"])
        idx = len(saved) + 1
        fname = f"img_{idx:02d}.{item['ext']}"
        local_path = assets_dir / fname
        _atomic_write_bytes(local_path, item["data"])
        saved.append(
            {
                "index": idx,
                "original_url": item["url"],
                "local_path": str(local_path),
                "rel_path": f"assets/{fname}",
                "width": item["width"],
                "height": item["height"],
                "size_bytes": len(item["data"]),
                "caption": item["caption"],
            }
        )
    return saved


def rewrite_markdown_image_urls(markdown: str, downloaded: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Rewrite remote Markdown image URLs to local assets/img_XX paths and list unreferenced items."""
    if not downloaded:
        return markdown, []
    url_to_item = {item["original_url"]: item for item in downloaded if item.get("original_url")}
    referenced: set[str] = set()

    def _repl(match: re.Match[str]) -> str:
        alt, target = match.group(1), match.group(2).strip()
        if (hit := url_to_item.get(target)) is not None:
            referenced.add(hit["original_url"])
            label = alt or hit.get("vlm_caption") or hit.get("caption") or f"图{hit['index']}"
            return f"![{label}]({hit['rel_path']})"
        return match.group(0)

    rewritten = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", _repl, markdown or "")
    unreferenced = [item for item in downloaded if item["original_url"] not in referenced]
    return rewritten, unreferenced


def _encode_jpeg_b64(local_path: str, max_side: int = 1024) -> str | None:
    try:
        from PIL import Image

        with Image.open(local_path) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


_DIAGRAM_CONTEXT_HINTS = (
    "架构", "选型", "对比", "流程", "步骤", "参数", "价格", "避坑", "硬伤",
    "缺点", "原理", "拓扑", "表格", "拆解", "性能", "benchmark", "architecture",
    "diagram", "table", "workflow", "comparison",
)
_MANAGED_ASSET_RE = re.compile(r"^img_\d+\.(?:jpg|jpeg|png|webp|gif)$", re.IGNORECASE)


def finalize_assets_dir(downloaded: list[dict[str, Any]], dest_assets_dir: Path) -> list[dict[str, Any]]:
    """Move staged assets into dest_assets_dir with 0644 perms and remove stale orphan img_* files."""
    if not downloaded:
        return []
    dest_assets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_assets_dir, 0o755)
    keep_names: set[str] = set()
    for item in downloaded:
        src = Path(item["local_path"])
        fname = Path(item.get("rel_path") or src.name).name
        keep_names.add(fname)
        dst = dest_assets_dir / fname
        if src.resolve() != dst.resolve() and src.exists():
            _atomic_write_bytes(dst, src.read_bytes())
            try:
                src.unlink(missing_ok=True)
            except OSError:
                pass
        elif dst.exists():
            os.chmod(dst, 0o644)
        item["local_path"] = str(dst)
        item["rel_path"] = f"assets/{fname}"
    for existing in list(dest_assets_dir.iterdir()):
        if existing.is_file() and _MANAGED_ASSET_RE.match(existing.name) and existing.name not in keep_names:
            try:
                existing.unlink(missing_ok=True)
            except OSError:
                pass
    return downloaded


def _is_low_info_frame(local_path: str) -> bool:
    try:
        from PIL import Image, ImageStat

        with Image.open(local_path) as im:
            gray = im.convert("L")
            gray.thumbnail((64, 64))
            stat = ImageStat.Stat(gray)
            mean, std = float(stat.mean[0]), float(stat.stddev[0])
            return std < 10.0 or (mean < 22.0 and std < 25.0)
    except Exception:
        return False


def _context_keyword_score(item: dict[str, Any], context_text: str) -> int:
    snippets = [str(item.get("caption") or "")]
    if context_text:
        for needle in (str(item.get("original_url") or "").strip(), str(item.get("caption") or "").strip()):
            if needle and (pos := context_text.find(needle)) != -1:
                snippets.append(context_text[max(0, pos - 260) : pos + len(needle) + 260])
                break
    blob = " ".join(snippets).lower()
    return sum(1 for kw in _DIAGRAM_CONTEXT_HINTS if kw in blob)


def _select_vlm_candidates(downloaded: list[dict[str, Any]], max_diagrams: int, *, context_text: str = "") -> list[dict[str, Any]]:
    if not downloaded or max_diagrams <= 0:
        return []
    large = [d for d in downloaded if max(d.get("width", 0), d.get("height", 0)) >= 400]
    pool = large or list(downloaded)

    def _score(d: dict[str, Any]) -> tuple[int, int, int, int, int]:
        dark = _is_low_info_frame(str(d.get("local_path") or ""))
        ctx_hits = _context_keyword_score(d, context_text)
        area_bucket = min(6, (int(d.get("width", 0)) * int(d.get("height", 0))) // 250000)
        return (1 if dark else 0, 0 if ctx_hits > 0 else 1, -ctx_hits, -area_bucket, int(d["index"]))

    ranked = sorted(pool, key=_score)[:max_diagrams]
    return sorted(ranked, key=lambda d: d["index"])


def _resolve_vision_targets() -> list[dict[str, str]]:
    broker = os.environ.get("KMM_BROKER_URL", "").strip().rstrip("/")
    broker_key = os.environ.get(os.environ.get("KMM_BROKER_API_KEY_ENV", "KMM_GPT_API_KEY"), "").strip() or os.environ.get("KMM_BROKER_API_KEY", "").strip()
    targets: list[dict[str, str]] = []

    p_url = os.environ.get("KMM_VISION_URL", "").strip() or (f"{broker}/v1/responses" if broker else "")
    p_key = os.environ.get("KMM_VISION_API_KEY", "").strip() or broker_key
    p_model = os.environ.get("KMM_VISION_MODEL", "gpt-6.2-sol").strip()
    if p_url and p_key and p_model:
        targets.append({"mode": "responses", "url": p_url, "key": p_key, "model": p_model})

    f_url = os.environ.get("KMM_VISION_FALLBACK_URL", "").strip() or (f"{broker}/media-vision-fallback/v1/chat/completions" if broker else "")
    f_key = os.environ.get("KMM_VISION_FALLBACK_API_KEY", "").strip() or broker_key
    f_model = os.environ.get("KMM_VISION_FALLBACK_MODEL", "@cf/mistralai/mistral-small-3.1-24b-instruct").strip()
    if f_url and f_key and f_model:
        targets.append({"mode": "chat", "url": f_url, "key": f_key, "model": f_model})
    return targets


def _parse_vlm_response(target: dict[str, str], resp: Any) -> dict[str, Any]:
    from .llm_analyzer import _decode_response_text, _extract_json_object, _extract_sse_responses_text

    ctype = (getattr(resp, "headers", None) or {}).get("Content-Type", "").lower()
    raw_text = _decode_response_text(resp)
    if "text/event-stream" in ctype or raw_text.lstrip().startswith(("event:", "data:")):
        text = _extract_sse_responses_text(raw_text)
    else:
        data = resp.json()
        if "output_text" in data:
            text = data["output_text"]
        elif "output" in data and isinstance(data["output"], list):
            text = "".join(str(p.get("text", "")) for item in data["output"] if isinstance(item, dict) for p in (item.get("content") or []) if isinstance(p, dict))
        else:
            text = data["choices"][0]["message"]["content"]
    return _extract_json_object(text)


def analyze_diagrams_vlm(
    downloaded: list[dict[str, Any]],
    *,
    title: str = "",
    max_diagrams: int = 6,
    context_text: str = "",
    timeout: float = 65.0,
) -> list[dict[str, Any]]:
    """Annotate high-information figures using a single batched VLM call, falling back to RapidOCR."""
    selected = _select_vlm_candidates(downloaded, max(0, min(int(max_diagrams), 6)), context_text=context_text)
    if not selected:
        return downloaded

    encoded: list[tuple[dict[str, Any], str]] = []
    for item in selected:
        if (b64 := _encode_jpeg_b64(item["local_path"])) is not None:
            encoded.append((item, b64))
    if not encoded:
        return downloaded

    idx_desc = ", ".join(f"图片{item['index']} ({item.get('caption') or item['rel_path']})" for item, _ in encoded)
    prompt = (
        f"你正在为文章《{title or '技术文章'}》的 Obsidian 学习笔记解析配图。\n"
        f"按顺序附上以下配图：{idx_desc}。\n"
        "请只返回 JSON：\n"
        '{"figures": [{"index": 1, "caption": "20-40字简洁中文图注", "kind": "diagram|table|chart|screenshot|photo", '
        '"extracted_markdown": "若是架构图/选型表/参数对比图/流程图，提取为清晰简洁的中文 Markdown 表格或层级要点；普通实拍图或纯装饰图留空字符串"}]}'
    )

    from .llm_analyzer import _get_llm_session

    by_idx = {d["index"]: d for d in downloaded}
    for target in _resolve_vision_targets():
        try:
            url = target["url"]
            host = (urlparse(url).hostname or "").lower()
            kw: dict[str, Any] = {"proxies": {"http": None, "https": None}} if host in {"127.0.0.1", "localhost", "::1"} else {}
            hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {target['key']}"}
            if target["mode"] == "responses":
                parts = [{"type": "input_text", "text": prompt}] + [{"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"} for _, b64 in encoded]
                body: dict[str, Any] = {"model": target["model"], "instructions": "只返回合法 JSON。", "input": [{"role": "user", "content": parts}], "stream": True, "reasoning": {"effort": "low"}}
            else:
                parts = [{"type": "text", "text": prompt}] + [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}} for _, b64 in encoded]
                body = {"model": target["model"], "messages": [{"role": "user", "content": parts}], "max_tokens": 2048, "temperature": 0.1}
            resp = _get_llm_session().post(url, json=body, headers=hdrs, timeout=timeout, **kw)
            resp.raise_for_status()
            parsed = _parse_vlm_response(target, resp)
            figs = parsed.get("figures") if isinstance(parsed, dict) else None
            if isinstance(figs, list) and figs:
                for pos, fig in enumerate(figs):
                    if not isinstance(fig, dict):
                        continue
                    try:
                        fig_idx = int(fig.get("index") or 0)
                    except (TypeError, ValueError):
                        fig_idx = 0
                    target_item = by_idx.get(fig_idx) or (encoded[pos][0] if pos < len(encoded) else None)
                    if target_item is not None:
                        target_item["vlm_caption"] = str(fig.get("caption") or "").strip()[:200]
                        target_item["vlm_kind"] = str(fig.get("kind") or "image").strip()[:32]
                        target_item["vlm_markdown"] = str(fig.get("extracted_markdown") or "").strip()[:2500]
                return downloaded
        except Exception as exc:
            logger.warning("VLM diagram analysis failed (%s): %s", target["model"], exc)

    try:
        from .scene_detector import ocr_frame

        for item, _ in encoded[:3]:
            if (ocr := (ocr_frame(item["local_path"]) or "").strip()):
                item["vlm_caption"] = item.get("caption") or f"图{item['index']} OCR 识别"
                item["vlm_kind"] = "ocr"
                item["vlm_markdown"] = f"> OCR 识别文本：{ocr[:500]}"
    except Exception:
        pass
    return downloaded
