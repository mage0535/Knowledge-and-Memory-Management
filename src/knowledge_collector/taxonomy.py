"""Closed-set category taxonomy, safe Obsidian topic paths, and remote guardrails."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable
import unicodedata

import yaml

INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
WHITESPACE_RE = re.compile(r"\s+")
DEFAULT_TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "configs" / "taxonomy.example.yaml"
_WIN_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})
_TAXONOMY_LOCK = threading.Lock()
_TAXONOMY_CACHE: dict[tuple[str, int, int, str, str], "TaxonomyConfig"] = {}


@dataclass(frozen=True)
class CategoryRule:
    name: str
    aliases: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


@dataclass
class TaxonomyConfig:
    version: int = 1
    fallback_category: str = "Other"
    confidence_threshold: float = 0.7
    categories: tuple[CategoryRule, ...] = field(default_factory=tuple)

    @property
    def allowed_names(self) -> tuple[str, ...]:
        return tuple(cat.name for cat in self.categories)

    def resolve_name(self, candidate: str) -> str | None:
        if not (raw := (candidate or "").strip()):
            return None
        lowered = raw.lower()
        return next((c.name for c in self.categories if c.name == raw or c.name.lower() == lowered or any(a.lower() == lowered for a in c.aliases)), None)


def _default_rules() -> tuple[CategoryRule, ...]:
    return (
        CategoryRule("Technology", ("tech", "ai", "dev", "engineering"), ("ai", "agent", "llm", "rag", "python", "api", "architecture", "software", "大模型", "架构", "技术", "开发")),
        CategoryRule("Society", ("social", "culture", "workplace", "psychology"), ("society", "culture", "psychology", "career", "communication", "社会", "认知", "职场", "沟通", "心理")),
        CategoryRule("Art", ("design", "visual", "film", "creative"), ("art", "design", "visual", "film", "aesthetic", "艺术", "设计", "美学", "影视", "视觉")),
        CategoryRule("Music", ("audio", "sound"), ("music", "audio", "composition", "melody", "rhythm", "音乐", "作曲", "编曲", "乐理", "音频")),
        CategoryRule("Finance", ("business", "economics", "investment"), ("finance", "business", "market", "investment", "stock", "财经", "商业", "投资", "金融", "财报")),
        CategoryRule("Other", ("misc", "general", "uncategorized"), ()),
    )


_ZH_TO_DEFAULT_KEY = {"专业技术": "technology", "技术": "technology", "社会": "society", "艺术": "art", "音乐": "music", "财经与商业": "finance", "财经": "finance", "其他": "other"}


def _rule_for_env_category(name: str) -> CategoryRule:
    mapped = _ZH_TO_DEFAULT_KEY.get(name.strip(), name.strip().lower())
    return next((CategoryRule(name=name, aliases=p.aliases, keywords=p.keywords) for p in _default_rules() if p.name.lower() == mapped or mapped in p.aliases), CategoryRule(name=name))


def _cache_store(key: tuple[str, int, int, str, str], cfg: TaxonomyConfig) -> TaxonomyConfig:
    with _TAXONOMY_LOCK:
        if len(_TAXONOMY_CACHE) > 32:
            _TAXONOMY_CACHE.clear()
        _TAXONOMY_CACHE[key] = cfg
    return cfg


def load_taxonomy(config_path: str | Path | None = None) -> TaxonomyConfig:
    """Load taxonomy from KMM_TAXONOMY_FILE, KMM_CATEGORIES env, or example config (mtime-cached)."""
    env_cats, env_file, env_fb = os.environ.get("KMM_CATEGORIES", "").strip(), os.environ.get("KMM_TAXONOMY_FILE", "").strip(), os.environ.get("KMM_FALLBACK_CATEGORY", "").strip()
    if env_cats and not config_path and not env_file:
        key = ("env", 0, 0, env_cats, env_fb)
        with _TAXONOMY_LOCK:
            if (cached := _TAXONOMY_CACHE.get(key)) is not None:
                return cached
        if names := [p.strip() for p in env_cats.split(",") if p.strip()]:
            rules = tuple(_rule_for_env_category(n) for n in names)
            fb = env_fb or names[-1]
            if fb not in names:
                rules = rules + (_rule_for_env_category(fb),)
            return _cache_store(key, TaxonomyConfig(fallback_category=fb, categories=rules))

    explicit = Path(config_path or env_file).expanduser() if (config_path or env_file) else None
    path = explicit if explicit and explicit.exists() else (DEFAULT_TAXONOMY_PATH if DEFAULT_TAXONOMY_PATH.exists() else None)
    if path is None:
        return TaxonomyConfig(categories=_default_rules())
    try:
        st = path.stat()
        mtime_ns, size = int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        mtime_ns, size = 0, 0
    key = (str(path), mtime_ns, size, env_cats, env_fb)
    with _TAXONOMY_LOCK:
        if (cached := _TAXONOMY_CACHE.get(key)) is not None:
            return cached

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rules_list = [
        CategoryRule(name=i.strip()) if isinstance(i, str) else CategoryRule(
            name=str(i["name"]).strip(),
            aliases=tuple(str(a).strip() for a in (i.get("aliases") or []) if str(a).strip()),
            keywords=tuple(str(k).strip().lower() for k in (i.get("keywords") or []) if str(k).strip()),
        )
        for i in (raw.get("categories") or [])
        if (isinstance(i, str) and i.strip()) or (isinstance(i, dict) and str(i.get("name", "")).strip())
    ] or list(_default_rules())
    names = [r.name for r in rules_list]
    fb = str(raw.get("fallback_category") or names[-1]).strip()
    return _cache_store(key, TaxonomyConfig(
        version=int(raw.get("version", 1)),
        fallback_category=fb if fb in names else names[-1],
        confidence_threshold=float(raw.get("confidence_threshold", 0.7)),
        categories=tuple(rules_list),
    ))


def classify_category(
    title: str, content: str = "", *, requested_category: str | None = None,
    llm_fn: Callable[[str, str, tuple[str, ...]], tuple[str, float] | dict[str, Any] | str] | None = None,
    config: TaxonomyConfig | None = None,
) -> tuple[str, float, str]:
    cfg = config or load_taxonomy()
    if requested_category is not None and str(requested_category).strip():
        if not (resolved := cfg.resolve_name(str(requested_category))):
            raise ValueError(f"Unsupported category {requested_category!r}; allowed categories: {list(cfg.allowed_names)}")
        return resolved, 1.0, "explicit"

    if llm_fn is not None:
        try:
            verdict = llm_fn(title, content[:4000], cfg.allowed_names)
            parsed = json.loads(verdict) if isinstance(verdict, str) else verdict
            cat_raw, conf = (str(parsed[0]), float(parsed[1])) if isinstance(parsed, tuple) and len(parsed) >= 2 else (str(parsed.get("category") or ""), float(parsed.get("confidence", 0.0)))
            if (resolved := cfg.resolve_name(cat_raw)) and conf >= cfg.confidence_threshold:
                return resolved, round(min(conf, 1.0), 2), "llm"
        except Exception:
            pass

    title_l, body_l = (title or "").lower(), (content or "")[:12000].lower()
    scores = []
    for rule in cfg.categories:
        if rule.name == cfg.fallback_category or not rule.keywords:
            continue
        score = sum(3.0 if kw.lower() in title_l else (1.0 + 0.25 * (min(body_l.count(kw.lower()), 3) - 1) if kw.lower() in body_l else 0.0) for kw in rule.keywords)
        if score > 0:
            scores.append((score, rule.name))
    scores.sort(key=lambda item: (-item[0], item[1]))
    if not scores:
        return cfg.fallback_category, 0.3, "fallback"
    top_score, top_cat = scores[0]
    second = scores[1][0] if len(scores) > 1 else 0.0
    conf = round(min(0.98, 0.55 + 0.25 * (top_score / max(sum(s for s, _ in scores), 1.0)) + 0.2 * ((top_score - second) / max(top_score, 1.0)) + 0.05 * min(top_score, 4.0)), 2)
    return (cfg.fallback_category, conf, "fallback_low_confidence") if (top_score < 2.0 or conf < cfg.confidence_threshold) else (top_cat, conf, "keywords")


def resolve_category_with_suggestion(title: str, content: str = "", *, requested_category: str | None = None, suggested_category: Any = None, config: TaxonomyConfig | None = None) -> tuple[str, float, str]:
    cfg = config or load_taxonomy()
    cat, conf, method = classify_category(title, content, requested_category=requested_category, config=cfg)
    if not requested_category and suggested_category and cat == cfg.fallback_category:
        if (resolved_llm := cfg.resolve_name(str(suggested_category))) and resolved_llm != cfg.fallback_category:
            return resolved_llm, 0.8, "llm"
    return cat, conf, method


def sanitize_topic_name(name: str, *, max_len: int = 80) -> str:
    raw = unicodedata.normalize("NFC", (name or "").strip())
    if ".." in Path(raw).parts or raw in {".", ".."}:
        raise ValueError(f"Invalid topic name containing path traversal: {name!r}")
    raw = WHITESPACE_RE.sub(" ", INVALID_FILENAME_CHARS_RE.sub("-", raw)).strip(" .-_\t")
    if raw.lower().endswith(".md"):
        raw = raw[:-3].strip(" .-_\t")
    if len(raw) > max_len:
        raw = raw[:max_len].strip(" .-_\t")
    if raw.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
        raw = f"{raw[: max(1, max_len - 5)]}_note"
    if not raw or raw in {".", ".."}:
        raise ValueError(f"Empty or unsafe topic name: {name!r}")
    return raw


def resolve_obsidian_note_path(notes_root: Path, category: str, topic: str, *, config: TaxonomyConfig | None = None) -> tuple[Path, Path]:
    cfg = config or load_taxonomy()
    if not (canonical_cat := cfg.resolve_name(category)):
        raise ValueError(f"Category {category!r} is not in allowlist {list(cfg.allowed_names)}")
    clean_topic, root_resolved = sanitize_topic_name(topic), notes_root.resolve()
    note_dir = (root_resolved / canonical_cat / clean_topic).resolve()
    note_path = (note_dir / f"{clean_topic}.md").resolve()
    if not note_path.is_relative_to(root_resolved):
        raise ValueError(f"Resolved note path escapes notes_root: {note_path}")
    return note_dir, note_path


def parse_allowed_remote_prefixes(raw: str | None = None) -> tuple[str, ...]:
    value = raw if raw is not None else os.environ.get("KMM_ALLOWED_REMOTE_PREFIXES", "")
    return tuple(p.strip().rstrip("/") for p in value.split(",") if p.strip())


def validate_remote_target(remote_target: str, *, allowed_prefixes: list[str] | tuple[str, ...] | None = None) -> str:
    remote_name, sep, remote_path = (remote_target or "").strip().partition(":")
    if not sep or not remote_name:
        raise ValueError(f"remote target must be formatted like 'remote:path', got: {remote_target!r}")
    if any(bad in remote_name for bad in ('"', "'", "/", "\\", " ")):
        raise ValueError(f"invalid remote name: {remote_name!r}")
    raw_sub = remote_path.replace("\\", "/")
    norm = raw_sub.strip("/")
    if any(seg in {".", ".."} or '"' in seg for seg in norm.split("/") if seg):
        raise ValueError(f"unsafe remote path segments in {remote_target!r}")
    prefix = "/" if raw_sub.startswith("/") else ""
    canonical = f"{remote_name}:{prefix}{norm}" if norm else f"{remote_name}:{prefix}"
    prefixes = tuple(p.strip().rstrip("/") for p in allowed_prefixes) if allowed_prefixes is not None else parse_allowed_remote_prefixes()
    if prefixes and not any(canonical == p or canonical.startswith(f"{p}/") for p in prefixes):
        raise ValueError(f"Unauthorized cloud remote target {canonical!r}; allowed prefixes: {list(prefixes)}")
    return canonical
