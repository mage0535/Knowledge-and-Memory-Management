"""Comprehensive KMM v0.3.0 verification tests."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest


REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))


def test_taxonomy_closed_set_and_path_guard(tmp_path: Path):
    from knowledge_collector.taxonomy import (
        TaxonomyConfig,
        CategoryRule,
        classify_category,
        resolve_obsidian_note_path,
        sanitize_topic_name,
        validate_remote_target,
    )

    cfg = TaxonomyConfig(
        fallback_category="其他",
        categories=(
            CategoryRule("专业技术", keywords=("agent", "rag", "llm", "python")),
            CategoryRule("社会", keywords=("社会", "沟通", "认知")),
            CategoryRule("艺术", keywords=("艺术", "视觉")),
            CategoryRule("音乐", keywords=("音乐", "作曲")),
            CategoryRule("财经与商业", keywords=("财经", "投资")),
            CategoryRule("其他"),
        ),
    )
    cat, conf, method = classify_category("Agent RAG 系统架构", "深入讨论 LLM Agent 与 RAG 检索", config=cfg)
    assert cat == "专业技术"
    assert conf >= 0.7
    assert method == "keywords"

    with pytest.raises(ValueError):
        classify_category("Test", "body", requested_category="不存在的目录", config=cfg)

    assert sanitize_topic_name('Bad: Topic/Name?.md') == "Bad- Topic-Name"
    with pytest.raises(ValueError):
        sanitize_topic_name("../escape")

    note_dir, note_path = resolve_obsidian_note_path(tmp_path, "专业技术", "Superpowers报告.md", config=cfg)
    assert note_dir == (tmp_path / "专业技术" / "Superpowers报告").resolve()
    assert note_path.name == "Superpowers报告.md"

    with pytest.raises(ValueError):
        validate_remote_target("onedrive:unauthorized/dir", allowed_prefixes=["onedrive:Obsidian/Notes"])
    assert validate_remote_target("onedrive:Obsidian/Notes/专业技术/Topic", allowed_prefixes=["onedrive:Obsidian/Notes"])


def test_video_vtt_parsing_no_truncation_and_asr_fallback(monkeypatch, tmp_path: Path):
    from knowledge_collector import video as vid_mod

    # Generate long VTT > 6000 chars so truncation regression would fail immediately
    vtt_lines = ["WEBVTT", ""]
    for i in range(120):
        mm = i // 60
        ss = i % 60
        vtt_lines.append(f"00:{mm:02d}:{ss:02d}.000 --> 00:{mm:02d}:{ss:02d}.900")
        vtt_lines.append(f"Segment number {i} discusses distributed AI systems and citation verification in depth.")
        vtt_lines.append("")
    parsed = vid_mod._parse_vtt("\n".join(vtt_lines))
    assert len(parsed) == 120
    assert parsed[10]["start"] == 10.0

    monkeypatch.setattr(vid_mod, "extract_metadata", lambda url, proxy=None: {"title": "Long Talk", "id": "v1", "description": "Ref: https://arxiv.org/abs/2401.00001", "_metadata_ok": True})
    monkeypatch.setattr(vid_mod, "extract_subtitles", lambda url, languages=None, proxy=None: [])
    monkeypatch.setattr(vid_mod, "transcribe_video_asr", lambda url, proxy=None: parsed)

    material = vid_mod.fetch_video_material("https://www.youtube.com/watch?v=v1")
    assert material["metadata"]["transcript_method"] == "asr"
    assert len(material["transcript"]) > 6000
    assert len(material["content"]) > 6000
    assert material["metadata"]["outbound_links"][0]["url"] == "https://arxiv.org/abs/2401.00001"


def test_scene_detector_preserves_keyframes_and_aligns_segments(monkeypatch, tmp_path: Path):
    from knowledge_collector import scene_detector as sd

    video = tmp_path / "demo.mp4"
    video.write_bytes(b"fake")
    scenes = [{"start": 10.0, "end": 20.0}]

    monkeypatch.setattr(sd, "detect_scenes", lambda p: scenes)

    def fake_subprocess_run(cmd, capture_output=True, text=True, timeout=30):
        out_path = Path(cmd[-2])
        out_path.write_bytes(b"img")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(sd.subprocess, "run", fake_subprocess_run)
    observed_exists = []
    monkeypatch.setattr(sd, "ocr_frame", lambda p: (observed_exists.append(Path(p).exists()), "Slide Text")[1])

    segments = [
        {"start": 1.0, "end": 5.0, "text": "intro"},
        {"start": 12.0, "end": 18.0, "text": "exact aligned transcript"},
    ]
    chunks = sd.extract_scene_timeline(str(video), segments=segments)
    assert observed_exists == [True]
    assert chunks[0]["ocr_text"] == "Slide Text"
    assert chunks[0]["transcript"] == "exact aligned transcript"


def test_web_preserves_outbound_links_and_citation_expander(monkeypatch):
    from knowledge_collector import web as web_mod
    from knowledge_collector.citation_expander import expand_citations, extract_candidate_citations

    html = (
        "<html><head><title>Agent Guide</title></head><body><article>"
        "<p>See <a href='https://arxiv.org/abs/2405.00001'>Paper</a> and "
        "<a href='https://github.com/example/repo'>Repo</a>.</p>"
        "<p>" + ("Main article body discussing RAG architectures. " * 6) + "</p>"
        "</article></body></html>"
    )
    monkeypatch.setattr(
        web_mod.requests,
        "get",
        lambda url, timeout=20, headers=None: type("R", (), {"text": html, "raise_for_status": lambda self: None})(),
    )
    mat = web_mod.fetch_url_material("https://example.org/post")
    raw_links = mat["metadata"].get("outbound_links") or []
    assert any("arxiv.org" in l["url"] for l in raw_links)

    candidates = extract_candidate_citations(mat["content"], raw_links=raw_links, source_url="https://example.org/post")
    assert len(candidates) >= 2
    expanded = expand_citations(
        candidates,
        fetcher=lambda c: {"url": c["url"], "title": c["anchor"] or c["url"], "domain": c["domain"], "summary": "Summary OK", "ok": True},
    )
    assert len(expanded) >= 2
    assert all(r["ok"] for r in expanded)


def test_parse_router_skips_caching_failed_attempts(monkeypatch, tmp_path: Path):
    from knowledge_collector import parse_router as pr

    monkeypatch.setattr(pr, "CACHE_DIR", tmp_path / "cache")
    sample = tmp_path / "test.pdf"
    sample.write_bytes(b"%PDF-1.4\nfake")

    calls = {"n": 0}

    def flaky_parser(path: str):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "error": "transient error"}
        return {"ok": True, "text": "recovered text"}

    r1 = pr._cached_or_parse(str(sample), "flaky", flaky_parser)
    assert r1["ok"] is False
    r2 = pr._cached_or_parse(str(sample), "flaky", flaky_parser)
    assert r2["ok"] is True
    assert calls["n"] == 2
    r3 = pr._cached_or_parse(str(sample), "flaky", flaky_parser)
    assert r3["cache_hit"] is True
    assert calls["n"] == 2


def test_ingest_link_obsidian_pipeline_dry_run_and_live(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("KMM_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,社会,艺术,音乐,财经与商业,其他")
    monkeypatch.setenv("KMM_ALLOWED_REMOTE_PREFIXES", "onedrive:Obsidian/Study")
    monkeypatch.delenv("KMM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("KMM_LLM_PROVIDER", raising=False)

    from knowledge_collector import web as web_mod
    from knowledge_collector.pipeline import ingest_link

    pages = {
        "https://example.com/rag-post": (
            "<html><head><title>RAG Pipeline Guide</title></head><body><article>"
            "<h1>RAG Pipeline Guide</h1>"
            "<p>Use hybrid retrieval and Python for LLM Agent systems. "
            "Reference: <a href='https://github.com/org/rag-lib'>RAG Lib</a>.</p>"
            "</article></body></html>"
        ),
        "https://github.com/org/rag-lib": (
            "<html><head><title>RAG Lib GitHub</title></head><body><main>"
            "<p>Open source RAG evaluation and indexing toolkit in Python.</p>"
            "</main></body></html>"
        ),
    }

    def fake_get(url, timeout=20, headers=None):
        html = pages[url]
        return type("R", (), {"text": html, "raise_for_status": lambda self: None})()

    monkeypatch.setattr(web_mod.requests, "get", fake_get)

    preview = ingest_link(
        "https://example.com/rag-post",
        sync_remote="onedrive:Obsidian/Study",
        dry_run=True,
    )
    assert preview["dry_run"] is True
    assert preview["category"] == "专业技术"
    assert preview["references_count"] >= 1
    assert not Path(preview["note_path"]).exists()

    live = ingest_link(
        "https://example.com/rag-post",
        topic="RAG Pipeline Guide",
        dry_run=False,
    )
    note_path = Path(live["note_path"])
    assert note_path.exists()
    assert note_path.parent.parent.name == "专业技术"
    assert note_path.name == "RAG Pipeline Guide.md"
    md_text = note_path.read_text(encoding="utf-8")
    assert "## 参考与引用链接展开" in md_text
    assert "RAG Lib GitHub" in md_text


def test_http_service_auth_and_mcp_initialize(monkeypatch):
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,社会,艺术,音乐,财经与商业,其他")
    import http_service

    server = http_service.create_service_server(host="127.0.0.1", port=0, token="secret-token-123")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with pytest.raises(HTTPError) as exc:
            urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
        assert exc.value.code == 401

        req = Request(
            f"http://127.0.0.1:{port}/health",
            headers={"Authorization": "Bearer secret-token-123"},
        )
        health = json.loads(urlopen(req, timeout=5).read().decode("utf-8"))
        assert health["ok"] is True
        assert "kmm_ingest_link" in health["tools"]
        assert "专业技术" in health["categories"]

        init_payload = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        ).encode("utf-8")
        mcp_req = Request(
            f"http://127.0.0.1:{port}/mcp",
            data=init_payload,
            headers={"Authorization": "Bearer secret-token-123", "Content-Type": "application/json"},
        )
        init_resp = json.loads(urlopen(mcp_req, timeout=5).read().decode("utf-8"))
        assert init_resp["result"]["serverInfo"]["version"] == "0.5.0"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
