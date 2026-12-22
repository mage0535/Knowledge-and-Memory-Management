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


def test_llm_multi_model_failover_and_responses_sse(monkeypatch):
    from knowledge_collector import llm_analyzer as lm

    lm.clear_llm_circuit_breakers()
    calls: list[tuple[str, dict]] = []

    class FakeResp:
        def __init__(self, status=200, json_data=None, text="", content_type="application/json"):
            self.status_code, self._json, self.text = status, json_data, text
            self.headers = {"Content-Type": content_type}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._json

    class FakeSess:
        def post(self, url, json=None, headers=None, timeout=None, proxies=None):
            calls.append((url, json or {}))
            if "api.deepseek.com" in url:
                raise RuntimeError("deepseek transient 503")
            if "token.sensenova.cn" in url:
                return FakeResp(json_data={"choices": [{"message": {"content": '{"summary": "sense ok", "claims": [{"text": "c1", "evidence": "e1", "confidence": 0.9}]}'}}]})
            if "/responses" in url:
                sse = (
                    'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"{\\"summary\\": \\"gpt sse ok\\","}\n\n'
                    'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":" \\"claims\\": [{\\"text\\": \\"c2\\", \\"evidence\\": \\"e2\\", \\"confidence\\": 0.95}]}"}\n\n'
                    'event: response.completed\ndata: {"type":"response.completed","response":{"output":[]}}\n\n'
                )
                return FakeResp(text=sse, content_type="text/event-stream")
            raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(lm, "_get_llm_session", lambda: FakeSess())
    monkeypatch.setenv("KMM_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("KMM_LLM_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("KMM_LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy-ds")
    monkeypatch.setenv("KMM_LLM_FALLBACK_PROVIDER", "openai-compatible")
    monkeypatch.setenv("KMM_LLM_FALLBACK_BASE_URL", "https://token.sensenova.cn/v1")
    monkeypatch.setenv("KMM_LLM_FALLBACK_MODEL", "sensenova-6.8-flash-lite")
    monkeypatch.setenv("KMM_LLM_FALLBACK_API_KEY", "dummy-sn")
    monkeypatch.setenv("KMM_GPT_CRED", "dummy-gpt")
    monkeypatch.setenv("KMM_LLM_FALLBACKS", json.dumps([{"provider": "openai-responses", "base_url": "http://127.0.0.1:18798/v1/responses", "model": "gpt-6.3-astra", "api_key_env": "KMM_GPT_CRED", "timeout": 65}]))
    try:
        a = lm.LlmKnowledgeAnalyzer()
        assert len(a.targets) == 3
        ko = a.analyze({"title": "Failover", "content": "Long enough article body to test failover and thinking/json flags."})
        assert ko.metadata["extractor"] == "llm/openai-compatible:sensenova-6.8-flash-lite"
        assert "deepseek-chat" in ko.metadata["llm_fallback_from"]
        assert calls[0][1].get("response_format") == {"type": "json_object"}
        assert calls[1][1].get("thinking") == {"type": "disabled"}

        # Primary circuit is now open; tripping SenseNova falls through to Tier 3 GPT Responses SSE
        monkeypatch.setattr(FakeSess, "post", lambda self, url, json=None, **kw: (
            (_ for _ in ()).throw(RuntimeError("sense down")) if "sensenova" in url
            else FakeResp(text='event: response.completed\ndata: {"type":"response.completed","response":{"output":[{"content":[{"text":"{\\"summary\\": \\"gpt sse ok\\", \\"claims\\": [{\\"text\\": \\"c2\\", \\"evidence\\": \\"e2\\", \\"confidence\\": 0.9}]}"}]}]}}\n', content_type="text/event-stream")
        ))
        ko2 = lm.LlmKnowledgeAnalyzer().analyze({"title": "Tier3", "content": "Article text routed straight past tripped primary and failing secondary to GPT."})
        assert ko2.metadata["extractor"] == "llm/openai-responses:gpt-6.3-astra"
        assert ko2.summary == "gpt sse ok"

        # Map all fail skips Reduce immediately
        a.chunk_chars = 30
        reduce_calls = []

        def fail_map_call(prompt, timeout=None):
            reduce_calls.append(prompt)
            raise RuntimeError("chunk boom")

        monkeypatch.setattr(a, "_call_llm_json", fail_map_call)
        sample_chunks = a._split_chunks("chunk one body text! " * 6)
        with pytest.raises(RuntimeError, match="all LLM map chunks failed"):
            a._llm_analyze({"content": "chunk one body text! " * 6}, "article")
        assert len(reduce_calls) == len(sample_chunks)
        assert not any("Analyze this" in p for p in reduce_calls)
    finally:
        lm.clear_llm_circuit_breakers()


def test_fts5_cjk_bigram_and_schema_migration(tmp_path: Path):
    import sqlite3
    from contextlib import closing
    from notes_rag.index import LocalNotesIndex, default_index_path, escape_fts_query

    assert '"深度"' in escape_fts_query("深度学习", expand_cjk_bigrams=True)
    assert '"学习"' in escape_fts_query("深度学习", expand_cjk_bigrams=True)
    assert escape_fts_query("深度学习") == '"深度学习"'

    notes_dir = tmp_path / "notes"
    sub = notes_dir / "专业技术" / "深度学习指南"
    sub.mkdir(parents=True)
    (sub / "深度学习指南.md").write_text("# 深度学习指南\n\n强化学习与深度学习优化方法。", encoding="utf-8")

    db_path = default_index_path(notes_dir)
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.executescript(
            "CREATE TABLE docs (id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE NOT NULL, abs_path TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, title TEXT NOT NULL, category TEXT NOT NULL, content TEXT NOT NULL);"
            "CREATE VIRTUAL TABLE docs_fts USING fts5(title, category, content, tokenize='unicode61');"
        )
        conn.execute("INSERT INTO docs(rel_path, abs_path, mtime_ns, size, title, category, content) VALUES ('stale', 'stale', 1, 1, 'old', 'c', 'old')")

    idx = LocalNotesIndex(notes_dir, db_path, sync_ttl=0.0)
    idx.sync(force=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        ver = conn.execute("SELECT value FROM meta WHERE key = 'schema_ver'").fetchone()["value"]
        assert ver == "v2_cjk_bigram"
        assert conn.execute("SELECT d.title FROM docs_fts f JOIN docs d ON f.rowid = d.id WHERE docs_fts MATCH ?", (escape_fts_query("深度", expand_cjk_bigrams=True),)).fetchall()
        assert conn.execute("SELECT d.title FROM docs_fts f JOIN docs d ON f.rowid = d.id WHERE docs_fts MATCH ?", (escape_fts_query("深度学习", expand_cjk_bigrams=True),)).fetchall()
    hits = idx.search("深度学习")
    assert hits and hits[0]["title"] == "深度学习指南"


def test_pipeline_no_negative_video_cache_and_deepcopy(monkeypatch, tmp_path: Path):
    from knowledge_collector import pipeline as pipe_mod

    pipe_mod.clear_extract_cache()
    monkeypatch.setenv("KMM_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("KMM_CATEGORIES", "Technology,Other")
    monkeypatch.setenv("KMM_EXTRACT_CACHE_TTL", "60")
    calls = {"n": 0}

    def fake_video(url: str, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"title": url, "content": url, "source_type": "video", "source_ref": url, "extractor": "failed", "transcript": "", "metadata": {"platform": "youtube", "_metadata_ok": False, "extraction_error": "transient error"}}
        return {"title": "OK Video", "content": "Valid video transcript body", "source_type": "video", "source_ref": url, "extractor": "mock", "transcript": "Valid video transcript body", "metadata": {"platform": "youtube", "_metadata_ok": True, "outbound_links": []}}

    monkeypatch.setattr(pipe_mod, "fetch_video_material", fake_video)
    with pytest.raises(RuntimeError, match="transient error"):
        pipe_mod.ingest_link("https://www.youtube.com/watch?v=retry123", dry_run=True, expand_citations_flag=False, use_cache=True)

    res = pipe_mod.ingest_link("https://www.youtube.com/watch?v=retry123", dry_run=True, expand_citations_flag=False, use_cache=True)
    assert res["cache_hit"] is False and calls["n"] == 2

    m1, h1 = pipe_mod._extract_material("https://www.youtube.com/watch?v=retry123", source_kind="video", use_cache=True)
    assert h1 is True
    m1["metadata"]["mutated"] = True
    m2, h2 = pipe_mod._extract_material("https://www.youtube.com/watch?v=retry123", source_kind="video", use_cache=True)
    assert h2 is True and "mutated" not in m2["metadata"]

    # Singleflight deduplicates concurrent extraction of the same URL
    web_calls = {"n": 0}
    started = threading.Event()
    release = threading.Event()

    def slow_web(url: str, strategy: str = "auto"):
        web_calls["n"] += 1
        started.set()
        release.wait(timeout=3.0)
        return {"title": "SF", "content": "Singleflight extracted body content for concurrency check.", "extractor": "mock", "metadata": {"outbound_links": []}}

    monkeypatch.setattr(pipe_mod, "fetch_url_material", slow_web)
    out: list[tuple[str, bool]] = []

    def worker():
        mat, hit = pipe_mod._extract_material("https://example.com/singleflight-test", source_kind="web", use_cache=True)
        out.append((mat["title"], hit))

    t1 = threading.Thread(target=worker)
    t1.start()
    started.wait(timeout=2.0)
    t2 = threading.Thread(target=worker)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert web_calls["n"] == 1
    assert sorted(h for _, h in out) == [False, True]
    pipe_mod.clear_extract_cache()


def test_search_notes_outer_timeout(monkeypatch, tmp_path: Path):
    from notes_rag import NotesRAGManager

    mgr = NotesRAGManager()
    monkeypatch.setenv("KMM_SEARCH_TIMEOUT", "0.5")
    monkeypatch.setattr(mgr, "_search_local_markdown", lambda q, d=None: [{"title": "Local Hit", "content": "Matched note", "score": 0.9, "url": "local", "source": "local_note"}])
    monkeypatch.setattr(mgr, "_search_state_db", lambda q: [])
    monkeypatch.setattr(mgr, "_search_hindsight", lambda q: (time.sleep(2.0) or []))
    monkeypatch.setattr(mgr, "_search_gbrain", lambda q: [])

    t0 = time.monotonic()
    hits = mgr.search("Local Hit")
    assert time.monotonic() - t0 < 1.5
    assert hits and hits[0]["title"] == "Local Hit"


def test_read_note_containment_and_remote_verification(monkeypatch, tmp_path: Path):
    import cloud_sync
    from knowledge_collector.note_generator import generate_note, render_obsidian_note
    from knowledge_collector.pipeline import read_note

    notes_dir = tmp_path / "notes"
    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_dir))
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,其他")
    monkeypatch.setenv("KMM_ALLOWED_REMOTE_PREFIXES", "onedrive:Obsidian/学习笔记")
    monkeypatch.setenv("KMM_SYNC_REMOTE", "onedrive:Obsidian/学习笔记")

    note = generate_note(
        {
            "title": "Readback Check https://x.com/user/status/12345",
            "content": "ESP32-S3 hardware selection guide without leaking https://example.com/path/to/page.html.",
            "source_ref": "https://x.com/user/status/12345",
        },
        layout="obsidian",
        category="专业技术",
        enrichment={"local_related": [{"title": "Ref Note", "source": "local_note", "snippet": "## Heading Two\nBody line"}], "wikilinks": ["[[Ref Note]]"]},
    )
    md_text = Path(note["note_path"]).read_text(encoding="utf-8")
    assert "## Heading Two" not in md_text
    assert "- [[Ref Note]] (local_note) — Heading Two Body line" in md_text

    # URL fragments should not pollute keywords/tags
    from knowledge_collector.analysis import _keywords
    kws = _keywords("ESP32 guide https://x.com/0xlangeai/status/2133135007782940765", limit=8)
    assert not any(bad in kws for bad in ("https", "http", "com", "xlangeai", "status"))

    # Remote readback parsing (match and miss)
    monkeypatch.setattr(
        cloud_sync.subprocess,
        "run",
        lambda cmd, capture_output=True, text=True, env=None, timeout=20: type(
            "R", (), {"returncode": 0, "stdout": json.dumps([{"Name": Path(note["note_path"]).name, "Size": 1234, "ModTime": "2026-12-22T13:22:17Z", "IsDir": False, "ID": "abc!1"}]), "stderr": ""}
        )(),
    )
    res = read_note(note["note_path"], verify_remote=True)
    assert res["ok"] is True
    assert res["remote_verification"]["verified"] is True
    assert res["remote_verification"]["size"] == 1234
    assert "## 核心结论与摘要" in res["content"]

    miss = cloud_sync.verify_remote_file("onedrive:Obsidian/学习笔记/专业技术/Demo", "missing.md")
    assert miss["verified"] is False

    # Containment blocks outside path & non-.md
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(PermissionError, match="outside KMM_NOTES_DIR"):
        read_note(str(outside), verify_remote=False)
    with pytest.raises(PermissionError, match="outside KMM_NOTES_DIR"):
        read_note(str(notes_dir / "专业技术" / ".." / ".." / "outside.md"), verify_remote=False)
    with pytest.raises(PermissionError, match="Only Markdown"):
        read_note(note["knowledge_path"], verify_remote=False)


def test_llm_simplified_chinese_prompt_and_mcp_read_note(monkeypatch):
    from knowledge_collector import llm_analyzer as lm
    import mcp_server

    captured: list[str] = []
    monkeypatch.delenv("KMM_OUTPUT_LANGUAGE", raising=False)
    monkeypatch.setenv("KMM_LLM_PROVIDER", "openai")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy")
    a = lm.LlmKnowledgeAnalyzer()
    a.chunk_chars = 40

    def fake_call(prompt: str, timeout=None):
        captured.append(prompt)
        return {"summary": "中文摘要", "claims": [{"text": "结论", "evidence": "依据", "confidence": 0.9}]}

    monkeypatch.setattr(a, "_call_llm_json", fake_call)
    a._llm_analyze({"content": "chunk one body text for prompt test! " * 3}, "article")
    assert captured and all("Simplified Chinese" in p for p in captured)
    assert "Analyze this " in captured[-1]
    assert "kmm_read_note" in mcp_server.TOOLS
    assert mcp_server.SERVER_INFO["version"] == "0.5.0"
