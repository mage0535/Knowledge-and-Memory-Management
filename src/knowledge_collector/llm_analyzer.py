"""Optional LLM-powered knowledge analyzer with pooled HTTP, Map-Reduce, and logged fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from .analysis import KnowledgeAnalyzer, KnowledgeObject

logger = logging.getLogger("kmm.llm_analyzer")
DEFAULT_MODELS = {"openai": "gpt-4.1-mini", "deepseek": "deepseek-chat", "anthropic": "claude-sonnet-4-20250514", "openai-compatible": "gpt-4.1-mini"}
_LLM_SESSION_LOCK, _LLM_BREAKER_LOCK = threading.Lock(), threading.Lock()
_LLM_SESSION: requests.Session | None = None
_LLM_DOWN_UNTIL: dict[str, float] = {}


def clear_llm_circuit_breakers() -> None:
    with _LLM_BREAKER_LOCK:
        _LLM_DOWN_UNTIL.clear()


def _truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _output_language_instruction() -> str:
    lang = os.environ.get("KMM_OUTPUT_LANGUAGE", "zh-CN").strip()
    low = lang.lower()
    if not lang or low == "auto":
        return ""
    if low.startswith("zh"):
        return (
            "Write all natural-language values (summary, claims, concepts, action_items, open_questions, risks) "
            "in concise Simplified Chinese (keep proper nouns, product/model IDs, code, and URLs verbatim)."
        )
    return f"Write all natural-language values in {lang}."


@dataclass(frozen=True)
class LlmTarget:
    provider: str
    base_url: str
    model: str
    api_key: str
    disable_thinking: bool = False
    json_mode: bool = False
    timeout: float | None = None
    tier: str = "balanced"

    @property
    def is_responses_api(self) -> bool:
        return self.provider in {"openai-responses", "codex-responses"} or self.base_url.rstrip("/").endswith("/responses")

    def endpoint(self) -> str:
        if self.base_url:
            if self.base_url.endswith(("/chat/completions", "/messages", "/responses")):
                return self.base_url
            suffix = "/responses" if self.is_responses_api else "/chat/completions"
            return f"{self.base_url}{suffix}" if self.base_url.endswith("/v1") else f"{self.base_url}/v1{suffix}"
        return {
            "openai": "https://api.openai.com/v1/chat/completions",
            "openai-responses": "https://api.openai.com/v1/responses",
            "codex-responses": "https://api.openai.com/v1/responses",
            "deepseek": f"{os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/')}/v1/chat/completions",
            "anthropic": "https://api.anthropic.com/v1/messages",
        }.get(self.provider, "")

    def circuit_key(self) -> str:
        return f"{self.endpoint() or self.provider}|{self.model}"


_DEEP_MODEL_HINTS = ("gpt-6", "gpt-5", "astra", "terra", "sol", "v4-pro", "r1", "kimi-k3", "claude", "opus", "sonnet", "o3", "o4")
_FAST_MODEL_HINTS = ("flash", "lite", "mini", "haiku", "mistral-small")
_SELECTION_CACHE_LOCK = threading.Lock()
_SELECTION_CACHE: dict[str, tuple[int, int, tuple[str, str] | None]] = {}


def _infer_model_tier(model: str) -> str:
    low = (model or "").strip().lower()
    if any(h in low for h in _FAST_MODEL_HINTS):
        return "fast"
    if any(h in low for h in _DEEP_MODEL_HINTS):
        return "deep"
    return "balanced"


def _broker_credentials() -> tuple[str, str]:
    broker = os.environ.get("KMM_BROKER_URL", "").strip().rstrip("/")
    key_env = os.environ.get("KMM_BROKER_API_KEY_ENV", "KMM_GPT_API_KEY").strip()
    key = os.environ.get("KMM_BROKER_API_KEY", "").strip() or (os.environ.get(key_env, "").strip() if key_env else "")
    return broker, key


def _read_active_model_selection() -> tuple[str, str] | None:
    raw_path = os.environ.get("KMM_MODEL_SELECTION_FILE", "").strip()
    if not raw_path:
        return None
    p = Path(raw_path).expanduser()
    try:
        st = p.stat()
    except OSError:
        return None
    key = str(p)
    role = os.environ.get("KMM_MODEL_SELECTION_ROLE", "").strip()
    with _SELECTION_CACHE_LOCK:
        if (cached := _SELECTION_CACHE.get(key)) is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and not role:
            return cached[2]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pair = (data.get("roles") or {}).get(role) if role else None
    if not (isinstance(pair, list) and len(pair) == 2):
        pair = data.get("global")
    resolved = (str(pair[0]).strip(), str(pair[1]).strip()) if (isinstance(pair, list) and len(pair) == 2 and all(str(x).strip() for x in pair)) else None
    if not role:
        with _SELECTION_CACHE_LOCK:
            if len(_SELECTION_CACHE) > 16:
                _SELECTION_CACHE.clear()
            _SELECTION_CACHE[key] = (int(st.st_mtime_ns), int(st.st_size), resolved)
    return resolved


def _decode_response_text(resp: Any) -> str:
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)) and raw:
        return bytes(raw).decode("utf-8", errors="replace")
    return str(getattr(resp, "text", "") or "")


def _extract_sse_text(raw_text: str) -> str:
    deltas, final_texts, completed_texts, chat_deltas = [], [], [], []
    for line in (raw_text or "").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            evt = json.loads(payload)
        except ValueError:
            continue
        etype = evt.get("type", "")
        if etype == "response.output_text.delta" and evt.get("delta"):
            deltas.append(str(evt["delta"]))
        elif etype == "response.output_text.done" and evt.get("text"):
            final_texts.append(str(evt["text"]))
        elif etype == "response.completed":
            for item in (evt.get("response") or {}).get("output") or []:
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("text"):
                        completed_texts.append(str(part["text"]))
        elif isinstance(choices := evt.get("choices"), list):
            for ch in choices:
                if isinstance(ch, dict):
                    content = ((ch.get("delta") or {}).get("content")) or ((ch.get("message") or {}).get("content"))
                    if content:
                        chat_deltas.append(str(content))
    return "".join(completed_texts) or "".join(final_texts) or "".join(deltas) or "".join(chat_deltas)


_extract_sse_responses_text = _extract_sse_text


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.replace("```json", "").replace("```", "").strip()
    try:
        return json.loads(text)
    except ValueError:
        s, e = text.find("{"), text.rfind("}")
        if s >= 0 and e > s:
            return json.loads(text[s : e + 1])
        raise


def _get_llm_session() -> requests.Session:
    global _LLM_SESSION
    with _LLM_SESSION_LOCK:
        if _LLM_SESSION is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            _LLM_SESSION = sess
        return _LLM_SESSION


class LlmKnowledgeAnalyzer:
    def __init__(self):
        self.max_tokens = int(os.environ.get("KMM_LLM_MAX_TOKENS", "4096"))
        self.chunk_chars = int(os.environ.get("KMM_LLM_CHUNK_CHARS", "12000"))
        self.request_timeout = float(os.environ.get("KMM_LLM_REQUEST_TIMEOUT", "25"))
        self.budget_seconds = float(os.environ.get("KMM_LLM_BUDGET_SECONDS", "55"))
        self.circuit_seconds = float(os.environ.get("KMM_LLM_CIRCUIT_SECONDS", "60"))
        self._deterministic = KnowledgeAnalyzer()
        self.targets = self._load_targets()
        self._active_target: LlmTarget | None = self.targets[0] if self.targets else None
        self.last_compile_fallback_from: str = ""
        self.provider = self._active_target.provider if self._active_target else os.environ.get("KMM_LLM_PROVIDER", "").strip()
        self.api_key = self._active_target.api_key if self._active_target else os.environ.get("KMM_LLM_API_KEY", "").strip()
        self.base_url = self._active_target.base_url if self._active_target else os.environ.get("KMM_LLM_BASE_URL", "").strip().rstrip("/")
        self.model = self._active_target.model if self._active_target else os.environ.get("KMM_LLM_MODEL", DEFAULT_MODELS.get(self.provider, "gpt-4.1-mini"))

    def _make_target(self, provider: str, base_url: str, model: str, api_key: str, *, disable_thinking: str = "", json_mode: str = "", timeout: Any = None, tier: str = "") -> LlmTarget | None:
        p, bu, ak = provider.strip(), base_url.strip().rstrip("/"), api_key.strip()
        if not ((p or bu) and ak):
            return None
        m = model.strip() or DEFAULT_MODELS.get(p, "gpt-4.1-mini")
        dt = _truthy(disable_thinking) if disable_thinking != "" else ("sensenova" in bu.lower() or "sensenova" in m.lower())
        jm = _truthy(json_mode) if json_mode != "" else (p == "deepseek" or "deepseek.com" in bu.lower())
        t_val = float(timeout) if timeout not in (None, "") else None
        resolved_tier = tier.strip().lower() if tier.strip().lower() in {"fast", "balanced", "deep"} else _infer_model_tier(m)
        return LlmTarget(provider=p, base_url=bu, model=m, api_key=ak, disable_thinking=dt, json_mode=jm, timeout=t_val, tier=resolved_tier)

    def _broker_target_for_pair(self, provider_alias: str, model_id: str) -> LlmTarget | None:
        broker, key = _broker_credentials()
        if not (broker and key and provider_alias and model_id):
            return None
        prov = provider_alias.strip().lower()
        tier = _infer_model_tier(model_id)
        if prov in {"openai-codex", "openai-responses", "codex-responses", "codex", "openai"}:
            return LlmTarget(provider="openai-responses", base_url=f"{broker}/v1/responses", model=model_id.strip(), api_key=key, timeout=140.0 if tier == "deep" else 60.0, tier=tier)
        if prov in {"deepseek", "sensenova", "media-vision-fallback"}:
            dt = "sensenova" in prov or "sensenova" in model_id.lower()
            return LlmTarget(provider="openai-compatible", base_url=f"{broker}/{prov}/v1/chat/completions", model=model_id.strip(), api_key=key, disable_thinking=dt, timeout=140.0 if tier == "deep" else 60.0, tier=tier)
        return None

    def _load_targets(self) -> list[LlmTarget]:
        raw_list: list[LlmTarget] = []
        if primary := self._make_target(
            os.environ.get("KMM_LLM_PROVIDER", ""), os.environ.get("KMM_LLM_BASE_URL", ""),
            os.environ.get("KMM_LLM_MODEL", ""), os.environ.get("KMM_LLM_API_KEY", ""),
            disable_thinking=os.environ.get("KMM_LLM_DISABLE_THINKING", ""), json_mode=os.environ.get("KMM_LLM_JSON_MODE", ""),
            tier=os.environ.get("KMM_LLM_TIER", ""),
        ):
            raw_list.append(primary)
        if secondary := self._make_target(
            os.environ.get("KMM_LLM_FALLBACK_PROVIDER", "openai-compatible"), os.environ.get("KMM_LLM_FALLBACK_BASE_URL", ""),
            os.environ.get("KMM_LLM_FALLBACK_MODEL", ""), os.environ.get("KMM_LLM_FALLBACK_API_KEY", ""),
            disable_thinking=os.environ.get("KMM_LLM_FALLBACK_DISABLE_THINKING", ""), json_mode=os.environ.get("KMM_LLM_FALLBACK_JSON_MODE", ""),
            tier=os.environ.get("KMM_LLM_FALLBACK_TIER", ""),
        ):
            raw_list.append(secondary)
        if (extra := os.environ.get("KMM_LLM_FALLBACKS", "").strip()):
            try:
                for item in json.loads(extra):
                    if not isinstance(item, dict):
                        continue
                    key_val = str(item.get("api_key") or os.environ.get(str(item.get("api_key_env") or ""), "") or "")
                    if cand := self._make_target(
                        str(item.get("provider", "openai-compatible")), str(item.get("base_url", "")),
                        str(item.get("model", "")), key_val,
                        disable_thinking=str(item.get("disable_thinking", "")), json_mode=str(item.get("json_mode", "")),
                        timeout=item.get("timeout"), tier=str(item.get("tier", "")),
                    ):
                        raw_list.append(cand)
            except ValueError:
                pass
        if (sel := _read_active_model_selection()) is not None:
            if bt := self._broker_target_for_pair(sel[0], sel[1]):
                raw_list.append(bt)
        dedup, seen = [], set()
        for t in raw_list:
            if (k := t.circuit_key()) not in seen:
                seen.add(k)
                dedup.append(t)
        return dedup

    @property
    def available(self) -> bool:
        return bool(self.targets)

    def _is_circuit_open(self, target: LlmTarget) -> bool:
        with _LLM_BREAKER_LOCK:
            return time.monotonic() < _LLM_DOWN_UNTIL.get(target.circuit_key(), 0.0)

    def _trip_circuit(self, target: LlmTarget) -> None:
        if self.circuit_seconds > 0:
            with _LLM_BREAKER_LOCK:
                _LLM_DOWN_UNTIL[target.circuit_key()] = time.monotonic() + self.circuit_seconds

    def _ordered_targets(self) -> list[LlmTarget]:
        ready = [t for t in self.targets if not self._is_circuit_open(t)]
        if ready:
            return ready
        with _LLM_BREAKER_LOCK:
            earliest = min(self.targets, key=lambda t: _LLM_DOWN_UNTIL.get(t.circuit_key(), 0.0))
        return [earliest]

    def select_targets(self, *, task_kind: str = "analyze", model_profile: str = "auto", model_override: str | None = None) -> list[LlmTarget]:
        """Select healthy LLM targets adaptively by task complexity, Hermes/OpenMausBot selection, or explicit override."""
        pool = list(self.targets)
        if (ov := (model_override or "").strip()):
            prov_hint, sep, mod_hint = ov.partition("/") if "/" in ov else ("", "", ov)
            matched = [t for t in pool if t.model == mod_hint or t.model == ov or f"{t.provider}/{t.model}" == ov]
            if not matched and sep:
                if synth := self._broker_target_for_pair(prov_hint, mod_hint):
                    matched = [synth]
            elif not matched:
                for p in ("openai-codex", "deepseek", "sensenova"):
                    if p in ov.lower() and (synth := self._broker_target_for_pair(p, mod_hint)):
                        matched = [synth]
                        break
            if matched:
                rest = [t for t in pool if t not in matched]
                pool = matched + [t for t in rest if not self._is_circuit_open(t)] + [t for t in rest if self._is_circuit_open(t)]
                return pool

        ready = [t for t in pool if not self._is_circuit_open(t)]
        tripped = sorted([t for t in pool if t not in ready], key=lambda t: _LLM_DOWN_UNTIL.get(t.circuit_key(), 0.0))
        prof = (model_profile or "auto").strip().lower()
        effective = "deep" if (prof == "deep" or (prof == "auto" and task_kind == "deep_note")) else ("fast" if prof == "fast" else "configured")
        if effective == "configured":
            return ready or tripped[:1]

        tier_rank = {"deep": 0, "balanced": 1, "fast": 2} if effective == "deep" else {"fast": 0, "balanced": 1, "deep": 2}
        sel = _read_active_model_selection()
        if sel and effective == "deep" and not any(t.model == sel[1] for t in ready):
            if dyn := self._broker_target_for_pair(sel[0], sel[1]):
                if not any(t.circuit_key() == dyn.circuit_key() for t in pool):
                    ready.append(dyn)

        def _sort_key(idx_t: tuple[int, LlmTarget]) -> tuple[int, int, int]:
            idx, t = idx_t
            is_sel = 0 if (sel and effective == "deep" and t.model == sel[1]) else 1
            return (is_sel, tier_rank.get(t.tier, 1), idx)

        ordered_ready = [t for _, t in sorted(enumerate(ready), key=_sort_key)]
        return ordered_ready + tripped[:1] if ordered_ready else tripped[:1]

    def analyze(
        self,
        material: dict[str, Any] | str | None,
        source_type: str = "article",
        *,
        allowed_categories: tuple[str, ...] | None = None,
        fast_mode: bool = False,
    ) -> KnowledgeObject:
        if not self.available:
            return self._deterministic_with_metadata(material, source_type, extractor="deterministic")
        errors: list[str] = []
        ordered = self.select_targets(task_kind="analyze", model_profile="fast") if fast_mode else self._ordered_targets()
        primary_target = ordered[0]
        for idx, target in enumerate(ordered):
            self._active_target = target
            try:
                obj = self._llm_analyze(material, source_type, allowed_categories=allowed_categories, fast_mode=fast_mode)
                if obj and (obj.get("claims") or obj.get("summary")):
                    ko = self._deterministic.analyze(material, source_type)
                    for k in ("claims", "concepts", "action_items", "risks", "open_questions", "summary"):
                        if obj.get(k):
                            setattr(ko, k, obj[k])
                    if obj.get("category"):
                        ko.metadata["suggested_category"] = obj["category"]
                    if obj.get("category_confidence") is not None:
                        ko.metadata["suggested_category_confidence"] = obj["category_confidence"]
                    ko.quality["llm_score"] = obj.get("quality_score", 0.85)
                    ko.metadata["extractor"] = f"llm/{target.provider or 'custom'}:{target.model}"
                    if errors:
                        ko.metadata["llm_fallback_from"] = errors[-1]
                    elif target != primary_target:
                        ko.metadata["llm_fallback_from"] = f"{primary_target.model}: circuit open"
                    return ko
                errors.append(f"{target.model}: empty LLM response")
                self._trip_circuit(target)
            except Exception as exc:
                msg = (str(exc)[:180] or type(exc).__name__)
                errors.append(f"{target.model}: {msg}")
                self._trip_circuit(target)
                logger.warning("LLM target failed (%s/%s): %s", target.provider or "custom", target.model, msg)
        return self._deterministic_with_metadata(material, source_type, extractor=f"llm/{self.provider or 'custom'}-fallback", fallback_reason=" | ".join(errors))

    def _deterministic_with_metadata(self, material: dict[str, Any] | str | None, source_type: str, extractor: str, fallback_reason: str = "") -> KnowledgeObject:
        ko = self._deterministic.analyze(material, source_type)
        ko.metadata["extractor"] = extractor
        if fallback_reason:
            ko.metadata["llm_fallback_reason"] = fallback_reason
        return ko

    def _split_chunks(self, text: str) -> list[str]:
        cleaned = text.strip()
        return [cleaned] if len(cleaned) <= self.chunk_chars else [cleaned[i : i + self.chunk_chars] for i in range(0, len(cleaned), self.chunk_chars)][:8]

    def _current_target(self) -> LlmTarget:
        return self._active_target or LlmTarget(self.provider, self.base_url, self.model, self.api_key)

    def _post_and_read_text(self, prompt: str, *, json_output: bool = True, system: str = "", max_tokens: int | None = None, timeout: float | None = None, stream: bool = False) -> str | None:
        t = self._current_target()
        if not (endpoint := t.endpoint()):
            return None
        host = (urlparse(endpoint).hostname or "").lower()
        eff_timeout = max(1.0, float(timeout or t.timeout or self.request_timeout))
        kw: dict[str, Any] = {"proxies": {"http": None, "https": None}} if host in {"127.0.0.1", "localhost", "::1"} else {}
        body = self._build_request(prompt, json_output=json_output, system=system, max_tokens=max_tokens, stream=stream)
        resp = _get_llm_session().post(endpoint, json=body, headers=self._headers(), timeout=eff_timeout, **kw)
        resp.raise_for_status()
        ctype = (getattr(resp, "headers", None) or {}).get("Content-Type", "").lower()
        body_text = _decode_response_text(resp)
        if "text/event-stream" in ctype or body_text.lstrip().startswith(("event:", "data:")):
            return _extract_sse_text(body_text)
        return self._extract_content(resp.json())

    def _call_llm_json(self, prompt: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        raw = self._post_and_read_text(prompt, json_output=True, timeout=timeout)
        return _extract_json_object(raw) if raw is not None else None

    def _call_llm_text(self, prompt: str, *, system: str = "", max_tokens: int | None = None, timeout: float | None = None, stream: bool = True) -> str:
        return (self._post_and_read_text(prompt, json_output=False, system=system, max_tokens=max_tokens, timeout=timeout, stream=stream) or "").strip()

    def compile_study_note(
        self,
        *,
        title: str,
        content: str,
        source_type: str = "article",
        source_ref: str = "",
        author: str = "",
        published_at: str = "",
        category: str = "",
        knowledge: dict[str, Any] | None = None,
        references: list[dict[str, Any]] | None = None,
        enrichment: dict[str, Any] | None = None,
        figures: list[dict[str, Any]] | None = None,
        model_profile: str = "auto",
        model_override: str | None = None,
    ) -> tuple[str, str]:
        """Compile a rich illustrated Simplified Chinese Obsidian study note with explicit source vs. expansion."""
        if not self.available and not model_override:
            return "", ""
        targets = self.select_targets(task_kind="deep_note", model_profile=model_profile, model_override=model_override)
        if not targets:
            return "", ""

        raw_body = (content or "").strip()
        if len(raw_body) <= 16500:
            source_slice = raw_body
        else:
            claims_hint = "\n".join(f"- {c.get('text', '')}" for c in ((knowledge or {}).get("claims") or [])[:12])
            source_slice = f"{raw_body[:10500]}\n\n[... 中间部分关键论点摘要 ...]\n{claims_hint}\n\n[... 后半部分原文 ...]\n{raw_body[-5000:]}"

        fig_lines = []
        for f in (figures or ())[:15]:
            cap = f.get("vlm_caption") or f.get("caption") or f"图{f['index']}"
            line = f"- ![{cap}]({f['rel_path']}) (尺寸 {f.get('width', 0)}x{f.get('height', 0)}, 原文对应: {f.get('caption') or '无'})"
            if f.get("vlm_markdown"):
                line += f"\n  视觉模型提取内容:\n  {str(f['vlm_markdown']).replace(chr(10), chr(10) + '  ')}"
            fig_lines.append(line)
        fig_block = "\n".join(fig_lines) or "- 本篇未提供可用本地配图。"

        ref_lines = []
        for r in (references or ())[:6]:
            st = "已抓取" if r.get("ok") else "未抓到全文"
            excerpt = str(r.get("excerpt") or r.get("summary") or "").strip()[:550]
            ref_lines.append(f"- [{r.get('title') or r.get('url')}]({r.get('url', '')}) ({st}): {excerpt}")
        ref_block = "\n".join(ref_lines) or "- 无外链扩展结果。"

        loc_items = (enrichment or {}).get("local_related") or []
        loc_block = "\n".join(f"- [[{i.get('title', '')}]] — {str(i.get('snippet') or '')[:120]}" for i in loc_items[:5]) or "- 暂无高相关本地历史笔记。"
        web_items = (enrichment or {}).get("web_related") or []
        web_block = "\n".join(f"- [{i.get('title', '')}]({i.get('url', '')}) — {str(i.get('snippet') or '')[:140]}" for i in web_items[:4]) or "- 未启用或无额外联网搜索结果。"

        system_msg = (
            "你是一位精通个人知识管理（Obsidian / Karpathy LLM Wiki / 费曼拆解法）的研究分析师。"
            "请把给定资料编译为一篇结构严谨、图文并茂、有实质扩展深度的**简体中文** Obsidian 学习笔记。"
            "必须严格区分事实边界：【原文依据】与【延伸扩展】绝不混淆；保留原文关键型号、参数、实测数字、步骤与避坑细节，总篇幅控制在约 3000–6000 字高密度精华，用清晰对比表与简洁要点表达，绝不把长文压成空泛几句话，也不要输出整段原文拷贝、多余套话、YAML frontmatter 或顶级 `# 标题`。"
        )
        prompt = (
            f"请根据以下输入，直接以 `## 📖 概览与核心结论` 开头输出 Markdown 正文：\n\n"
            f"- 标题：{title}\n- 分类：{category or '专业技术'}\n- 作者：{author or '未知'} | 发布时间：{published_at or '未知'} | 类型：{source_type}\n- 原文链接：{source_ref}\n\n"
            f"### 必须包含的章节结构\n"
            f"1. `## 📖 概览与核心结论`：含元信息表格（来源/作者/定位/适用人群/核心结论）+ 3–5 句高密度总述。\n"
            f"2. `## 🧠 核心框架与原理图解`：用 Mermaid `flowchart LR` 或 `flowchart TD` 绘制核心原理/选型架构图（节点文本含括号请加双引号），如有合适架构图或封面图可原位插入 `![图注](assets/img_XX.ext)`。\n"
            f"3. `## 🔍 核心知识点深度拆解`：按文章逻辑分小节拆解（`### 1. ...`），使用 Markdown 对比表、列表和加粗重点完整保留技术方案、关键硬件/模型选型参数、实操步骤、避坑清单、局限/硬伤；并在对应位置插入相关本地配图 `![图N：图注](assets/img_XX.ext)`，如该图有视觉模型提取的表格/架构要点，紧接放在图片下方。\n"
            f"4. `## 🔗 引用资料精要与深度展开`：总结已抓取引用链接的核心价值与关联；仅抓到首页/未抓通的链接如实标注“仅记录链接”。\n"
            f"5. `## 🌐 知识点延伸与横向扩展`：每条必须以 `【延伸扩展】` 标注（与全文中的 `【原文依据】` 区分）：解释文中关键技术概念/开源生态背景、补充同类方案横向对比表，并结合下方的“本地历史笔记”分析与现有知识体系的联动和差异（使用 `[[笔记名]]` 双链）。\n"
            f"6. `## 💡 应用启发、待验证问题与行动清单`：列出可落地的实践建议、待查证问题（❓）及可执行 Checklist（`- [ ]`）。\n\n"
            f"=== 可用本地配图（assets/ 相对路径）===\n{fig_block}\n\n"
            f"=== 展开的引用链接资料 ===\n{ref_block}\n\n"
            f"=== 本地历史知识库关联 ===\n{loc_block}\n\n"
            f"=== 联网背景补充 ===\n{web_block}\n\n"
            f"=== 原文素材 ===\n{source_slice}\n"
        )

        self.last_compile_fallback_from = ""
        max_toks = max(self.max_tokens, 6144)
        compile_errors: list[str] = []
        first_target = targets[0]
        for target in targets:
            self._active_target = target
            try:
                eff_to = max(120.0, float(target.timeout or self.request_timeout))
                raw_out = self._call_llm_text(prompt, system=system_msg, max_tokens=max_toks, timeout=eff_to, stream=True)
                cleaned = _clean_compiled_markdown(raw_out, title=title)
                if len(cleaned) >= 350 and "## " in cleaned:
                    if compile_errors:
                        self.last_compile_fallback_from = compile_errors[-1]
                    elif target != first_target:
                        self.last_compile_fallback_from = f"{first_target.provider}/{first_target.model}: skipped"
                    return cleaned, f"{target.provider}/{target.model}"
                msg = f"short output ({len(cleaned)} chars)"
                compile_errors.append(f"{target.provider}/{target.model}: {msg}")
                logger.warning("Compiled note too short from %s (%d chars)", target.model, len(cleaned))
                self._trip_circuit(target)
            except Exception as exc:
                msg = str(exc)[:180] or type(exc).__name__
                compile_errors.append(f"{target.provider}/{target.model}: {msg}")
                self._trip_circuit(target)
                logger.warning("Deep note compile failed (%s/%s): %s", target.provider or "custom", target.model, msg)
        if compile_errors:
            self.last_compile_fallback_from = " | ".join(compile_errors[:3])
        return "", ""

    def _llm_analyze(
        self,
        material: dict[str, Any] | str | None,
        source_type: str,
        *,
        allowed_categories: tuple[str, ...] | None = None,
        fast_mode: bool = False,
    ) -> dict[str, Any] | None:
        text = str(material.get("content") or material.get("text") or "") if isinstance(material, dict) else (material if isinstance(material, str) else "")
        if len(text.strip()) < 20:
            return None
        t = self._current_target()
        eff_req_timeout = float(t.timeout or self.request_timeout)
        deadline = time.monotonic() + max(5.0, self.budget_seconds, eff_req_timeout + 5.0)
        lang_inst = _output_language_instruction()
        lang_suffix = f" {lang_inst}" if lang_inst else ""
        if fast_mode:
            cleaned_text = text.strip()
            source_body = f"{cleaned_text[:7500]}\n\n[...]\n\n{cleaned_text[-2000:]}" if len(cleaned_text) > 10000 else cleaned_text
        else:
            chunks = self._split_chunks(text)
            source_body = chunks[0]
            if len(chunks) > 1:
                part_notes, map_ok, pool = [c[:1500] for c in chunks], 0, ThreadPoolExecutor(max_workers=min(4, len(chunks)))
                try:
                    fmap = {}
                    for idx, chunk in enumerate(chunks, 1):
                        if (rem := deadline - time.monotonic()) <= 8.0:
                            break
                        p = f'Summarize part {idx}/{len(chunks)} of this {source_type}.{lang_suffix} Extract all key claims, technical concepts, entities, and outbound URLs verbatim as JSON:\n{{"summary": "...", "points": ["..."]}}\n\nText:\n{chunk}'
                        fmap[pool.submit(self._call_llm_json, p, timeout=min(eff_req_timeout, max(8.0, rem - 5.0)))] = idx - 1
                    try:
                        for fut in as_completed(fmap, timeout=max(1.0, deadline - time.monotonic() - 5.0)):
                            try:
                                if mapped := fut.result():
                                    part_notes[fmap[fut]] = json.dumps(mapped, ensure_ascii=False)
                                    map_ok += 1
                            except Exception as exc:
                                logger.warning("LLM map chunk %d failed: %s", fmap[fut], exc)
                    except TimeoutError:
                        pass
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
                if map_ok == 0:
                    raise RuntimeError("all LLM map chunks failed")
                source_body = "\n\n".join(part_notes)[: self.chunk_chars]

        cat_inst = f'  "category": "pick strictly one from {list(allowed_categories)}",\n  "category_confidence": 0.0-1.0,\n' if allowed_categories else ""
        lang_line = f"{lang_inst}\n" if lang_inst else ""
        prompt = (
            f'Analyze this {source_type} material thoroughly. {lang_line}Return JSON only:\n{{\n  "summary": "3-6 sentence structured executive summary",\n{cat_inst}'
            f'  "claims": [{{"text": "core thesis or finding", "evidence": "supporting evidence", "confidence": 0.0-1.0}}],\n'
            f'  "concepts": [{{"name": "concept or entity", "description": "concise explanation"}}],\n'
            f'  "action_items": ["actionable takeaway or next step"],\n  "open_questions": ["open question worth verifying or researching"],\n'
            f'  "risks": ["limitation, caveat, or risk"],\n  "quality_score": 0.0-1.0\n}}\n\nMaterial:\n{source_body}'
        )
        return self._call_llm_json(prompt, timeout=min(eff_req_timeout, max(8.0, deadline - time.monotonic())))

    def _endpoint(self) -> str:
        return self._current_target().endpoint()

    def _headers(self) -> dict[str, str]:
        t = self._current_target()
        return {"Content-Type": "application/json", **({"x-api-key": t.api_key, "anthropic-version": "2023-06-01"} if t.provider == "anthropic" else {"Authorization": f"Bearer {t.api_key}"})}

    def _build_request(self, prompt: str, *, json_output: bool = True, system: str = "", max_tokens: int | None = None, stream: bool = False) -> dict[str, Any]:
        t = self._current_target()
        if t.is_responses_api:
            inst = system or ("Return valid JSON only." if json_output else "请用简体中文编写结构化知识笔记。")
            req: dict[str, Any] = {"model": t.model, "instructions": inst, "input": [{"role": "user", "content": prompt}], "stream": True}
            if not json_output:
                req["reasoning"] = {"effort": "low"}
            return req
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        base: dict[str, Any] = {"model": t.model, "messages": msgs, "max_tokens": max_tokens or self.max_tokens}
        if t.provider == "anthropic":
            if system:
                base["system"] = system
                base["messages"] = [{"role": "user", "content": prompt}]
            return base
        base["temperature"] = 0.2 if not json_output else 0.1
        if stream:
            base["stream"] = True
        if json_output and t.json_mode:
            base["response_format"] = {"type": "json_object"}
        if json_output and t.disable_thinking:
            base["thinking"] = {"type": "disabled"}
        return base

    def _extract_content(self, data: dict[str, Any]) -> str:
        t = self._current_target()
        if t.provider == "anthropic":
            return data["content"][0]["text"]
        if "output_text" in data:
            return data["output_text"]
        if "output" in data and isinstance(data["output"], list):
            parts = [str(p["text"]) for item in data["output"] if isinstance(item, dict) for p in (item.get("content") or []) if isinstance(p, dict) and p.get("text")]
            if parts:
                return "".join(parts)
        return data["choices"][0]["message"]["content"]


def _clean_compiled_markdown(raw: str, *, title: str = "") -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:markdown|md)?\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    if text.startswith("---\n"):
        if (end := text.find("\n---\n", 4)) != -1:
            text = text[end + 5 :].strip()
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith("# ") and (not title or title[:12] in lines[0] or lines[0].lstrip("# ").strip() == title.strip()):
        lines = lines[1:]
    return "\n".join(lines).strip()


def analyze_material_llm(material, source_type: str = "article") -> dict[str, Any]:
    return LlmKnowledgeAnalyzer().analyze(material, source_type).to_dict()
