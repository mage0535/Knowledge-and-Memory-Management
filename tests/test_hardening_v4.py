"""Security, concurrency, SSRF, FTS5 indexing, and pipeline optimization tests (KMM v0.4.0)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest


REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))


def test_ssrf_validation_blocks_private_and_loopback_targets():
    from knowledge_collector.channels._http import validate_public_url
    from knowledge_collector.citation_expander import extract_candidate_citations
    from knowledge_collector import web as web_mod

    for bad in (
        "http://127.0.0.1:8890/health",
        "http://localhost:18860/categories",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://100.64.0.1/internal",
        "http://[::1]:8080/",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_public_url(bad)

    with pytest.raises(ValueError):
        web_mod.fetch_url_material("http://127.0.0.1:8890/health")

    md = (
        "[Local](http://127.0.0.1:8890/health) "
        "[Meta](http://169.254.169.254/latest/meta-data/) "
        "[Arxiv](https://arxiv.org/abs/2401.00001)"
    )
    cands = extract_candidate_citations(md, max_refs=10)
    assert [c["url"] for c in cands] == ["https://arxiv.org/abs/2401.00001"]


def test_http_service_fail_closed_and_local_file_blocked(tmp_path: Path, monkeypatch):
    import http_service

    monkeypatch.delenv("KMM_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("KMM_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("KMM_ALLOW_UNAUTHENTICATED", raising=False)
    with pytest.raises(RuntimeError, match="fail-closed"):
        http_service.create_service_server(host="127.0.0.1", port=0)

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("sensitive-test-marker", encoding="utf-8")
    monkeypatch.setenv("KMM_CATEGORIES", "Technology,Other")
    monkeypatch.setenv("KMM_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.delenv("KMM_ALLOWED_LOCAL_ROOTS", raising=False)

    server = http_service.create_service_server(host="127.0.0.1", port=0, token="tok-v4")
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        port = server.server_address[1]
        req = Request(
            f"http://127.0.0.1:{port}/v1/ingest",
            data=json.dumps({"url_or_path": str(secret_file), "dry_run": True}).encode("utf-8"),
            headers={"Authorization": "Bearer tok-v4", "Content-Type": "application/json"},
        )
        with pytest.raises(HTTPError) as exc:
            urlopen(req, timeout=5)
        assert exc.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


def test_obsidian_topic_collision_and_windows_reserved_names(monkeypatch, tmp_path: Path):
    from knowledge_collector.note_generator import generate_note
    from knowledge_collector.taxonomy import sanitize_topic_name

    monkeypatch.setenv("KMM_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("KMM_CATEGORIES", "Technology,Other")

    assert sanitize_topic_name("CON") == "CON_note"
    assert sanitize_topic_name("LPT1.txt") == "LPT1.txt_note"

    shared_topic = "Deep Retrieval Architecture Deep Dive"
    n1 = generate_note(
        {"title": shared_topic, "topic": shared_topic, "source_ref": "https://a.example.com/1", "content": "First distinct article content about Python."},
        layout="obsidian",
        category="Technology",
    )
    n2 = generate_note(
        {"title": shared_topic, "topic": shared_topic, "source_ref": "https://b.example.com/2", "content": "Second distinct article content about Rust."},
        layout="obsidian",
        category="Technology",
    )
    assert n1["note_path"] != n2["note_path"]
    assert "First distinct" in Path(n1["note_path"]).read_text(encoding="utf-8")
    assert "Second distinct" in Path(n2["note_path"]).read_text(encoding="utf-8")


def test_notes_rag_domain_traversal_blocked(tmp_path: Path, monkeypatch):
    from notes_rag import NotesRAGManager

    monkeypatch.setenv("KMM_NOTES_DIR", str(tmp_path / "notes"))
    (tmp_path / "notes").mkdir()
    with pytest.raises(ValueError, match="escapes notes_root"):
        NotesRAGManager()._search_local_markdown("test", domains=["../outside"])


def test_reddit_can_handle_precision_and_url_normalization():
    from knowledge_collector.channels.reddit import RedditAdapter

    rd = RedditAdapter()
    assert not rd.can_handle("https://example.com/blog/reddit.com-post")
    assert rd.can_handle("r/Python")


def test_web_shell_detection_and_llm_reason(monkeypatch):
    from knowledge_collector.llm_analyzer import LlmKnowledgeAnalyzer
    from knowledge_collector import web as web_mod

    assert web_mod._is_blocked_or_js_shell("Attention Required! | Cloudflare", "x " * 600)

    monkeypatch.setenv("KMM_LLM_PROVIDER", "openai")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy-cred")
    analyzer = LlmKnowledgeAnalyzer()
    monkeypatch.setattr(analyzer, "_llm_analyze", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("upstream 429")))
    ko = analyzer.analyze({"title": "Demo", "content": "Long enough article body for fallback analysis test."})
    assert "upstream 429" in ko.metadata.get("llm_fallback_reason", "")


def test_fts5_search_and_pipeline_extract_cache(monkeypatch, tmp_path: Path):
    from knowledge_collector import pipeline as pipe_mod
    from knowledge_collector import web as web_mod
    from notes_rag import create_note, search_notes

    notes_dir = tmp_path / "notes"
    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_dir))
    monkeypatch.setenv("KMM_CATEGORIES", "Technology,Other")
    monkeypatch.delenv("KMM_LLM_API_KEY", raising=False)
    create_note("C++ Coroutines Guide", "Stackless coroutines with FTS5 memory indexing.", domain="Technology")
    res = search_notes("FTS5 memory")
    assert res and res[0]["source"] == "local_note"

    calls = {"n": 0}

    def fake_fetch(url: str, strategy: str = "auto"):
        calls["n"] += 1
        return {"title": "Cached Guide", "content": "Python async pipeline content with fast retrieval.", "extractor": "mock", "metadata": {"outbound_links": []}}

    pipe_mod.clear_extract_cache()
    monkeypatch.setattr(pipe_mod, "fetch_url_material", fake_fetch)
    monkeypatch.setenv("KMM_EXTRACT_CACHE_TTL", "60")
    r1 = pipe_mod.ingest_link("https://example.com/cached", dry_run=True, expand_citations_flag=False, use_cache=True)
    r2 = pipe_mod.ingest_link("https://example.com/cached", dry_run=True, expand_citations_flag=False, use_cache=True)
    assert r1["cache_hit"] is False
    assert r2["cache_hit"] is True
    assert calls["n"] == 1
    pipe_mod.clear_extract_cache()


def test_refinement_default_slug_and_cli_standalone(monkeypatch, tmp_path: Path):
    import subprocess
    from knowledge_collector.refinement import glossary_from_notes, refine_pdf

    pdf_path = tmp_path / "Deep Dive Paper.pdf"
    pdf_path.write_text("fake", encoding="utf-8")
    fake_script = tmp_path / "fake_book_to_skill.py"
    fake_script.write_text(
        "import sys; print('args=' + '|'.join(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    structured = tmp_path / "structured"
    (structured / "deep-dive-paper").mkdir(parents=True)
    (structured / "deep-dive-paper" / "glossary.md").write_text("Term A", encoding="utf-8")

    monkeypatch.setenv("BOOK_TO_SKILL", str(fake_script))
    monkeypatch.setenv("HERMES_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setenv("KMM_NOTES_DIR", str(structured))

    res = refine_pdf(str(pdf_path))
    assert res["slug"] == "deep-dive-paper"
    assert "--name|deep-dive-paper" in res["output"]
    assert res["kmm_notes_dir"] == str(structured / "deep-dive-paper")
    assert glossary_from_notes("deep-dive-paper") == "Term A"

    rc_cli = subprocess.run([sys.executable, str(REPO / "scripts" / "kmm_cli.py"), "--help"], capture_output=True, text=True)
    assert rc_cli.returncode == 0
    assert "shadow-compare" in rc_cli.stdout

    env_hc = {**os.environ, "AGENT_HOME": str(tmp_path / "ah"), "KMM_NOTES_DIR": str(tmp_path / "notes")}
    rc_hc = subprocess.run([sys.executable, str(REPO / "scripts" / "kmm_health_check.py")], capture_output=True, text=True, env=env_hc)
    assert rc_hc.returncode == 0
    assert (tmp_path / "ah" / "knowledge" / "kmm-health.json").exists()
