"""Tests for KMM v0.5.0: inline media preservation, batched VLM, adaptive multi-model routing, and dual-file Obsidian output."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from PIL import Image


def _png_bytes(width: int, height: int, color: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_x_draftjs_media_and_tweet_photos_preserved(monkeypatch):
    from knowledge_collector.channels import x as x_mod

    payload = {
        "tweet": {
            "url": "https://x.com/testuser/status/999001",
            "created_at": "2026-12-20T10:00:00Z",
            "lang": "zh",
            "text": "Article intro",
            "author": {"name": "Tester", "screen_name": "testuser"},
            "article": {
                "title": "Desktop Robot Architecture",
                "cover_media": {
                    "media_info": {
                        "original_img_url": "https://pbs.twimg.com/media/cover1.jpg",
                        "original_img_width": 1200,
                        "original_img_height": 675,
                    }
                },
                "media_entities": [
                    {
                        "media_id": "m101",
                        "media_info": {
                            "__typename": "ApiImage",
                            "original_img_url": "https://pbs.twimg.com/media/arch1.png",
                            "original_img_width": 1000,
                            "original_img_height": 700,
                        },
                    }
                ],
                "content": {
                    "blocks": [
                        {"type": "header-two", "text": "硬件选型", "entityRanges": []},
                        {"type": "unstyled", "text": "参考 GitHub 仓库", "entityRanges": [{"key": 0, "offset": 3, "length": 6}]},
                        {"type": "atomic", "text": " ", "entityRanges": [{"key": 1, "offset": 0, "length": 1}]},
                        {"type": "atomic", "text": " ", "entityRanges": [{"key": 2, "offset": 0, "length": 1}]},
                    ],
                    "entityMap": {
                        "0": {"type": "LINK", "data": {"url": "https://github.com/example/bot"}},
                        "1": {"type": "MEDIA", "data": {"caption": "系统架构图", "mediaItems": [{"mediaId": "m101"}]}},
                        "2": {"type": "DIVIDER", "data": {}},
                    },
                },
            },
        }
    }

    monkeypatch.setattr(x_mod, "http_get_json", lambda url, timeout=20: payload)
    res = x_mod.XAdapter().fetch("https://x.com/testuser/status/999001")
    body = res.content_blocks[0]["text"]
    assert res.title == "Desktop Robot Architecture"
    assert "![系统架构图](https://pbs.twimg.com/media/arch1.png)" in body
    assert "---" in body
    assert "[GitHub](https://github.com/example/bot)" in body
    assert "https://pbs.twimg.com/media/cover1.jpg" in res.image_assets
    assert "https://pbs.twimg.com/media/arch1.png" in res.image_assets
    assert len(res.metadata["image_entries"]) == 2

    tweet_only = {
        "tweet": {
            "url": "https://x.com/testuser/status/999002",
            "created_at": "2026-12-20T10:00:00Z",
            "lang": "en",
            "text": "Quick robot demo photo",
            "author": {"name": "Tester", "screen_name": "testuser"},
            "media": {"photos": [{"url": "https://pbs.twimg.com/media/snap1.jpg", "width": 800, "height": 600}]},
        }
    }
    monkeypatch.setattr(x_mod, "http_get_json", lambda url, timeout=20: tweet_only)
    res2 = x_mod.XAdapter().fetch("https://x.com/testuser/status/999002")
    assert "![配图1](https://pbs.twimg.com/media/snap1.jpg)" in res2.content_blocks[0]["text"]
    assert res2.image_assets == ["https://pbs.twimg.com/media/snap1.jpg"]


def test_html_fragment_preserves_inline_images_and_filters_noise():
    from bs4 import BeautifulSoup
    from knowledge_collector.channels._http import extract_html_fragment

    html = """
    <div id="js_content">
      <h2>核心原理</h2>
      <p>正文包含 <a href="https://github.com/foo/bar">项目源码</a> 与配图。</p>
      <img src="data:image/svg+xml;base64,AAA" alt="blank" />
      <img src="https://cdn.example.com/user-avatar.png" alt="avatar" />
      <img data-src="https://mmbiz.qpic.cn/mmbiz_png/real_diagram/640" alt="整体架构图" />
    </div>
    """
    node = BeautifulSoup(html, "html.parser").select_one("#js_content")
    text, links, imgs = extract_html_fragment(node, link_limit=30)
    assert "## 核心原理" in text
    assert "项目源码" in text
    assert "![整体架构图](https://mmbiz.qpic.cn/mmbiz_png/real_diagram/640)" in text
    assert imgs == ["https://mmbiz.qpic.cn/mmbiz_png/real_diagram/640"]
    assert any(lnk["url"] == "https://github.com/foo/bar" for lnk in links)


def test_download_rewrite_and_vlm_plus_fallbacks(monkeypatch, tmp_path: Path):
    from knowledge_collector import llm_analyzer as llm_mod
    from knowledge_collector import media_assets as ma_mod
    from knowledge_collector import scene_detector as sd_mod

    big_png = _png_bytes(640, 480, (20, 90, 180))
    tiny_png = _png_bytes(48, 48, (255, 0, 0))
    dup_png = _png_bytes(640, 480, (20, 90, 180))

    class FakeResp:
        def __init__(self, data: bytes):
            self._data = data
            self.headers = {"Content-Length": str(len(data))}

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=65536):
            yield self._data

        def close(self):
            return None

    class FakeSession:
        def get(self, url, headers=None, timeout=15, stream=True):
            if "tiny" in url:
                return FakeResp(tiny_png)
            if "dup" in url:
                return FakeResp(dup_png)
            return FakeResp(big_png)

    monkeypatch.setattr(ma_mod, "get_pooled_session", lambda force_direct=False: FakeSession())

    entries = [
        {"url": "http://127.0.0.1/ssrf.png", "caption": "local"},
        {"url": "https://cdn.example.com/tiny-icon.png", "caption": "icon"},
        {"url": "https://cdn.example.com/diagram1.png", "caption": "架构对比"},
        {"url": "https://cdn.example.com/dup-diagram.png", "caption": "重复图"},
    ]
    saved = ma_mod.download_article_images(entries, tmp_path / "assets", source_url="https://x.com/u/status/1")
    assert len(saved) == 1
    assert saved[0]["rel_path"] == "assets/img_01.png"
    assert Path(saved[0]["local_path"]).exists()

    monkeypatch.setenv("KMM_BROKER_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("KMM_GPT_API_KEY", "dummy-broker-key")

    class FakePostResp:
        def __init__(self, text: str = "", json_data: dict[str, Any] | None = None, ctype: str = "text/event-stream"):
            self.text = text
            self._json = json_data or {}
            self.headers = {"Content-Type": ctype}

        def raise_for_status(self):
            return None

        def json(self):
            return self._json

    vlm_json = json.dumps(
        {
            "figures": [
                {
                    "index": 1,
                    "caption": "桌面机器人选型与总线拓扑图",
                    "kind": "diagram",
                    "extracted_markdown": "| 型号 | 算力 | 定位 |\n| --- | --- | --- |\n| ESP32-S3 | MCU | 入门 |\n| RK3576 | 6 TOPS | 进阶 |",
                }
            ]
        },
        ensure_ascii=False,
    )
    sse_payload = f'data: {{"type":"response.output_text.done","text":{json.dumps(vlm_json, ensure_ascii=False)}}}\n\ndata: [DONE]\n'

    calls: list[str] = []

    class FakeLlmSession:
        def post(self, url, json=None, headers=None, timeout=55, **kwargs):
            calls.append(url)
            if url.endswith("/v1/responses"):
                return FakePostResp(text=sse_payload, ctype="text/event-stream")
            return FakePostResp(json_data={"choices": [{"message": {"content": vlm_json}}]}, ctype="application/json")

    monkeypatch.setattr(llm_mod, "_get_llm_session", lambda: FakeLlmSession())
    vlm_out = ma_mod.analyze_diagrams_vlm(saved, title="选型指南")
    assert calls == ["http://127.0.0.1:9999/v1/responses"]
    assert vlm_out[0]["vlm_kind"] == "diagram"
    assert "RK3576" in vlm_out[0]["vlm_markdown"]

    rewritten, unref = ma_mod.rewrite_markdown_image_urls("正文见 ![原图](https://cdn.example.com/diagram1.png)", vlm_out)
    assert "![原图](assets/img_01.png)" in rewritten
    assert unref == []

    # Test RapidOCR fallback when both primary & fallback VLMs fail
    class FailingLlmSession:
        def post(self, url, json=None, headers=None, timeout=55, **kwargs):
            raise RuntimeError("upstream down")

    monkeypatch.setattr(llm_mod, "_get_llm_session", lambda: FailingLlmSession())
    monkeypatch.setattr(sd_mod, "ocr_frame", lambda path: "ESP32 vs RK3576")
    fresh = ma_mod.download_article_images([{"url": "https://cdn.example.com/diagram1.png", "caption": "架构对比"}], tmp_path / "assets2")
    ocr_out = ma_mod.analyze_diagrams_vlm(fresh, title="OCR测试")
    assert ocr_out[0]["vlm_kind"] == "ocr"
    assert "ESP32 vs RK3576" in ocr_out[0]["vlm_markdown"]


def test_adaptive_multi_model_routing_and_compile_failover(monkeypatch, tmp_path: Path):
    from knowledge_collector import llm_analyzer as llm_mod

    llm_mod.clear_llm_circuit_breakers()
    sel_file = tmp_path / "model-selection.json"
    sel_file.write_text(json.dumps({"global": ["openai-codex", "gpt-6.2-sol"]}), encoding="utf-8")

    monkeypatch.setenv("KMM_BROKER_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("KMM_GPT_API_KEY", "dummy-key")
    monkeypatch.setenv("KMM_MODEL_SELECTION_FILE", str(sel_file))
    monkeypatch.setenv("KMM_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("KMM_LLM_MODEL", "deepseek-flash")
    monkeypatch.setenv("KMM_LLM_BASE_URL", "http://127.0.0.1:9999/deepseek/v1/chat/completions")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy-key")
    monkeypatch.setenv(
        "KMM_LLM_FALLBACKS",
        json.dumps(
            [
                {"provider": "openai-compatible", "base_url": "http://127.0.0.1:9999/sensenova/v1/chat/completions", "model": "kimi-k3", "api_key_env": "KMM_GPT_API_KEY", "tier": "deep"},
                {"provider": "openai-compatible", "base_url": "http://127.0.0.1:9999/deepseek/v1/chat/completions", "model": "deepseek-v4-pro", "api_key_env": "KMM_GPT_API_KEY", "tier": "deep"},
            ]
        ),
    )

    analyzer = llm_mod.LlmKnowledgeAnalyzer()
    deep_order = [t.model for t in analyzer.select_targets(task_kind="deep_note", model_profile="auto")]
    fast_order = [t.model for t in analyzer.select_targets(task_kind="deep_note", model_profile="fast")]
    override_order = [t.model for t in analyzer.select_targets(task_kind="deep_note", model_override="sensenova/kimi-k3")]
    assert deep_order[0] == "gpt-6.2-sol"
    assert deep_order[-1] == "deepseek-flash"
    assert fast_order[0] == "deepseek-flash"
    assert override_order[0] == "kimi-k3"

    # Failover from gpt-6.2-sol (/v1/responses) to next healthy deep model (kimi-k3)
    compiled_body = "\n".join(
        [
            "---",
            "title: ignore me",
            "---",
            "# Desktop Robot",
            "",
            "## 📖 概览与核心结论",
            "【原文依据】本文系统梳理了从 29 元 ESP32-S3 到 RK3576 桌面 AI 机器人的全链路方案与实操避坑清单。",
            "",
            "## 🧠 核心框架与原理图解",
            "![架构图](assets/img_01.png)",
            "",
            "## 🔍 核心知识点深度拆解",
            "【原文依据】详细对比了算力、麦克风阵列、舵机接口、电源管理与散热门槛。\n" * 6,
            "",
            "## 🌐 知识点延伸与横向扩展",
            "【延伸扩展】补充开源项目 Stack-chan 与 MCP Voice Gateway 的架构耦合关系。",
        ]
    )

    attempted: list[str] = []

    class FailoverSession:
        def post(self, url, json=None, headers=None, timeout=60, **kwargs):
            attempted.append(f"{url}|{json.get('model')}")
            if json.get("model") == "gpt-6.2-sol":
                raise RuntimeError("codex quota reached")
            return type(
                "R",
                (),
                {
                    "headers": {"Content-Type": "application/json"},
                    "text": "",
                    "raise_for_status": lambda self: None,
                    "json": lambda self: {"choices": [{"message": {"content": f"```markdown\n{compiled_body}\n```"}}]},
                },
            )()

    monkeypatch.setattr(llm_mod, "_get_llm_session", lambda: FailoverSession())
    md_out, model_used = analyzer.compile_study_note(
        title="Desktop Robot",
        content="ESP32-S3 and RK3576 body " * 20,
        category="专业技术",
        figures=[{"index": 1, "rel_path": "assets/img_01.png", "width": 800, "height": 600, "caption": "架构图"}],
    )
    assert attempted[0].endswith("|gpt-6.2-sol")
    assert "kimi-k3" in model_used
    assert md_out.startswith("## 📖 概览与核心结论")
    assert not md_out.startswith("---")


def test_citation_expander_scoring_and_channel_routing(monkeypatch):
    from knowledge_collector import citation_expander as ce
    from knowledge_collector import web as web_mod

    cands = ce.extract_candidate_citations(
        "Follow [作者主页](https://x.com/someone) and [开源仓库](https://github.com/org/ai-bot)",
        source_url="https://x.com/someone/status/123",
        max_refs=5,
    )
    assert cands[0]["url"] == "https://github.com/org/ai-bot"
    assert cands[0]["score"] > cands[1]["score"]

    seen_strategies: list[str] = []

    def fake_fetch(url, strategy="auto", budget_seconds=20.0):
        seen_strategies.append(strategy)
        return {
            "title": "AI Bot Repo",
            "content": "# AI Bot Repo\nAuthor: org\nSource: https://github.com/org/ai-bot\nOpen source modular desktop AI robot stack.",
            "extractor": "channel/github",
        }

    monkeypatch.setattr(web_mod, "fetch_url_material", fake_fetch)
    refs = ce.expand_citations([cands[0]], max_refs=1)
    assert seen_strategies == ["auto"]
    assert refs[0]["ok"] is True
    assert not refs[0]["summary"].startswith("Author:")
    assert "Open source modular desktop AI robot stack" in refs[0]["summary"]


def test_pipeline_v5_dual_file_assets_no_self_link_and_dry_run_clean(monkeypatch, tmp_path: Path):
    from knowledge_collector import llm_analyzer as llm_mod
    from knowledge_collector import media_assets as ma_mod
    from knowledge_collector import pipeline as pipe_mod
    from knowledge_collector.channels import x as x_mod
    from mcp_server import TOOLS
    from notes_rag import create_note

    notes_root = tmp_path / "notes"
    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_root))
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,社会,艺术,音乐,财经与商业,其他")
    monkeypatch.setenv("KMM_ALLOWED_REMOTE_PREFIXES", "onedrive:Obsidian/Study Notes")
    monkeypatch.setenv("KMM_BROKER_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("KMM_GPT_API_KEY", "dummy-key")
    monkeypatch.setenv("KMM_LLM_PROVIDER", "openai-responses")
    monkeypatch.setenv("KMM_LLM_BASE_URL", "http://127.0.0.1:9999/v1/responses")
    monkeypatch.setenv("KMM_LLM_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy-key")
    llm_mod.clear_llm_circuit_breakers()

    # Seed existing notes: one unrelated note (should link) and one same-topic note (must NOT self-link)
    create_note("ESP32 Voice Assistant", "ESP32 S3 I2S microphone and speaker guide", domain="专业技术")
    create_note("Desktop Robot Selection", "Existing earlier draft on ESP32 and RK3576", domain="专业技术")

    long_article_body = "【细节】桌面 AI 机器人需要考虑 ESP32-S3、RK3576、电源瞬态、散热风道与机械结构。" * 80
    monkeypatch.setattr(
        x_mod,
        "http_get_json",
        lambda url, timeout=20: {
            "tweet": {
                "url": "https://x.com/builder/status/555666",
                "created_at": "2026-12-21T08:00:00Z",
                "lang": "zh",
                "text": "全文发布",
                "author": {"name": "Builder", "screen_name": "builder"},
                "article": {
                    "title": "Desktop Robot Selection",
                    "media_entities": [
                        {"media_id": "m1", "media_info": {"original_img_url": "https://pbs.twimg.com/media/board.png", "original_img_width": 900, "original_img_height": 600}}
                    ],
                    "content": {
                        "blocks": [
                            {"type": "header-two", "text": "硬件对比", "entityRanges": []},
                            {"type": "unstyled", "text": long_article_body, "entityRanges": []},
                            {"type": "atomic", "text": " ", "entityRanges": [{"key": 0, "offset": 0, "length": 1}]},
                        ],
                        "entityMap": {"0": {"type": "MEDIA", "data": {"caption": "主板实拍", "mediaItems": [{"mediaId": "m1"}]}}},
                    },
                },
            }
        },
    )

    sample_png = _png_bytes(800, 500, (10, 140, 90))

    class FakeImgSession:
        def get(self, url, headers=None, timeout=15, stream=True):
            return type(
                "R",
                (),
                {
                    "headers": {"Content-Length": str(len(sample_png))},
                    "raise_for_status": lambda self: None,
                    "iter_content": lambda self, chunk_size=65536: iter([sample_png]),
                    "close": lambda self: None,
                },
            )()

    monkeypatch.setattr(ma_mod, "get_pooled_session", lambda force_direct=False: FakeImgSession())

    compiled_note = "\n".join(
        [
            "## 📖 概览与核心结论",
            "| 维度 | 结论 |\n| --- | --- |\n| 核心方案 | ESP32-S3 入门 -> RK3576 进阶 |",
            "",
            "## 🔍 核心知识点深度拆解",
            "【原文依据】ESP32-S3 负责低成本语音终端，RK3576 适合本地视觉与传感器融合。![主板实拍](assets/img_01.png)",
            "",
            "## 🌐 知识点延伸与横向扩展",
            "【延伸扩展】可结合本地历史笔记 [[ESP32 Voice Assistant]] 完成端到端语音唤醒链路。" + " 详细原理说明与工程取舍。" * 25,
        ]
    )

    def fake_llm_post(url, json=None, headers=None, timeout=60, **kwargs):
        inp_txt = str(json.get("input", ""))
        if "compiled" in inp_txt or "概览与核心结论" in inp_txt:
            out_txt = compiled_note
        else:
            out_txt = json_module_dumps(
                {
                    "summary": "对比 ESP32-S3 与 RK3576 的桌面机器人选型指南。",
                    "category": "专业技术",
                    "category_confidence": 0.95,
                    "claims": [{"text": "ESP32-S3 适合语音前端，RK3576 适合本地计算。", "evidence": "硬件参数对比", "confidence": 0.9}],
                    "concepts": [{"name": "RK3576", "description": "瑞芯微中端边缘 AI SoC"}],
                    "action_items": ["先完成 ESP32 语音验证再升级"],
                    "open_questions": ["电源瞬态压降实测表现"],
                    "risks": ["盲目上高算力主板导致散热和成本失控"],
                    "quality_score": 0.92,
                }
            )
        return type(
            "R",
            (),
            {
                "headers": {"Content-Type": "application/json"},
                "text": "",
                "raise_for_status": lambda self: None,
                "json": lambda self: {"output_text": out_txt},
            },
        )()

    json_module_dumps = lambda d: json.dumps(d, ensure_ascii=False)
    monkeypatch.setattr(
        llm_mod,
        "_get_llm_session",
        lambda: type("S", (), {"post": staticmethod(fake_llm_post)})(),
    )
    monkeypatch.setattr(pipe_mod, "analyze_diagrams_vlm", lambda imgs, title="", **kw: [{**i, "vlm_caption": "主板硬件分布图", "vlm_kind": "photo", "vlm_markdown": ""} for i in imgs])

    # Dry run must have zero disk side effects (except seeded notes)
    dry = pipe_mod.ingest_link(
        "https://x.com/builder/status/555666",
        expand_citations_flag=False,
        sync_remote="onedrive:Obsidian/Study Notes",
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["images_detected"] == 1
    assert not Path(dry["note_path"]).exists()

    # Live run
    live = pipe_mod.ingest_link(
        "https://x.com/builder/status/555666",
        topic="Desktop Robot Selection",
        expand_citations_flag=False,
        dry_run=False,
    )
    main_path = Path(live["note_path"])
    archive_path = Path(live["source_archive_path"])
    asset_path = main_path.parent / "assets" / "img_01.png"

    assert main_path.exists()
    assert archive_path.exists() and archive_path.name == "source.md"
    assert asset_path.exists()
    assert live["images_downloaded"] == 1
    assert live["vlm_diagrams_analyzed"] == 1
    assert "gpt-6.2-sol" in live["model_used"]

    main_md = main_path.read_text(encoding="utf-8")
    src_md = archive_path.read_text(encoding="utf-8")
    assert "[[source|查看完整带图原文存档]]" in main_md
    assert "assets/img_01.png" in main_md
    assert long_article_body[:120] not in main_md  # raw dump must NOT live in main note
    assert long_article_body[:120] in src_md       # full raw article lives in source.md
    assert "assets/img_01.png" in src_md
    assert "https://pbs.twimg.com/media/board.png" not in src_md
    assert "[[Desktop Robot Selection]]" not in main_md  # no self-link in related
    assert "[[Desktop Robot Selection|" not in main_md

    # read_note supports source.md too
    read_src = pipe_mod.read_note(str(archive_path), max_chars=12000, verify_remote=False)
    assert read_src["ok"] is True
    assert "assets/img_01.png" in read_src["content"]

    # Check MCP schema has v0.5.0 options
    props = TOOLS["kmm_ingest_link"]["inputSchema"]["properties"]
    for key in ("download_images", "vlm_diagrams", "deep_note", "save_source_archive", "model_profile", "model"):
        assert key in props


def test_sse_utf8_decoding_without_charset_header():
    import requests
    from knowledge_collector import llm_analyzer as llm_mod
    from knowledge_collector import media_assets as ma_mod

    def _make_iso_sse_response(raw_sse: str) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp.headers["Content-Type"] = "text/event-stream"  # No charset -> requests sets ISO-8859-1!
        resp.encoding = "ISO-8859-1"
        resp._content = raw_sse.encode("utf-8")
        return resp

    cn_md = "## 📖 概览与核心结论\n【原文依据】ESP32-S3 与 RK3576 硬件选型对比"
    llm_sse = f'data: {{"type":"response.output_text.done","text":{json.dumps(cn_md, ensure_ascii=False)}}}\n\ndata: [DONE]\n'
    llm_resp = _make_iso_sse_response(llm_sse)
    decoded = llm_mod._decode_response_text(llm_resp)
    extracted = llm_mod._extract_sse_text(decoded)
    assert "概览与核心结论" in extracted
    assert "ESP32-S3 与 RK3576" in extracted
    assert "ðŸ" not in extracted and "æ¦" not in extracted

    vlm_payload = json.dumps({"figures": [{"index": 1, "caption": "整体方案架构图：云端大脑直连网关", "kind": "diagram", "extracted_markdown": ""}]}, ensure_ascii=False)
    vlm_sse = f'data: {{"type":"response.output_text.done","text":{json.dumps(vlm_payload, ensure_ascii=False)}}}\n\ndata: [DONE]\n'
    vlm_resp = _make_iso_sse_response(vlm_sse)
    parsed = ma_mod._parse_vlm_response({"mode": "responses"}, vlm_resp)
    assert parsed["figures"][0]["caption"] == "整体方案架构图：云端大脑直连网关"
    assert "æ•" not in parsed["figures"][0]["caption"]


def test_rag_and_discovery_exclude_source_md(monkeypatch, tmp_path: Path):
    import sqlite3
    import knowledge_discovery
    from notes_rag import search_notes
    from notes_rag.index import get_notes_index

    notes_root = tmp_path / "notes"
    topic_dir = notes_root / "专业技术" / "RobotNote"
    topic_dir.mkdir(parents=True)
    (topic_dir / "RobotNote.md").write_text("# RobotNote\nESP32 architecture overview.\n", encoding="utf-8")
    (topic_dir / "source.md").write_text("# RobotNote Full Source\nunique_source_only_token_xyz\n", encoding="utf-8")

    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_root))
    idx = get_notes_index(notes_root)
    with sqlite3.connect(str(idx.db_path)) as conn:
        conn.execute(
            "INSERT INTO docs(rel_path, abs_path, mtime_ns, size, title, category, content) VALUES (?, ?, 1, 10, 'source', '专业技术', 'stale source row')",
            ("专业技术/RobotNote/source.md", str(topic_dir / "source.md")),
        )
        idx._known_meta["专业技术/RobotNote/source.md"] = (1, 10)
    idx.invalidate()

    hits = search_notes("RobotNote")
    assert any(h["title"] == "RobotNote" for h in hits)
    assert all(not str(h.get("url", "")).endswith("/source.md") and h.get("title") != "source" for h in hits)
    assert not any(str(h.get("url", "")).endswith("/source.md") for h in search_notes("unique_source_only_token_xyz"))

    disc = knowledge_discovery.discover_new_notes(days=7)
    assert any(item["title"] == "RobotNote" for item in disc)
    assert all(not item["path"].endswith("source.md") for item in disc)


def test_smart_vlm_candidate_selection_and_finalize_orphan_cleanup(tmp_path: Path):
    from PIL import ImageDraw
    from knowledge_collector import media_assets as ma_mod

    stage = tmp_path / "stage"
    stage.mkdir()

    dark_path = stage / "img_01.png"
    Image.new("RGB", (900, 600), (4, 4, 4)).save(dark_path, format="PNG")

    arch_img = Image.new("RGB", (720, 520), (245, 245, 245))
    draw = ImageDraw.Draw(arch_img)
    for y in range(40, 480, 60):
        draw.rectangle([50, y, 660, y + 30], fill=(20, 60, 140))
    arch_path = stage / "img_02.png"
    arch_img.save(arch_path, format="PNG")

    downloaded = [
        {"index": 1, "original_url": "https://cdn.example.com/dark.png", "local_path": str(dark_path), "rel_path": "assets/img_01.png", "width": 900, "height": 600, "caption": "视频封面"},
        {"index": 2, "original_url": "https://cdn.example.com/arch.png", "local_path": str(arch_path), "rel_path": "assets/img_02.png", "width": 720, "height": 520, "caption": "系统架构对比"},
    ]
    ctx = "下面详细对比硬件参数与系统架构选型：\n![系统架构对比](https://cdn.example.com/arch.png)\n避坑清单。"
    selected = ma_mod._select_vlm_candidates(downloaded, 1, context_text=ctx)
    assert len(selected) == 1
    assert selected[0]["index"] == 2

    dest = tmp_path / "note" / "assets"
    dest.mkdir(parents=True)
    stale_orphan = dest / "img_99.png"
    stale_orphan.write_bytes(b"old")
    keep_misc = dest / "notes.txt"
    keep_misc.write_text("keep", encoding="utf-8")

    # Empty downloaded list must NOT wipe existing assets
    assert ma_mod.finalize_assets_dir([], dest) == []
    assert stale_orphan.exists()

    finalized = ma_mod.finalize_assets_dir(downloaded, dest)
    assert len(finalized) == 2
    assert (dest / "img_01.png").exists() and (dest / "img_02.png").exists()
    assert ((dest / "img_02.png").stat().st_mode & 0o777) == 0o644
    assert not stale_orphan.exists()
    assert keep_misc.exists()


def test_channels_csdn_github_xhs_web_bs4_and_citation_denoise(monkeypatch):
    from knowledge_collector import citation_expander as ce
    from knowledge_collector import web as web_mod
    from knowledge_collector.channels import csdn, github, xiaohongshu

    csdn_html = (
        "<html><head><title>CSDN Guide</title></head><body>"
        "<h1 id='articleContentId'>CSDN 架构实战</h1><span class='follow-nickName'>AuthorA</span>"
        "<div id='content_views'><p>正文开始</p>"
        "<img data-src='https://img-blog.csdnimg.cn/arch1.png' alt='架构图' />"
        "<div class='recommend-box'>推荐广告</div></div></body></html>"
    )
    monkeypatch.setattr(csdn, "http_get", lambda url, timeout=20, impersonate=True, headers=None: (200, url, csdn_html))
    c_res = csdn.CsdnAdapter().fetch("https://blog.csdn.net/u/article/details/1")
    assert c_res.image_assets == ["https://img-blog.csdnimg.cn/arch1.png"]
    assert "推荐广告" not in c_res.content_blocks[0]["text"]

    gh_readme = "# Demo\n\n![System](docs/system.png)\n![Ext](https://cdn.example.com/ext.png)\n"
    monkeypatch.setattr(github, "http_get", lambda url, timeout=20, impersonate=False: (200, url, gh_readme if "README.md" in url else "<html></html>"))
    g_res = github.GitHubAdapter().fetch("https://github.com/org/demo")
    assert "https://raw.githubusercontent.com/org/demo/HEAD/docs/system.png" in g_res.image_assets
    assert "https://cdn.example.com/ext.png" in g_res.image_assets

    monkeypatch.delenv("KMM_XHS_INLINE_OCR", raising=False)
    xhs_state = json.dumps({"note": {"noteDetailMap": {"1": {"note": {"title": "小红书笔记", "desc": "干货分享", "user": {"nickname": "作者"}, "imageList": [{"urlDefault": "https://sns-img.xhscdn.com/pic1.jpg"}]}}}}})
    xhs_html = f"<html><body><script>window.__INITIAL_STATE__ = {xhs_state}</script></body></html>"
    ocr_calls: list[str] = []
    monkeypatch.setattr(xiaohongshu, "http_get", lambda url, timeout=20, impersonate=True, headers=None: (200, url, xhs_html))
    monkeypatch.setattr(xiaohongshu, "_ocr_image_url", lambda u: ocr_calls.append(u) or "unused")
    x_res = xiaohongshu.XiaohongshuAdapter().fetch("https://www.xiaohongshu.com/explore/123456")
    assert ocr_calls == []
    assert "![配图1](https://sns-img.xhscdn.com/pic1.jpg)" in x_res.content_blocks[0]["text"]

    bs_out = web_mod._extract_via_bs4("https://example.com/a", "<html><body><article><h2>节1</h2><img src='https://example.com/p.png' alt='流程图' /><p>内容文本</p></article></body></html>")
    assert bs_out["image_assets"] == ["https://example.com/p.png"]

    monkeypatch.setattr(
        web_mod,
        "fetch_url_material",
        lambda url, strategy="auto", budget_seconds=12.0: {
            "title": "X Ref",
            "content": "# X Ref\nAuthor: a\nSource: https://x.com/a/status/1\nhttps://x.com/i/article/999 深度分析正文从这里开始。",
            "extractor": "channel:x",
        },
    )
    ref = ce._fetch_single_citation({"url": "https://x.com/a/status/1", "anchor": "ref", "domain": "x.com"})
    assert ref["summary"].startswith("深度分析正文从这里开始")


def test_fast_mode_analyze_timings_fallback_and_rclone_flags(monkeypatch, tmp_path: Path):
    from cloud_sync import CloudSyncEngine
    from knowledge_collector import llm_analyzer as llm_mod
    from knowledge_collector import pipeline as pipe_mod

    llm_mod.clear_llm_circuit_breakers()
    monkeypatch.setenv("KMM_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("KMM_LLM_API_KEY", "dummy-key")
    monkeypatch.setenv("KMM_LLM_MODEL", "deepseek-chat")
    analyzer = llm_mod.LlmKnowledgeAnalyzer()
    analyzer.chunk_chars = 100

    prompts: list[str] = []

    def fake_json(prompt: str, timeout=None):
        prompts.append(prompt)
        return {"summary": "快速分析摘要", "claims": [{"text": "论点", "evidence": "依据", "confidence": 0.9}]}

    monkeypatch.setattr(analyzer, "_call_llm_json", fake_json)
    ko = analyzer.analyze({"title": "Big Doc", "content": "A" * 25000}, fast_mode=True)
    assert len(prompts) == 1
    assert ko.summary == "快速分析摘要"

    seen_cmds: list[list[str]] = []
    eng = object.__new__(CloudSyncEngine)
    monkeypatch.setattr(eng, "_run", lambda cmd: seen_cmds.append(cmd) or type("P", (), {"returncode": 0, "stderr": ""})())
    monkeypatch.setenv("KMM_ALLOWED_REMOTE_PREFIXES", "onedrive:Obsidian/Study")
    eng.sync_to(str(tmp_path), "onedrive", "Obsidian/Study/Note")
    assert "--transfers" in seen_cmds[0] and "--checkers" in seen_cmds[0]

    # Pipeline timings + model_fallback_from + 0644 file permissions
    notes_root = tmp_path / "notes"
    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_root))
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,社会,艺术,音乐,财经与商业,其他")
    monkeypatch.setattr(
        pipe_mod,
        "_extract_material",
        lambda url, **kw: ({"title": "Perf Note", "content": "正文内容测试 " * 30, "content_blocks": [], "source_type": "web", "source_ref": url, "extractor": "test", "metadata": {}, "image_assets": []}, False),
    )

    class StubLlm:
        available = True
        last_compile_fallback_from = "openai-responses/gpt-6.3-astra: timeout"

        def analyze(self, material, source_type="article", *, allowed_categories=None, fast_mode=False):
            return llm_mod.KnowledgeAnalyzer().analyze(material, source_type)

        def compile_study_note(self, **kwargs):
            return "## 📖 概览与核心结论\n【原文依据】测试编译内容足够长。" + "细节补充。" * 30, "openai-compatible/kimi-k3"

    monkeypatch.setattr(pipe_mod, "LlmKnowledgeAnalyzer", lambda: StubLlm())
    res = pipe_mod.ingest_link("https://example.com/perf", topic="Perf Note", expand_citations_flag=False, enrich_local_flag=False, dry_run=False)
    assert res["model_used"] == "openai-compatible/kimi-k3"
    assert res["model_fallback_from"] == "openai-responses/gpt-6.3-astra: timeout"
    assert {"extract_s", "stage1_and_media_s", "compile_s", "write_s", "sync_s", "total_s"} <= set(res["timings"])
    assert (Path(res["note_path"]).stat().st_mode & 0o777) == 0o644
    assert (Path(res["source_archive_path"]).stat().st_mode & 0o777) == 0o644


def test_video_keyframes_persisted_into_image_assets(monkeypatch, tmp_path: Path):
    from knowledge_collector import scene_detector as sd_mod
    from knowledge_collector import video as vid_mod

    kf_dir = tmp_path / "kf"
    kf_dir.mkdir()
    frame_file = kf_dir / "frame_0000.jpg"
    Image.new("RGB", (640, 360), (90, 130, 200)).save(frame_file, format="JPEG")

    monkeypatch.setattr(vid_mod, "extract_metadata", lambda url, proxy=None: {"title": "Vid Demo", "id": "v1", "uploader": "Ch", "thumbnail": "https://i.ytimg.com/vi/v1/hqdefault.jpg", "_metadata_ok": True, "_canonical_url": url, "_platform": "youtube"})
    monkeypatch.setattr(vid_mod, "extract_subtitles", lambda url, languages=None, proxy=None: [{"start": 0.0, "end": 5.0, "text": "hello demo"}])
    monkeypatch.setattr(sd_mod, "extract_remote_video_timeline", lambda url, **kw: [{"timestamp": "00:00:02.000", "keyframe": str(frame_file), "ocr_text": "架构对比图", "transcript": "hello"}])

    out = vid_mod.fetch_video_material("https://www.youtube.com/watch?v=v1", include_keyframes=True, keep_keyframes_dir=kf_dir)
    assert any(i.get("path") == str(frame_file) for i in out["image_assets"])
    assert any(i.get("url") == "https://i.ytimg.com/vi/v1/hqdefault.jpg" for i in out["image_assets"])


def test_read_note_category_topic_and_mcp_missing_non_error(monkeypatch, tmp_path: Path):
    import mcp_server
    from knowledge_collector.note_generator import generate_note
    from knowledge_collector.pipeline import read_note

    notes_dir = tmp_path / "notes"
    monkeypatch.setenv("KMM_NOTES_DIR", str(notes_dir))
    monkeypatch.setenv("KMM_CATEGORIES", "专业技术,其他")
    generate_note(
        {"title": "Topic Lookup Check", "content": "ESP32 and RK3576 overview body text.", "source_ref": "https://x.com/test/status/1"},
        layout="obsidian",
        category="专业技术",
        note_title="Topic Lookup Check",
    )

    res = read_note(category="专业技术", topic="Topic Lookup Check", verify_remote=False)
    assert res["ok"] is True
    assert res["exists"] is True
    assert "Topic Lookup Check" in res["content"]

    missing_call = mcp_server.handle_tool_call(
        "kmm_read_note",
        {"category": "专业技术", "topic": "不存在的笔记", "verify_remote": False},
    )
    assert missing_call.get("isError", False) is False
    payload = json.loads(missing_call["content"][0]["text"])
    assert payload["ok"] is False
    assert payload["exists"] is False

    denied_call = mcp_server.handle_tool_call(
        "kmm_read_note",
        {"note_path": "/etc/passwd", "verify_remote": False},
    )
    assert denied_call.get("isError") is True


def test_x_adapter_timeout_retry_and_direct_proxy_fallback(monkeypatch):
    import requests
    from knowledge_collector.channels import x as x_mod

    ok_payload = {
        "tweet": {
            "url": "https://x.com/testuser/status/999003",
            "created_at": "2026-12-22T10:00:00Z",
            "lang": "zh",
            "text": "Recovered X content",
            "author": {"name": "Tester", "screen_name": "testuser"},
        }
    }

    calls_retry: list[tuple[str, int, Any]] = []

    def flaky_retry(url: str, *, timeout: int = 20, proxy: str | None = None):
        calls_retry.append((url, timeout, proxy))
        if len(calls_retry) == 1:
            raise requests.exceptions.ReadTimeout("SOCKS read timed out")
        return ok_payload

    monkeypatch.setattr(x_mod, "http_get_json", flaky_retry)
    res1 = x_mod.XAdapter().fetch("https://x.com/testuser/status/999003")
    assert res1.extraction_quality == "high"
    assert [c[1:] for c in calls_retry] == [(12, None), (10, None)]

    monkeypatch.setenv("HTTPS_PROXY", "socks5h://127.0.0.1:2080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    calls_direct: list[tuple[str, int, Any]] = []

    def proxy_stalled_twice(url: str, *, timeout: int = 20, proxy: str | None = None):
        calls_direct.append((url, timeout, proxy))
        if proxy != "":
            raise requests.exceptions.ReadTimeout("proxy node stalled")
        return ok_payload

    monkeypatch.setattr(x_mod, "http_get_json", proxy_stalled_twice)
    res2 = x_mod.XAdapter().fetch("https://x.com/testuser/status/999003")
    assert res2.extraction_quality == "high"
    assert [c[1:] for c in calls_direct] == [(12, None), (10, None), (10, "")]


def test_web_fetch_url_material_error_includes_attempts(monkeypatch):
    import pytest
    from knowledge_collector import web as web_mod

    monkeypatch.setattr(web_mod, "_extract_via_channel_adapter", lambda url: {"ok": False, "error": "adapter failed"})

    def boom_html(url: str, *, headers=None, timeout: int = 20):
        raise RuntimeError("connect timeout")

    monkeypatch.setattr(web_mod, "_fetch_html", boom_html)
    with pytest.raises(RuntimeError) as exc_info:
        web_mod.fetch_url_material("https://example.org/test", strategy="simple_page", budget_seconds=5)
    msg = str(exc_info.value)
    assert "connect timeout" in msg
    assert "attempts=" in msg
