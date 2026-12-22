"""Optional LLM-powered knowledge analyzer with pooled HTTP, Map-Reduce, and logged fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import logging
import os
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


def _extract_sse_responses_text(raw_text: str) -> str:
    deltas, final_texts, completed_texts = [], [], []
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
    return "".join(completed_texts) or "".join(final_texts) or "".join(deltas)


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
        self.provider = self._active_target.provider if self._active_target else os.environ.get("KMM_LLM_PROVIDER", "").strip()
        self.api_key = self._active_target.api_key if self._active_target else os.environ.get("KMM_LLM_API_KEY", "").strip()
        self.base_url = self._active_target.base_url if self._active_target else os.environ.get("KMM_LLM_BASE_URL", "").strip().rstrip("/")
        self.model = self._active_target.model if self._active_target else os.environ.get("KMM_LLM_MODEL", DEFAULT_MODELS.get(self.provider, "gpt-4.1-mini"))

    def _make_target(self, provider: str, base_url: str, model: str, api_key: str, *, disable_thinking: str = "", json_mode: str = "", timeout: Any = None) -> LlmTarget | None:
        p, bu, ak = provider.strip(), base_url.strip().rstrip("/"), api_key.strip()
        if not ((p or bu) and ak):
            return None
        m = model.strip() or DEFAULT_MODELS.get(p, "gpt-4.1-mini")
        dt = _truthy(disable_thinking) if disable_thinking != "" else ("sensenova" in bu.lower() or "sensenova" in m.lower())
        jm = _truthy(json_mode) if json_mode != "" else (p == "deepseek" or "deepseek.com" in bu.lower())
        t_val = float(timeout) if timeout not in (None, "") else None
        return LlmTarget(provider=p, base_url=bu, model=m, api_key=ak, disable_thinking=dt, json_mode=jm, timeout=t_val)

    def _load_targets(self) -> list[LlmTarget]:
        raw_list: list[LlmTarget] = []
        if primary := self._make_target(
            os.environ.get("KMM_LLM_PROVIDER", ""), os.environ.get("KMM_LLM_BASE_URL", ""),
            os.environ.get("KMM_LLM_MODEL", ""), os.environ.get("KMM_LLM_API_KEY", ""),
            disable_thinking=os.environ.get("KMM_LLM_DISABLE_THINKING", ""), json_mode=os.environ.get("KMM_LLM_JSON_MODE", ""),
        ):
            raw_list.append(primary)
        if secondary := self._make_target(
            os.environ.get("KMM_LLM_FALLBACK_PROVIDER", "openai-compatible"), os.environ.get("KMM_LLM_FALLBACK_BASE_URL", ""),
            os.environ.get("KMM_LLM_FALLBACK_MODEL", ""), os.environ.get("KMM_LLM_FALLBACK_API_KEY", ""),
            disable_thinking=os.environ.get("KMM_LLM_FALLBACK_DISABLE_THINKING", ""), json_mode=os.environ.get("KMM_LLM_FALLBACK_JSON_MODE", ""),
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
                        timeout=item.get("timeout"),
                    ):
                        raw_list.append(cand)
            except ValueError:
                pass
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

    def analyze(self, material: dict[str, Any] | str | None, source_type: str = "article", *, allowed_categories: tuple[str, ...] | None = None) -> KnowledgeObject:
        if not self.available:
            return self._deterministic_with_metadata(material, source_type, extractor="deterministic")
        errors: list[str] = []
        primary_target = self.targets[0]
        for idx, target in enumerate(self._ordered_targets()):
            self._active_target = target
            try:
                obj = self._llm_analyze(material, source_type, allowed_categories=allowed_categories)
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

    def _call_llm_json(self, prompt: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        t = self._current_target()
        if not (endpoint := t.endpoint()):
            return None
        host = (urlparse(endpoint).hostname or "").lower()
        eff_timeout = max(1.0, float(timeout or t.timeout or self.request_timeout))
        kw: dict[str, Any] = {"proxies": {"http": None, "https": None}} if host in {"127.0.0.1", "localhost", "::1"} else {}
        resp = _get_llm_session().post(endpoint, json=self._build_request(prompt), headers=self._headers(), timeout=eff_timeout, **kw)
        resp.raise_for_status()
        ctype = (getattr(resp, "headers", None) or {}).get("Content-Type", "").lower()
        body_text = getattr(resp, "text", "") or ""
        if "text/event-stream" in ctype or body_text.lstrip().startswith(("event:", "data:")):
            return _extract_json_object(_extract_sse_responses_text(body_text))
        return _extract_json_object(self._extract_content(resp.json()))

    def _llm_analyze(self, material: dict[str, Any] | str | None, source_type: str, *, allowed_categories: tuple[str, ...] | None = None) -> dict[str, Any] | None:
        text = str(material.get("content") or material.get("text") or "") if isinstance(material, dict) else (material if isinstance(material, str) else "")
        if len(text.strip()) < 20:
            return None
        t = self._current_target()
        eff_req_timeout = float(t.timeout or self.request_timeout)
        deadline = time.monotonic() + max(5.0, self.budget_seconds, eff_req_timeout + 5.0)
        chunks = self._split_chunks(text)
        source_body = chunks[0]
        lang_inst = _output_language_instruction()
        lang_suffix = f" {lang_inst}" if lang_inst else ""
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

    def _build_request(self, prompt: str) -> dict[str, Any]:
        t = self._current_target()
        if t.is_responses_api:
            return {"model": t.model, "instructions": "Return valid JSON only.", "input": [{"role": "user", "content": prompt}], "stream": True}
        base: dict[str, Any] = {"model": t.model, "messages": [{"role": "user", "content": prompt}], "max_tokens": self.max_tokens}
        if t.provider == "anthropic":
            return base
        base["temperature"] = 0.1
        if t.json_mode:
            base["response_format"] = {"type": "json_object"}
        if t.disable_thinking:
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


def analyze_material_llm(material, source_type: str = "article") -> dict[str, Any]:
    return LlmKnowledgeAnalyzer().analyze(material, source_type).to_dict()
