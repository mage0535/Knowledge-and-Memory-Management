"""Optional LLM-powered knowledge analyzer with Map-Reduce long-text support and deterministic fallback.

Env:
  KMM_LLM_PROVIDER=openai|deepseek|anthropic|openai-compatible
  KMM_LLM_API_KEY=...
  KMM_LLM_BASE_URL=... (optional override)
  KMM_LLM_MODEL=...    (optional override)
  KMM_LLM_MAX_TOKENS=4096
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import time
from typing import Any

import requests

from .analysis import KnowledgeAnalyzer, KnowledgeObject


DEFAULT_MODELS = {
    "openai": "gpt-4.1-mini",
    "deepseek": "deepseek-chat",
    "anthropic": "claude-sonnet-4-20250514",
    "openai-compatible": "gpt-4.1-mini",
}


class LlmKnowledgeAnalyzer:
    """Optional LLM-enhanced analyzer with Map-Reduce chunking and deterministic fallback."""

    def __init__(self):
        self.provider = os.environ.get("KMM_LLM_PROVIDER", "").strip()
        self.api_key = os.environ.get("KMM_LLM_API_KEY", "").strip()
        self.base_url = os.environ.get("KMM_LLM_BASE_URL", "").strip().rstrip("/")
        self.model = os.environ.get(
            "KMM_LLM_MODEL",
            DEFAULT_MODELS.get(self.provider, "gpt-4.1-mini"),
        )
        self.max_tokens = int(os.environ.get("KMM_LLM_MAX_TOKENS", "4096"))
        self.chunk_chars = int(os.environ.get("KMM_LLM_CHUNK_CHARS", "9000"))
        self.request_timeout = float(os.environ.get("KMM_LLM_REQUEST_TIMEOUT", "35"))
        self.budget_seconds = float(os.environ.get("KMM_LLM_BUDGET_SECONDS", "65"))
        self._deterministic = KnowledgeAnalyzer()

    @property
    def available(self) -> bool:
        return bool((self.provider or self.base_url) and self.api_key)

    def analyze(
        self,
        material: dict[str, Any] | str | None,
        source_type: str = "article",
        *,
        allowed_categories: tuple[str, ...] | None = None,
    ) -> KnowledgeObject:
        if not self.available:
            return self._deterministic_with_metadata(material, source_type, extractor="deterministic")

        try:
            obj = self._llm_analyze(material, source_type, allowed_categories=allowed_categories)
            if obj and (obj.get("claims") or obj.get("summary")):
                ko = self._deterministic.analyze(material, source_type)
                ko.claims = obj.get("claims") or ko.claims
                ko.concepts = obj.get("concepts") or ko.concepts
                ko.action_items = obj.get("action_items") or ko.action_items
                ko.risks = obj.get("risks") or ko.risks
                ko.open_questions = obj.get("open_questions") or ko.open_questions
                ko.summary = obj.get("summary") or ko.summary
                if obj.get("category"):
                    ko.metadata["suggested_category"] = obj["category"]
                if obj.get("category_confidence") is not None:
                    ko.metadata["suggested_category_confidence"] = obj["category_confidence"]
                ko.quality["llm_score"] = obj.get("quality_score", 0.85)
                ko.metadata["extractor"] = f"llm/{self.provider or 'custom'}"
                return ko
        except Exception:
            pass

        return self._deterministic_with_metadata(
            material,
            source_type,
            extractor=f"llm/{self.provider or 'custom'}-fallback",
        )

    def _deterministic_with_metadata(self, material, source_type: str, extractor: str) -> KnowledgeObject:
        ko = self._deterministic.analyze(material, source_type)
        ko.metadata["extractor"] = extractor
        return ko

    def _split_chunks(self, text: str) -> list[str]:
        cleaned = text.strip()
        if len(cleaned) <= self.chunk_chars:
            return [cleaned]
        chunks: list[str] = []
        start = 0
        while start < len(cleaned) and len(chunks) < 8:
            end = min(len(cleaned), start + self.chunk_chars)
            chunks.append(cleaned[start:end])
            start = end
        return chunks

    def _call_llm_json(self, prompt: str, *, timeout: float | None = None) -> dict[str, Any] | None:
        endpoint = self._endpoint()
        if not endpoint:
            return None
        req_timeout = timeout if timeout is not None else self.request_timeout
        try:
            resp = requests.post(
                endpoint,
                json=self._build_request(prompt),
                headers=self._headers(),
                timeout=max(1.0, float(req_timeout)),
            )
            resp.raise_for_status()
            data = resp.json()
            content = self._extract_content(data)
            cleaned = content.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.replace("```json", "").replace("```", "").strip()
            return json.loads(cleaned)
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            return None

    def _llm_analyze(
        self,
        material: dict[str, Any] | str | None,
        source_type: str,
        *,
        allowed_categories: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        if isinstance(material, dict):
            text = str(material.get("content") or material.get("text") or "")
        elif isinstance(material, str):
            text = material
        else:
            text = ""
        if len(text.strip()) < 20:
            return None

        deadline = time.monotonic() + max(5.0, self.budget_seconds)
        chunks = self._split_chunks(text)
        source_body = chunks[0]
        if len(chunks) > 1:
            part_notes: list[str] = [c[:1500] for c in chunks]
            pool = ThreadPoolExecutor(max_workers=min(4, len(chunks)))
            try:
                future_map = {}
                for idx, chunk in enumerate(chunks, start=1):
                    map_prompt = (
                        f"Summarize part {idx}/{len(chunks)} of this {source_type}. "
                        f"Extract all key claims, technical concepts, entities, and outbound URLs verbatim as JSON:\n"
                        f'{{"summary": "...", "points": ["..."]}}\n\nText:\n{chunk}'
                    )
                    rem = deadline - time.monotonic()
                    if rem <= 8.0:
                        break
                    per_req = min(self.request_timeout, max(8.0, rem - 5.0))
                    future_map[pool.submit(self._call_llm_json, map_prompt, timeout=per_req)] = idx - 1
                wait_budget = max(1.0, deadline - time.monotonic() - 5.0)
                try:
                    for fut in as_completed(future_map, timeout=wait_budget):
                        pos = future_map[fut]
                        try:
                            mapped = fut.result()
                            if mapped:
                                part_notes[pos] = json.dumps(mapped, ensure_ascii=False)
                        except Exception:
                            pass
                except TimeoutError:
                    pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            source_body = "\n\n".join(part_notes)[: self.chunk_chars]

        cat_instruction = ""
        if allowed_categories:
            cat_instruction = (
                f'  "category": "pick strictly one from {list(allowed_categories)}",\n'
                f'  "category_confidence": 0.0-1.0,\n'
            )

        prompt = f"""Analyze this {source_type} material thoroughly. Return JSON only:
{{
  "summary": "3-6 sentence structured executive summary",
{cat_instruction}  "claims": [{{"text": "core thesis or finding", "evidence": "supporting evidence", "confidence": 0.0-1.0}}],
  "concepts": [{{"name": "concept or entity", "description": "concise explanation"}}],
  "action_items": ["actionable takeaway or next step"],
  "open_questions": ["open question worth verifying or researching"],
  "risks": ["limitation, caveat, or risk"],
  "quality_score": 0.0-1.0
}}

Material:
{source_body}"""
        reduce_timeout = min(self.request_timeout, max(8.0, deadline - time.monotonic()))
        return self._call_llm_json(prompt, timeout=reduce_timeout)

    def _endpoint(self) -> str:
        if self.base_url:
            if self.base_url.endswith(("/chat/completions", "/messages", "/responses")):
                return self.base_url
            return f"{self.base_url}/v1/chat/completions" if not self.base_url.endswith("/v1") else f"{self.base_url}/chat/completions"
        return {
            "openai": "https://api.openai.com/v1/chat/completions",
            "deepseek": f"{os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/')}/v1/chat/completions",
            "anthropic": "https://api.anthropic.com/v1/messages",
        }.get(self.provider, "")

    def _headers(self) -> dict[str, str]:
        base = {"Content-Type": "application/json"}
        if self.provider == "anthropic":
            base["x-api-key"] = self.api_key
            base["anthropic-version"] = "2023-06-01"
        else:
            base["Authorization"] = f"Bearer {self.api_key}"
        return base

    def _build_request(self, prompt: str) -> dict[str, Any]:
        if self.provider == "anthropic":
            return {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
        }

    def _extract_content(self, data: dict[str, Any]) -> str:
        if self.provider == "anthropic":
            return data["content"][0]["text"]
        if "output_text" in data:
            return data["output_text"]
        return data["choices"][0]["message"]["content"]


def analyze_material_llm(material, source_type: str = "article") -> dict[str, Any]:
    return LlmKnowledgeAnalyzer().analyze(material, source_type).to_dict()
