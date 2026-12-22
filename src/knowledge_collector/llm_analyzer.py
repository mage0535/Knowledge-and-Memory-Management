"""Optional LLM-powered knowledge analyzer with pooled HTTP, Map-Reduce, and logged fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import os
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from .analysis import KnowledgeAnalyzer, KnowledgeObject

logger = logging.getLogger("kmm.llm_analyzer")
DEFAULT_MODELS = {"openai": "gpt-4.1-mini", "deepseek": "deepseek-chat", "anthropic": "claude-sonnet-4-20250514", "openai-compatible": "gpt-4.1-mini"}
_LLM_SESSION_LOCK = threading.Lock()
_LLM_SESSION: requests.Session | None = None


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
        self.provider = os.environ.get("KMM_LLM_PROVIDER", "").strip()
        self.api_key = os.environ.get("KMM_LLM_API_KEY", "").strip()
        self.base_url = os.environ.get("KMM_LLM_BASE_URL", "").strip().rstrip("/")
        self.model = os.environ.get("KMM_LLM_MODEL", DEFAULT_MODELS.get(self.provider, "gpt-4.1-mini"))
        self.max_tokens = int(os.environ.get("KMM_LLM_MAX_TOKENS", "4096"))
        self.chunk_chars = int(os.environ.get("KMM_LLM_CHUNK_CHARS", "9000"))
        self.request_timeout = float(os.environ.get("KMM_LLM_REQUEST_TIMEOUT", "35"))
        self.budget_seconds = float(os.environ.get("KMM_LLM_BUDGET_SECONDS", "65"))
        self._deterministic = KnowledgeAnalyzer()

    @property
    def available(self) -> bool:
        return bool((self.provider or self.base_url) and self.api_key)

    def analyze(self, material: dict[str, Any] | str | None, source_type: str = "article", *, allowed_categories: tuple[str, ...] | None = None) -> KnowledgeObject:
        if not self.available:
            return self._deterministic_with_metadata(material, source_type, extractor="deterministic")
        fallback_reason = "empty LLM response"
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
                ko.metadata["extractor"] = f"llm/{self.provider or 'custom'}"
                return ko
        except Exception as exc:
            fallback_reason = str(exc)[:200] or type(exc).__name__
            logger.warning("LLM analyze fallback triggered (%s): %s", self.provider or "custom", fallback_reason)
        return self._deterministic_with_metadata(material, source_type, extractor=f"llm/{self.provider or 'custom'}-fallback", fallback_reason=fallback_reason)

    def _deterministic_with_metadata(self, material: dict[str, Any] | str | None, source_type: str, extractor: str, fallback_reason: str = "") -> KnowledgeObject:
        ko = self._deterministic.analyze(material, source_type)
        ko.metadata["extractor"] = extractor
        if fallback_reason:
            ko.metadata["llm_fallback_reason"] = fallback_reason
        return ko

    def _split_chunks(self, text: str) -> list[str]:
        cleaned = text.strip()
        return [cleaned] if len(cleaned) <= self.chunk_chars else [cleaned[i : i + self.chunk_chars] for i in range(0, len(cleaned), self.chunk_chars)][:8]

    def _call_llm_json(self, prompt: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        if not (endpoint := self._endpoint()):
            return None
        resp = _get_llm_session().post(endpoint, json=self._build_request(prompt), headers=self._headers(), timeout=max(1.0, float(timeout or self.request_timeout)))
        resp.raise_for_status()
        content = self._extract_content(resp.json()).strip()
        if content.startswith("```"):
            content = content.replace("```json", "").replace("```", "").strip()
        return json.loads(content)

    def _llm_analyze(self, material: dict[str, Any] | str | None, source_type: str, *, allowed_categories: tuple[str, ...] | None = None) -> dict[str, Any] | None:
        text = str(material.get("content") or material.get("text") or "") if isinstance(material, dict) else (material if isinstance(material, str) else "")
        if len(text.strip()) < 20:
            return None
        deadline, chunks = time.monotonic() + max(5.0, self.budget_seconds), self._split_chunks(text)
        source_body = chunks[0]
        if len(chunks) > 1:
            part_notes, pool = [c[:1500] for c in chunks], ThreadPoolExecutor(max_workers=min(4, len(chunks)))
            try:
                fmap = {}
                for idx, chunk in enumerate(chunks, 1):
                    if (rem := deadline - time.monotonic()) <= 8.0:
                        break
                    p = f'Summarize part {idx}/{len(chunks)} of this {source_type}. Extract all key claims, technical concepts, entities, and outbound URLs verbatim as JSON:\n{{"summary": "...", "points": ["..."]}}\n\nText:\n{chunk}'
                    fmap[pool.submit(self._call_llm_json, p, timeout=min(self.request_timeout, max(8.0, rem - 5.0)))] = idx - 1
                try:
                    for fut in as_completed(fmap, timeout=max(1.0, deadline - time.monotonic() - 5.0)):
                        try:
                            if mapped := fut.result():
                                part_notes[fmap[fut]] = json.dumps(mapped, ensure_ascii=False)
                        except Exception as exc:
                            logger.warning("LLM map chunk %d failed: %s", fmap[fut], exc)
                except TimeoutError:
                    pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            source_body = "\n\n".join(part_notes)[: self.chunk_chars]

        cat_inst = f'  "category": "pick strictly one from {list(allowed_categories)}",\n  "category_confidence": 0.0-1.0,\n' if allowed_categories else ""
        prompt = (
            f'Analyze this {source_type} material thoroughly. Return JSON only:\n{{\n  "summary": "3-6 sentence structured executive summary",\n{cat_inst}'
            f'  "claims": [{{"text": "core thesis or finding", "evidence": "supporting evidence", "confidence": 0.0-1.0}}],\n'
            f'  "concepts": [{{"name": "concept or entity", "description": "concise explanation"}}],\n'
            f'  "action_items": ["actionable takeaway or next step"],\n  "open_questions": ["open question worth verifying or researching"],\n'
            f'  "risks": ["limitation, caveat, or risk"],\n  "quality_score": 0.0-1.0\n}}\n\nMaterial:\n{source_body}'
        )
        return self._call_llm_json(prompt, timeout=min(self.request_timeout, max(8.0, deadline - time.monotonic())))

    def _endpoint(self) -> str:
        if self.base_url:
            if self.base_url.endswith(("/chat/completions", "/messages", "/responses")):
                return self.base_url
            return f"{self.base_url}/chat/completions" if self.base_url.endswith("/v1") else f"{self.base_url}/v1/chat/completions"
        return {
            "openai": "https://api.openai.com/v1/chat/completions",
            "deepseek": f"{os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/')}/v1/chat/completions",
            "anthropic": "https://api.anthropic.com/v1/messages",
        }.get(self.provider, "")

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", **({"x-api-key": self.api_key, "anthropic-version": "2023-06-01"} if self.provider == "anthropic" else {"Authorization": f"Bearer {self.api_key}"})}

    def _build_request(self, prompt: str) -> dict[str, Any]:
        base = {"model": self.model, "messages": [{"role": "user", "content": prompt}], "max_tokens": self.max_tokens}
        return base if self.provider == "anthropic" else {**base, "temperature": 0.1}

    def _extract_content(self, data: dict[str, Any]) -> str:
        if self.provider == "anthropic":
            return data["content"][0]["text"]
        return data["output_text"] if "output_text" in data else data["choices"][0]["message"]["content"]


def analyze_material_llm(material, source_type: str = "article") -> dict[str, Any]:
    return LlmKnowledgeAnalyzer().analyze(material, source_type).to_dict()
