from __future__ import annotations

from pathlib import Path
import sys


REPO = Path(__file__).resolve().parent.parent
for _p in (REPO / "src", REPO / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import book_to_skill
import kmm_cli
import sensitive_scan
import sensenova_dispatcher


def test_book_to_skill_pipeline_creates_skill_and_notes(tmp_path: Path):
    book_to_skill.HERMES_SKILLS_DIR = tmp_path / "skills"
    book_to_skill.KMM_STRUCTURED_DIR = tmp_path / "structured"
    source = tmp_path / "sample.md"
    source.write_text("# Chapter 1\n\nUseful content.\n\n\n\n# Chapter 2\n\nMore content.\n", encoding="utf-8")

    result = book_to_skill.run_pipeline(str(source), "sample")

    assert result["ok"] is True
    assert (book_to_skill.HERMES_SKILLS_DIR / "book-sample" / "SKILL.md").exists()
    assert (book_to_skill.KMM_STRUCTURED_DIR / "sample" / "index.md").exists()


def test_kmm_cli_gbrain_orphans_tags_limit(monkeypatch):
    monkeypatch.setattr(kmm_cli, "run_gbrain", lambda args, timeout=30: type("R", (), {"returncode": 0, "stdout": '["a","b","c"]', "stderr": ""})())
    slugs = kmm_cli.get_orphans()
    monkeypatch.setattr(kmm_cli, "run_gbrain", lambda args, timeout=30: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())

    results = kmm_cli.tag_orphans(slugs, limit=2)

    assert slugs == ["a", "b", "c"]
    assert len(results) == 2
    assert all(item["status"] == "ok" for item in results)


def test_kmm_cli_gbrain_compact_uses_known_pages(monkeypatch):
    monkeypatch.setattr(
        kmm_cli,
        "run_gbrain_call",
        lambda tool, payload: [{"date": f"2025-01-0{i}T00:00:00+00:00", "summary": f"old {i}"} for i in range(1, 6)],
    )
    monkeypatch.setattr(kmm_cli, "KNOWN_PAGES", ("knowledge-hub",))

    result = kmm_cli.scan_compaction_candidates(cutoff_days=30, min_entries=5)

    assert len(result) == 1
    assert result[0]["slug"] == "knowledge-hub"


def test_sensenova_dispatcher_reports_missing_script(monkeypatch):
    monkeypatch.setattr(sensenova_dispatcher, "find_skill_script", lambda command: None)
    result = sensenova_dispatcher.dispatch("search", "test")
    assert result["ok"] is False
    assert "script not found" in result["error"]


def test_install_script_deploys_consolidated_scripts():
    content = (REPO / "configs" / "managed_scripts.txt").read_text(encoding="utf-8")
    for name in ("kmm_cli.py", "kmm_mcp_proxy.py", "kmm_health_check.py", "nightly_maintenance.py", "sensenova_dispatcher.py", "book_to_skill.py", "sensitive_scan.py"):
        assert name in content


def test_kmm_cli_analyze_outputs_schema(capsys):
    rc = kmm_cli.main(["analyze", "--text", "KMM should extract useful claims.", "--title", "KMM"])
    assert rc == 0
    assert '"schema_version": "kmm.knowledge_object.v1"' in capsys.readouterr().out


def test_kmm_cli_parse_falls_back_when_commands_missing(monkeypatch, tmp_path: Path):
    source = tmp_path / "sample.md"
    source.write_text("# Sample\n\nPlaintext fallback.\n", encoding="utf-8")
    monkeypatch.setattr(kmm_cli, "MARKITDOWN_BIN", str(tmp_path / "missing-markitdown"))
    monkeypatch.setattr(kmm_cli, "LITEPARSE_BIN", str(tmp_path / "missing-liteparse"))

    result = kmm_cli.parse_document(str(source))
    assert result["ok"] is True
    assert result["engine"] == "plaintext"
    assert "Plaintext fallback" in result["text"]


def test_kmm_cli_shadow_compare_summarizes_counts():
    result = kmm_cli.compare_payloads(
        {"ok": True, "query": "q", "payload": {"layers": {"local_notes": [1], "gbrain": [1, 2]}}},
        {"ok": True, "query": "q", "payload": {"layers": {"local_notes": [], "gbrain": [1]}}},
    )
    assert result["left_counts"]["gbrain"] == 2
    assert result["right_counts"]["local_notes"] == 0


def test_sensitive_scan_flags_private_paths(tmp_path: Path):
    bad = tmp_path / "bad.md"
    bad.write_text("/root/private/path\n", encoding="utf-8")
    payload = sensitive_scan.scan_repo(tmp_path)
    assert payload["ok"] is False
    assert any(item["type"] == "server_absolute_path" for item in payload["findings"])
