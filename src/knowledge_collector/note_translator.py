"""Optional note translation layer (OpenAI / DeepSeek chat completions)."""

from __future__ import annotations

import json
import os
from urllib.error import URLError
from urllib.request import Request, urlopen


def _translate_chat(url: str, model: str, text: str, target_lang: str) -> str:
    if not (key := os.environ.get("KMM_TRANSLATE_API_KEY", "")):
        return text
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": f"Translate to {target_lang}. Return only the translation, no explanation:\n\n{text}"}], "temperature": 0.1}).encode("utf-8")
    try:
        with urlopen(Request(url, data=payload, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}), timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"].strip()
    except (URLError, TimeoutError, KeyError, json.JSONDecodeError):
        return text


def _translate_openai(text: str, target_lang: str) -> str:
    return _translate_chat("https://api.openai.com/v1/chat/completions", "gpt-4o-mini", text, target_lang)


def _translate_deepseek(text: str, target_lang: str) -> str:
    ep = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    return _translate_chat(f"{ep}/v1/chat/completions", "deepseek-chat", text, target_lang)


def translate_text(text: str, target_lang: str, source_lang: str = "auto") -> str:
    p = os.environ.get("KMM_TRANSLATE_PROVIDER", "")
    return _translate_openai(text, target_lang) if p == "openai" else (_translate_deepseek(text, target_lang) if p == "deepseek" else text)


def translate_note_content(content: str, target_lang: str = "en", preserve_original: bool = True) -> str:
    if not os.environ.get("KMM_TRANSLATE_API_KEY"):
        return content + "\n\n> *Translation not available (set KMM_TRANSLATE_API_KEY)*\n" if preserve_original else content
    lines = [ln if (not (s := ln.strip()) or s.startswith(("#", "```", "---"))) else translate_text(s, target_lang) for ln in content.splitlines()]
    res = "\n".join(lines)
    return f"{res}\n\n---\n<details>\n<summary>Original ({target_lang} translated)</summary>\n\n{content}\n</details>\n" if preserve_original else res
