"""Offline mocked tests for multi-channel web/social adapters, anti-shell guard, and 5-platform video routing."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import pytest


REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))


def test_x_adapter_long_article_entity_list_and_fallback(monkeypatch):
    from knowledge_collector.channels import CHANNEL_REGISTRY
    from knowledge_collector.channels import x as x_mod

    assert "x" in CHANNEL_REGISTRY
    adapter = CHANNEL_REGISTRY["x"]
    assert adapter.can_handle("https://x.com/0xlangeai/status/2133135007782940765")
    assert adapter.can_handle("https://twitter.com/user/status/123456")

    text_sample = "ESP32 入门极低成本，参考开源固件仓库"
    fx_payload = {
        "code": 200,
        "tweet": {
            "url": "https://x.com/0xlangeai/status/2133135007782940765",
            "text": "",
            "created_at": "Sun Dec 20 10:00:00 +0000 2026",
            "lang": "zh",
            "likes": 500,
            "retweets": 100,
            "views": 20000,
            "author": {"name": "蓝哥AI", "screen_name": "0xlangeai"},
            "article": {
                "title": "从 29 元 ESP32 到进阶 RK3576：桌面 AI 机器人选型指南",
                "cover_media": {"media_info": {"original_img_url": "https://pbs.twimg.com/media/cover.jpg"}},
                "content": {
                    "blocks": [
                        {"type": "header-two", "text": "硬件方案对比", "entityRanges": []},
                        {
                            "type": "unordered-list-item",
                            "text": text_sample,
                            "entityRanges": [{"key": 0, "offset": text_sample.index("开源固件仓库"), "length": len("开源固件仓库")}],
                        },
                        {"type": "ordered-list-item", "text": "语音识别选型", "entityRanges": []},
                        {"type": "ordered-list-item", "text": "舵机与外壳清单", "entityRanges": []},
                        {"type": "blockquote", "text": "避坑提示：先确认供电纹波。", "entityRanges": []},
                    ],
                    "entityMap": [
                        {"key": "0", "value": {"type": "LINK", "data": {"url": "https://github.com/78/xiaozhi-esp32"}}},
                        {"key": "1", "value": {"type": "LINK", "data": {"url": "https://arxiv.org/abs/2401.00001"}}},
                    ],
                },
            },
        },
    }

    monkeypatch.setattr(x_mod, "http_get_json", lambda url, timeout=20: fx_payload)
    content = adapter.fetch("https://x.com/0xlangeai/status/2133135007782940765")
    assert content.extraction_quality == "high"
    assert "从 29 元 ESP32" in content.title
    assert "蓝哥AI (@0xlangeai)" == content.author
    body = content.content_blocks[0]["text"]
    assert "## 硬件方案对比" in body
    assert "- ESP32 入门极低成本，参考[开源固件仓库](https://github.com/78/xiaozhi-esp32)" in body
    assert "1. 语音识别选型" in body
    assert "2. 舵机与外壳清单" in body
    assert "> 避坑提示：先确认供电纹波。" in body
    links = [x["url"] for x in content.metadata["outbound_links"]]
    assert "https://github.com/78/xiaozhi-esp32" in links
    assert "https://arxiv.org/abs/2401.00001" in links

    # Fallback fxtwitter -> vxtwitter when fxtwitter raises
    def fake_json_vx(url, timeout=20):
        if "fxtwitter" in url:
            raise RuntimeError("fx 502")
        return {
            "user_name": "Tester",
            "user_screen_name": "tester",
            "text": "Fallback tweet body with https://github.com/org/repo",
            "tweetURL": "https://x.com/tester/status/999",
        }

    monkeypatch.setattr(x_mod, "http_get_json", fake_json_vx)
    vx_res = adapter.fetch("https://x.com/tester/status/999")
    assert vx_res.extraction_quality == "high"
    assert "Fallback tweet body" in vx_res.content_blocks[0]["text"]


def test_github_adapter_uses_raw_and_html_without_api(monkeypatch):
    from knowledge_collector.channels import github as gh_mod

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    adapter = gh_mod.GitHubAdapter()
    assert adapter.can_handle("https://github.com/mage0535/Knowledge-and-Memory-Management")

    seen_urls: list[str] = []

    def fake_http_get(url, timeout=20, impersonate=False, **kwargs):
        seen_urls.append(url)
        if "api.github.com" in url:
            raise AssertionError("should not call api.github.com without token")
        if url.startswith("https://github.com/"):
            return (
                200,
                url,
                '<html><head><meta name="description" content="KMM Project"></head><body>'
                '<a class="topic-tag">knowledge-management</a></body></html>',
            )
        if url.endswith("HEAD/README.md"):
            return 200, url, "# KMM Repo\n\nSee [Paper](https://arxiv.org/abs/2312.10997) for details."
        raise RuntimeError("not found")

    monkeypatch.setattr(gh_mod, "http_get", fake_http_get)
    res = adapter.fetch("https://github.com/mage0535/Knowledge-and-Memory-Management")
    assert res.extraction_quality == "high"
    assert "KMM Project" in res.content_blocks[0]["text"]
    assert not any("api.github.com" in u for u in seen_urls)
    assert any(l["url"] == "https://arxiv.org/abs/2312.10997" for l in res.metadata["outbound_links"])

    # Blob -> raw.githubusercontent.com
    blob_res = adapter.fetch("https://github.com/org/repo/blob/main/docs/HEAD/README.md")
    assert blob_res.extraction_quality == "high"


def test_zhihu_juejin_arxiv_reddit_wechat_adapters(monkeypatch):
    from knowledge_collector.channels import arxiv as arxiv_mod
    from knowledge_collector.channels import juejin as juejin_mod
    from knowledge_collector.channels import reddit as reddit_mod
    from knowledge_collector.channels import wechat as wechat_mod
    from knowledge_collector.channels import zhihu as zhihu_mod

    # 1. Zhihu: initialData & block detection
    zh = zhihu_mod.ZhihuAdapter()
    init_json = json.dumps({
        "initialState": {
            "entities": {
                "articles": {
                    "123": {
                        "title": "Agent 记忆设计详解",
                        "author": {"name": "技术专栏"},
                        "content": '<p>核心参考 <a href="https://github.com/org/mem">Mem Repo</a></p>',
                    }
                }
            }
        }
    })
    monkeypatch.setattr(
        zhihu_mod,
        "http_get",
        lambda *a, **kw: (200, a[0], f'<html><body><script id="js-initialData">{init_json}</script></body></html>'),
    )
    zh_ok = zh.fetch("https://zhuanlan.zhihu.com/p/123")
    assert zh_ok.extraction_quality == "high"
    assert zh_ok.title == "Agent 记忆设计详解"
    assert zh_ok.metadata["outbound_links"][0]["url"] == "https://github.com/org/mem"

    monkeypatch.setattr(zhihu_mod, "http_get", lambda *a, **kw: (200, a[0], "<html><title>安全验证</title><body>请完成安全验证</body></html>"))
    zh_blocked = zh.fetch("https://zhuanlan.zhihu.com/p/456")
    assert zh_blocked.extraction_quality == "failed"
    assert zh_blocked.metadata["blocked"] is True

    # 2. Juejin: API Markdown
    jj = juejin_mod.JuejinAdapter()
    monkeypatch.setattr(
        juejin_mod,
        "http_post_json",
        lambda *a, **kw: {
            "data": {
                "article_info": {
                    "title": "掘金深入 RAG 实践",
                    "mark_content": "## 引言\n\n参考 [Docs](https://docs.python.org/3/)",
                },
                "author_user_info": {"user_name": "掘金作者"},
            }
        },
    )
    jj_ok = jj.fetch("https://juejin.cn/post/7321000000000000001")
    assert jj_ok.extraction_quality == "high"
    assert jj_ok.author == "掘金作者"
    assert jj_ok.metadata["outbound_links"][0]["url"] == "https://docs.python.org/3/"

    # 3. arXiv: Atom XML + HTML sections
    ax = arxiv_mod.ArxivAdapter()
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Retrieval Augmented Generation Survey</title>
        <summary>We survey RAG techniques in detail.</summary>
        <published>2024-01-01T00:00:00Z</published>
        <author><name>Alice Smith</name></author>
        <category term="cs.CL"/>
      </entry>
    </feed>"""

    def fake_ax_get(url, timeout=20, **kw):
        if "export.arxiv.org" in url:
            return 200, url, atom_xml
        return 200, url, '<html><body><article class="ltx_document"><h2>1 Introduction</h2><p>RAG improves factuality across benchmarks.</p></article></body></html>'

    monkeypatch.setattr(arxiv_mod, "http_get", fake_ax_get)
    ax_ok = ax.fetch("https://arxiv.org/pdf/2312.10997.pdf")
    assert ax_ok.extraction_quality == "high"
    assert ax_ok.title == "Retrieval Augmented Generation Survey"
    assert "RAG improves factuality" in ax_ok.content_blocks[0]["text"]

    # 4. Reddit: RSS fallback when .json fails
    rd = reddit_mod.RedditAdapter()
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>LocalLLaMA Discussion</title>
      <entry>
        <title>Best quantization settings</title>
        <author><name>/u/alice</name></author>
        <updated>2026-01-01T00:00:00Z</updated>
        <content type="html">&lt;p&gt;Check &lt;a href="https://github.com/ggerganov/llama.cpp"&gt;llama.cpp&lt;/a&gt; benchmarks.&lt;/p&gt;</content>
      </entry>
    </feed>"""

    def fake_rd_get(url, timeout=18, **kw):
        if url.endswith(".json"):
            raise RuntimeError("403 Blocked")
        return 200, url, rss_xml

    monkeypatch.setattr(reddit_mod, "http_get", fake_rd_get)
    rd_ok = rd.fetch("https://www.reddit.com/r/LocalLLaMA/comments/abc123/test/")
    assert rd_ok.extraction_quality == "medium"
    assert rd_ok.metadata["via"] == "rss"
    assert rd_ok.metadata["outbound_links"][0]["url"] == "https://github.com/ggerganov/llama.cpp"

    # 5. WeChat: block detection
    wc = wechat_mod.WechatAdapter()
    monkeypatch.setattr(wechat_mod, "http_get", lambda *a, **kw: (200, a[0], "<html><body>当前环境异常，完成验证后即可继续访问</body></html>"))
    wc_blocked = wc.fetch("https://mp.weixin.qq.com/s/test123")
    assert wc_blocked.extraction_quality == "failed"
    assert wc_blocked.metadata["blocked"] is True


def test_web_anti_shell_and_jina_fallback(monkeypatch):
    from knowledge_collector import web as web_mod

    monkeypatch.delenv("KMM_DISABLE_JINA_READER", raising=False)

    assert web_mod._is_blocked_or_js_shell("X", "We've detected that JavaScript is disabled in this browser. Please enable JavaScript.")
    assert web_mod._is_blocked_or_js_shell("Blocked", "Whoa there, pardner! You've been blocked by network security.")
    long_article = "JavaScript is disabled in some legacy browsers, however " + ("detailed technical analysis " * 60)
    assert not web_mod._is_blocked_or_js_shell("Deep JS Guide", long_article)

    monkeypatch.setattr("knowledge_collector.channels.CHANNEL_REGISTRY", {})
    monkeypatch.setattr(web_mod, "_extract_via_scrapling", lambda url, html="": {"ok": False, "error": "skip"})

    def fake_get(url, timeout=20, headers=None, **kw):
        if url.startswith("https://r.jina.ai/"):
            return type(
                "R",
                (),
                {
                    "text": "Title: Recovered Dynamic Article\nMarkdown Content:\n" + ("Rich recovered markdown content about systems. " * 6),
                    "raise_for_status": lambda self: None,
                },
            )()
        return type(
            "R",
            (),
            {
                "text": "<html><head><title>X</title></head><body><p>JavaScript is disabled in this browser.</p></body></html>",
                "raise_for_status": lambda self: None,
            },
        )()

    monkeypatch.setattr(web_mod.requests, "get", fake_get)
    res = web_mod.fetch_url_material("https://dynamic.example.com/post")
    assert res["extractor"] == "jina_reader"
    assert res["title"] == "Recovered Dynamic Article"

    # When everything stays blocked, raise RuntimeError instead of saving garbage
    monkeypatch.setenv("KMM_DISABLE_JINA_READER", "1")
    with pytest.raises(RuntimeError, match="blocked"):
        web_mod.fetch_url_material("https://dynamic.example.com/post")


def test_video_platform_detection_proxy_routing_and_ssr(monkeypatch, tmp_path: Path):
    from knowledge_collector import pipeline as pipe_mod
    from knowledge_collector import video as vid_mod

    # All 5 platforms + short links
    assert vid_mod.detect_platform("https://www.youtube.com/shorts/xyz123") == "youtube"
    assert vid_mod.detect_platform("https://youtu.be/xyz123") == "youtube"
    assert vid_mod.detect_platform("https://www.bilibili.com/video/BV11cZFYxE3W") == "bilibili"
    assert vid_mod.detect_platform("https://b23.tv/abc123") == "bilibili"
    assert vid_mod.detect_platform("https://www.douyin.com/video/7400000000") == "douyin"
    assert vid_mod.detect_platform("https://v.douyin.com/iXyZ123/") == "douyin"
    assert vid_mod.detect_platform("https://www.tiktok.com/@user/video/6718335") == "tiktok"
    assert vid_mod.detect_platform("https://vm.tiktok.com/ZMe123/") == "tiktok"
    assert vid_mod.detect_platform("https://www.kuaishou.com/short-video/3xabc") == "kuaishou"
    assert vid_mod.detect_platform("https://v.kuaishou.com/abc123") == "kuaishou"
    assert pipe_mod.detect_source_kind("https://v.douyin.com/iXyZ123/") == "video"
    assert pipe_mod.detect_source_kind("https://v.kuaishou.com/abc123") == "video"

    # Platform proxy split: CN direct even when HTTPS_PROXY / KMM_VIDEO_PROXY set
    monkeypatch.setenv("HTTPS_PROXY", "socks5h://127.0.0.1:2080")
    monkeypatch.setenv("KMM_VIDEO_PROXY", "socks5h://127.0.0.1:21080")
    monkeypatch.delenv("KMM_CN_VIDEO_PROXY", raising=False)
    assert vid_mod._resolve_proxy_for_platform("bilibili") == ""
    assert vid_mod._resolve_proxy_for_platform("douyin") == ""
    assert vid_mod._resolve_proxy_for_platform("kuaishou") == ""
    assert vid_mod._resolve_proxy_for_platform("youtube") == "socks5h://127.0.0.1:21080"
    assert vid_mod._resolve_proxy_for_platform("tiktok") == "socks5h://127.0.0.1:21080"

    ck = tmp_path / "yt_cookies.txt"
    ck.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    monkeypatch.setenv("KMM_YOUTUBE_COOKIES_FILE", str(ck))
    monkeypatch.setattr(vid_mod.shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)

    yt_cmd = vid_mod._base_ytdlp_cmd(platform="youtube")
    assert "--proxy" in yt_cmd and "socks5h://127.0.0.1:21080" in yt_cmd
    assert "--js-runtimes" in yt_cmd and "node" in yt_cmd
    assert "--cookies" in yt_cmd and str(ck) in yt_cmd

    bili_cmd = vid_mod._base_ytdlp_cmd(platform="bilibili")
    assert "--proxy" in bili_cmd and "" in bili_cmd

    # Even if yt-dlp is missing from systemd PATH, _ytdlp_prefix resolves sibling or python -m yt_dlp
    monkeypatch.setattr(vid_mod.shutil, "which", lambda name: None)
    prefix = vid_mod._ytdlp_prefix()
    assert prefix[-1] in {"yt-dlp", "yt_dlp"}

    # Verify _decode_audio_pcm feeds float32 numpy samples when ffmpeg succeeds
    sample_audio = tmp_path / "demo.m4a"
    sample_audio.write_bytes(b"fake")
    monkeypatch.setattr(vid_mod, "_ffmpeg_bin", lambda: "/usr/bin/ffmpeg")
    pcm_bytes = b"\x00\x00\x00\x00" * 16
    monkeypatch.setattr(
        vid_mod.subprocess,
        "run",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": pcm_bytes, "stderr": b""})(),
    )
    decoded = vid_mod._decode_audio_pcm(sample_audio)
    try:
        import numpy as _np  # noqa: F401
        assert len(decoded) == 16
    except ImportError:
        assert decoded == str(sample_audio)

    # _get_whisper_model tries local_files_only=True first so offline/SOCKS envs load cached model cleanly
    import types

    seen_calls = []

    class FakeWhisperModel:
        def __init__(self, size, device="cpu", compute_type="int8", local_files_only=False):
            seen_calls.append((size, local_files_only))

    vid_mod._WHISPER_CACHE.clear()
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeWhisperModel))
    try:
        m = vid_mod._get_whisper_model("small")
        assert isinstance(m, FakeWhisperModel)
        assert seen_calls == [("small", True)]
    finally:
        vid_mod._WHISPER_CACHE.clear()

    # Kuaishou SSR fallback extracts metadata + direct MP4 URL
    apollo_state = json.dumps({
        "VisionVideoDetailPhoto:3xabc": {
            "caption": "快手 RK3576 实测拆解",
            "photoUrl": "https://cdn.example.com/ks_demo.mp4",
            "duration": 95000,
            "userName": "硬件阿飞",
        }
    })
    monkeypatch.setattr(
        vid_mod,
        "http_get",
        lambda *a, **kw: (200, "https://www.kuaishou.com/short-video/3xabc", f"<html><script>window.__APOLLO_STATE__={apollo_state};</script></html>"),
    )
    ks_meta = vid_mod.extract_metadata("https://www.kuaishou.com/short-video/3xabc")
    assert ks_meta["_metadata_ok"] is True
    assert ks_meta["title"] == "快手 RK3576 实测拆解"
    assert ks_meta["uploader"] == "硬件阿飞"
    assert ks_meta["_direct_media_url"] == "https://cdn.example.com/ks_demo.mp4"

    # ingest_link rejects totally failed video extraction cleanly
    monkeypatch.setattr(
        vid_mod,
        "extract_metadata",
        lambda url, proxy=None: {
            "title": url,
            "id": "bad1",
            "_canonical_url": url,
            "_platform": "youtube",
            "_metadata_ok": False,
            "_extraction_error": "youtube_bot_check_requires_cookies_or_residential_ip",
        },
    )
    monkeypatch.setattr(vid_mod, "extract_subtitles", lambda url, languages=None, proxy=None: [])
    with pytest.raises(RuntimeError, match="youtube_bot_check"):
        pipe_mod.ingest_link("https://www.youtube.com/watch?v=bad1", dry_run=True)


def test_new_channel_and_video_fallbacks(monkeypatch):
    from knowledge_collector import video as vid_mod
    from knowledge_collector.channels import reddit as reddit_mod
    from knowledge_collector.channels import zhihu as zhihu_mod

    # 1. Zhihu JSON API (zhuanlan & question)
    zh = zhihu_mod.ZhihuAdapter()
    monkeypatch.setattr(
        zhihu_mod,
        "http_get",
        lambda url, **kw: (
            200,
            url,
            json.dumps({
                "title": "Zhuanlan API Article",
                "author": {"name": "专栏作者"},
                "created": 1700000000,
                "content": '<p>内容正文 <a href="https://example.org/ref">Ref</a></p>',
            }),
        )
        if "zhuanlan.zhihu.com/api/articles/680528557" in url
        else (
            200,
            url,
            json.dumps({
                "data": [
                    {
                        "question": {"title": "如何评价新方案？", "detail": ""},
                        "author": {"name": "回答者甲"},
                        "voteup_count": 42,
                        "created_time": 1700000100,
                        "content": "<p>回答正文内容</p>",
                    }
                ]
            }),
        ),
    )
    zh_art = zh.fetch("https://zhuanlan.zhihu.com/p/680528557")
    assert zh_art.extraction_quality == "high"
    assert zh_art.metadata["via"] == "zhihu-zhuanlan-api"
    assert zh_art.metadata["outbound_links"][0]["url"] == "https://example.org/ref"

    zh_q = zh.fetch("https://www.zhihu.com/question/2118691188056384048")
    assert zh_q.extraction_quality == "high"
    assert zh_q.title == "如何评价新方案？"
    assert zh_q.metadata["via"] == "zhihu-question-api"

    # 2. Reddit Arctic Shift fallback (post & subreddit) + proxy="" override
    monkeypatch.delenv("ANYSEARCH_API_KEY", raising=False)
    rd = reddit_mod.RedditAdapter()
    arctic_proxies = []

    def fake_arctic_get(url, **kw):
        if "arctic-shift.photon-reddit.com/api/posts/ids" in url:
            arctic_proxies.append(kw.get("proxy"))
            return (
                200,
                url,
                json.dumps({
                    "data": [{
                        "title": "LocalLLM Quantization Notes",
                        "author": "researcher1",
                        "subreddit": "LocalLLaMA",
                        "selftext": "Benchmark notes with [repo](https://github.com/example/bench).",
                        "url": "https://www.reddit.com/r/LocalLLaMA/comments/1yn9an0/",
                        "score": 88,
                        "num_comments": 5,
                        "created_utc": 1700000000,
                    }]
                }),
            )
        if "arctic-shift.photon-reddit.com/api/comments/search" in url:
            arctic_proxies.append(kw.get("proxy"))
            return (
                200,
                url,
                json.dumps({
                    "data": [
                        {"author": "commenter1", "body": "Confirmed Q4_K_M works well.", "score": 12, "stickied": False},
                    ]
                }),
            )
        if "arctic-shift.photon-reddit.com/api/posts/search" in url:
            arctic_proxies.append(kw.get("proxy"))
            return (
                200,
                url,
                json.dumps({
                    "data": [
                        {"title": "Python 3.14 JIT Notes", "author": "pydev", "score": 50, "permalink": "/r/Python/comments/abc/test/", "url": "https://docs.python.org/"},
                    ]
                }),
            )
        raise RuntimeError("403 Blocked")

    monkeypatch.setattr(reddit_mod, "http_get", fake_arctic_get)
    rd_thread = rd.fetch("https://www.reddit.com/r/LocalLLaMA/comments/1yn9an0/test/")
    assert rd_thread.extraction_quality == "high"
    assert rd_thread.metadata["via"] == "arctic-shift"
    assert rd_thread.metadata["comment_count"] == 1
    assert rd_thread.metadata["outbound_links"][0]["url"] == "https://github.com/example/bench"
    assert arctic_proxies == ["", ""]

    rd_sub = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert rd_sub.extraction_quality == "medium"
    assert rd_sub.metadata["via"] == "arctic-shift-subreddit"
    assert "Python 3.14 JIT Notes" in rd_sub.content_blocks[0]["text"]

    # Subprocess proxy env must overwrite ALL_PROXY/all_proxy alongside HTTP/HTTPS
    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:2080")
    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:2080")
    yt_env = vid_mod._subprocess_env_for_platform("youtube", "socks5h://127.0.0.1:21080")
    assert yt_env["ALL_PROXY"] == "socks5h://127.0.0.1:21080"
    assert yt_env["all_proxy"] == "socks5h://127.0.0.1:21080"
    assert yt_env["HTTPS_PROXY"] == "socks5h://127.0.0.1:21080"

    # 3. Douyin Mobile Share (iesdouyin.com _ROUTER_DATA)
    router_data = json.dumps({
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [{
                        "desc": "抖音知识科普测试视频",
                        "author": {"nickname": "科普作者"},
                        "video": {
                            "duration": 42500,
                            "play_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=abc"]},
                        },
                    }]
                }
            }
        }
    })
    monkeypatch.setattr(
        vid_mod,
        "http_get",
        lambda url, **kw: (200, url, f"<html><script>window._ROUTER_DATA = {router_data}</script></html>"),
    )
    dy_meta = vid_mod._extract_douyin_mobile_share("https://www.douyin.com/video/7446316954668813583", resolved_proxy="")
    assert dy_meta is not None
    assert dy_meta["_metadata_ok"] is True
    assert dy_meta["title"] == "抖音知识科普测试视频"
    assert dy_meta["uploader"] == "科普作者"
    assert dy_meta["duration"] == 42.5
    assert "playwm" not in dy_meta["_direct_media_url"]

    # 4. Kuaishou GraphQL fallback when Apollo SSR lacks video data
    ck_file = "/tmp/kmm-test-ks-cookie.json"
    monkeypatch.setattr(vid_mod, "_resolve_cookies_file", lambda platform, explicit=None: ck_file if platform == "kuaishou" else "")
    monkeypatch.setattr(vid_mod, "http_get", lambda *a, **kw: (200, a[0], "<html><body>Verification shell</body></html>"))
    monkeypatch.setattr(
        vid_mod,
        "http_post_json",
        lambda url, **kw: {
            "data": {
                "visionVideoDetail": {
                    "status": 1,
                    "author": {"id": "u1", "name": "快手讲堂"},
                    "photo": {
                        "id": "3x9n9td8cgjbr2e",
                        "duration": 120000,
                        "caption": "快手 GraphQL 视频提取实测",
                        "photoUrl": "https://cdn.example.com/ks_gql.mp4",
                    },
                }
            }
        },
    )
    ks_gql = vid_mod._extract_cn_short_video_ssr("https://www.kuaishou.com/short-video/3x9n9td8cgjbr2e", platform="kuaishou")
    assert ks_gql is not None
    assert ks_gql["_metadata_ok"] is True
    assert ks_gql["uploader"] == "快手讲堂"
    assert ks_gql["_direct_media_url"] == "https://cdn.example.com/ks_gql.mp4"
    assert ks_gql["duration"] == 120.0


def test_reddit_plan_a_extensions(monkeypatch, tmp_path):
    from knowledge_collector.channels import reddit as reddit_mod

    rd = reddit_mod.RedditAdapter()

    # 1. Subreddit JSON Listing parsing
    listing_payload = {
        "kind": "Listing",
        "data": {
            "children": [
                {
                    "kind": "t3",
                    "data": {
                        "title": "PEP 750 Template Strings",
                        "author": "pycore",
                        "subreddit": "Python",
                        "score": 412,
                        "permalink": "/r/Python/comments/pep750/pep_750/",
                        "url": "https://peps.python.org/pep-0750/",
                        "selftext": "Discussion summary",
                        "created_utc": 1700000200,
                    },
                }
            ]
        },
    }
    monkeypatch.setattr(reddit_mod, "http_get", lambda url, **kw: (200, url, json.dumps(listing_payload)))
    res_listing = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert res_listing.extraction_quality == "medium"
    assert res_listing.metadata["via"] == "reddit-json-listing"
    assert "PEP 750 Template Strings" in res_listing.content_blocks[0]["text"]
    assert res_listing.metadata["outbound_links"][0]["url"] == "https://peps.python.org/pep-0750/"

    # 2. Cookie + old.reddit.com HTML fallback (subreddit + thread + block-shell rejection)
    ck_file = tmp_path / "reddit_cookies.json"
    ck_file.write_text('[{"name": "reddit_session", "value": "dummy"}]', encoding="utf-8")
    monkeypatch.setenv("KMM_REDDIT_COOKIE_FILE", str(ck_file))
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)

    old_sub_html = """<html><head><title>top scoring links : Python</title></head><body>
    <div id="siteTable">
      <div class="thing id-t3_abc link" data-score="320" data-author="alice" data-subreddit="Python" data-permalink="/r/Python/comments/abc/clean/" data-url="https://docs.python.org/3.14/" data-timestamp="1700000000000">
        <a class="title may-blank" href="/r/Python/comments/abc/clean/">Python 3.14 Free-Threading Notes</a>
      </div>
    </div></body></html>"""
    old_thread_html = """<html><head><title>Thread : LocalLLaMA</title></head><body>
    <div id="siteTable">
      <div class="thing id-t3_xyz link" data-score="99" data-author="bob" data-subreddit="LocalLLaMA" data-comments-count="2" data-url="https://www.reddit.com/r/LocalLLaMA/comments/xyz/t/">
        <a class="title may-blank">Quantization Findings</a>
        <div class="expando"><div class="md"><p>See <a href="https://github.com/org/q">repo</a>.</p></div></div>
      </div>
    </div>
    <div class="commentarea">
      <div class="thing comment" data-author="carol">
        <p class="tagline"><a class="author">carol</a> <span class="score unvoted">15 points</span></p>
        <div class="usertext-body"><div class="md"><p>Great benchmark!</p></div></div>
      </div>
    </div></body></html>"""

    def fake_old_html_get(url, **kw):
        if url.endswith(".json") or url.endswith(".rss"):
            raise RuntimeError("403 Forbidden")
        if "/comments/" in url:
            return 200, url, old_thread_html
        return 200, url, old_sub_html

    monkeypatch.setattr(reddit_mod, "http_get", fake_old_html_get)
    res_old_sub = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert res_old_sub.extraction_quality == "medium"
    assert res_old_sub.metadata["via"] == "old-reddit-html"
    assert "Python 3.14 Free-Threading Notes" in res_old_sub.content_blocks[0]["text"]

    res_old_thread = rd.fetch("https://www.reddit.com/r/LocalLLaMA/comments/xyz/t/")
    assert res_old_thread.extraction_quality == "high"
    assert res_old_thread.metadata["via"] == "old-reddit-html"
    assert res_old_thread.metadata["comment_count"] == 1
    assert "Great benchmark!" in res_old_thread.content_blocks[1]["text"]

    assert rd._parse_old_reddit_html("<html><title>Blocked</title><body></body></html>", "https://www.reddit.com/r/Python/top/", 10) is None
    assert rd._parse_old_reddit_html("<html><title>Welcome to Reddit</title><body></body></html>", "https://www.reddit.com/r/Python/top/", 10) is None

    # 3. Arctic Shift /api/comments/tree + PullPush secondary fallback
    monkeypatch.delenv("KMM_REDDIT_COOKIE_FILE", raising=False)
    monkeypatch.delenv("ANYSEARCH_API_KEY", raising=False)

    def fake_tree_and_pullpush(url, **kw):
        if "arctic-shift.photon-reddit.com/api/posts/ids" in url:
            return 200, url, json.dumps({"data": [{"title": "Tree Post", "author": "op1", "subreddit": "LocalLLaMA", "selftext": "Body", "score": 10, "num_comments": 2}]})
        if "arctic-shift.photon-reddit.com/api/comments/tree" in url:
            return 200, url, json.dumps({
                "data": [{
                    "author": "c1",
                    "body": "Top reply",
                    "score": 9,
                    "replies": [{"author": "c2", "body": "Nested reply", "score": 4, "replies": []}],
                }]
            })
        if "arctic-shift.photon-reddit.com/api/posts/search" in url:
            raise RuntimeError("500 Technical difficulties")
        if "api.pullpush.io/reddit/search/submission" in url:
            return 200, url, json.dumps({
                "data": [{"title": "PullPush Recovered Post", "author": "pp1", "score": 77, "permalink": "/r/Python/comments/pp1/x/", "url": "https://www.python.org/"}]
            })
        raise RuntimeError("403 Blocked")

    monkeypatch.setattr(reddit_mod, "http_get", fake_tree_and_pullpush)
    res_tree = rd.fetch("https://www.reddit.com/r/LocalLLaMA/comments/tree1/t/")
    assert res_tree.extraction_quality == "high"
    assert res_tree.metadata["comment_count"] == 2
    assert "Nested reply" in res_tree.content_blocks[2]["text"]

    res_pp = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert res_pp.extraction_quality == "medium"
    assert res_pp.metadata["via"] == "pullpush-subreddit"
    assert "PullPush Recovered Post" in res_pp.content_blocks[0]["text"]

    # 4. OAuth2 client_credentials path
    reddit_mod._OAUTH_CACHE.clear()
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid123")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csec123")
    monkeypatch.setattr(reddit_mod, "_post_reddit_oauth_token", lambda cid, csec, ua, px: ("tok_abc", time.time() + 3600))
    seen_oauth = []

    def fake_oauth_get(url, **kw):
        seen_oauth.append((url, kw.get("headers", {}).get("Authorization")))
        return 200, url, json.dumps(listing_payload)

    monkeypatch.setattr(reddit_mod, "http_get", fake_oauth_get)
    res_oauth = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert res_oauth.extraction_quality == "medium"
    assert res_oauth.metadata["via"] == "oauth-subreddit"
    assert seen_oauth == [("https://oauth.reddit.com/r/Python/top.json?limit=30", "Bearer tok_abc")]
    reddit_mod._OAUTH_CACHE.clear()


def test_reddit_anysearch_cookieless_and_removed_fallthrough(monkeypatch):
    from knowledge_augmentation.anysearch_client import AnySearchClient
    from knowledge_collector.channels import reddit as reddit_mod

    # 1. Verify AnySearchClient.extract_detail & extract normalize dict responses cleanly
    client = AnySearchClient(api_key="test-cred")
    monkeypatch.setattr(
        client,
        "_call_tool",
        lambda tool, args: {"url": args["url"], "title": "Python", "content": "Real subreddit body content"},
    )
    assert client.extract("https://www.reddit.com/r/Python/top/") == "Real subreddit body content"
    assert client.extract_detail("https://www.reddit.com/r/Python/top/")["title"] == "Python"

    # 2. Verify RedditAdapter uses AnySearch extract cleanly (strips chrome/ads, filters media links)
    rd = reddit_mod.RedditAdapter()
    monkeypatch.delenv("KMM_REDDIT_COOKIE_FILE", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("ANYSEARCH_API_KEY", "test-cred")

    sub_extract_md = (
        "[Skip to main content](https://www.reddit.com/r/Python/top/#main-content) Python\n"
        "![](https://styles.redditmedia.com/t5_2qh0y/icon.png)\n"
        "# r/Python News\n\n"
        "Top\n\nOpen sort options\n\nThis Week\n\n"
        "[**PEP 750 Release Discussion**](https://www.reddit.com/r/Python/comments/pep750/pep/)\n"
        "Check full spec at [Python PEPs](https://peps.python.org/pep-0750/) for details on template strings.\n"
    )
    thread_extract_md = (
        "[Skip to main content](https://www.reddit.com/r/Python/comments/1yctf4f/#main-content) Showcase Thread : r/Python\n"
        "# Showcase Thread\n\n"
        "Built an open-source tool: [MyTool](https://github.com/example/mytool).\n\n"
        "u/adbrand • [Ad](https://www.reddit.com/user/adbrand/)\n\nPromoted ad body copy\n\nLearn More\n\n"
        "# Comments Section\n\n"
        "**Total-Reasonable**: Four production tools I built in Python this month using async pipelines.\n"
    )

    monkeypatch.setattr(reddit_mod, "http_get", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("403 Blocked")))
    monkeypatch.setattr(
        AnySearchClient,
        "extract_detail",
        lambda self, u: (
            {"url": u, "title": "Python", "content": sub_extract_md}
            if "/r/Python/top" in u
            else (
                {"url": u, "title": "[ Removed by moderator ] : r/LocalLLaMA", "content": "[ Removed by moderator ] Go to LocalLLaMA"}
                if "1yn9an0" in u
                else {"url": u, "title": "Showcase Thread : r/Python", "content": thread_extract_md}
            )
        ),
    )

    res_sub = rd.fetch("https://www.reddit.com/r/Python/top/")
    assert res_sub.extraction_quality == "medium"
    assert res_sub.metadata["via"] == "anysearch-extract"
    assert "PEP 750 Release Discussion" in res_sub.content_blocks[0]["text"]
    assert "Open sort options" not in res_sub.content_blocks[0]["text"]
    assert [l["url"] for l in res_sub.metadata["outbound_links"]] == ["https://peps.python.org/pep-0750/"]

    res_thread = rd.fetch("https://www.reddit.com/r/Python/comments/1yctf4f/showcase_thread/")
    assert res_thread.extraction_quality == "high"
    assert res_thread.metadata["via"] == "anysearch-extract"
    assert "Comments Section" in res_thread.content_blocks[0]["text"]
    assert "Promoted ad body copy" not in res_thread.content_blocks[0]["text"]
    assert res_thread.metadata["outbound_links"][0]["url"] == "https://github.com/example/mytool"

    # 3. Removed live page must fall through AnySearch to Arctic Shift recovery
    def fake_arctic_recovery(url, **kw):
        if "arctic-shift.photon-reddit.com/api/posts/ids" in url:
            return 200, url, json.dumps({"data": [{"title": "Recovered Archived Post", "author": "op", "subreddit": "LocalLLaMA", "selftext": "Archived details", "score": 10, "num_comments": 1}]})
        raise RuntimeError("403 Blocked")

    monkeypatch.setattr(reddit_mod, "http_get", fake_arctic_recovery)
    res_removed = rd.fetch("https://www.reddit.com/r/LocalLLaMA/comments/1yn9an0/")
    assert res_removed.extraction_quality == "high"
    assert res_removed.metadata["via"] == "arctic-shift"
    assert res_removed.title == "Recovered Archived Post"
