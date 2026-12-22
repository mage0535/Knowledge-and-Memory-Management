"""Closed-set category taxonomy, safe Obsidian topic paths, and remote guardrails."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

import yaml


INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
WHITESPACE_RE = re.compile(r"\s+")
DEFAULT_TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "configs" / "taxonomy.example.yaml"


@dataclass(frozen=True)
class CategoryRule:
    """Single closed-set top-level category rule."""

    name: str
    aliases: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


@dataclass
class TaxonomyConfig:
    """Closed-set note taxonomy and validation policy."""

    version: int = 1
    fallback_category: str = "Other"
    confidence_threshold: float = 0.7
    categories: tuple[CategoryRule, ...] = field(default_factory=tuple)

    @property
    def allowed_names(self) -> tuple[str, ...]:
        return tuple(cat.name for cat in self.categories)

    def resolve_name(self, candidate: str) -> str | None:
        raw = (candidate or "").strip()
        if not raw:
            return None
        lowered = raw.lower()
        for cat in self.categories:
            if cat.name == raw or cat.name.lower() == lowered:
                return cat.name
            if any(alias.lower() == lowered for alias in cat.aliases):
                return cat.name
        return None


def _default_rules() -> tuple[CategoryRule, ...]:
    return (
        CategoryRule("Technology", ("tech", "ai", "dev", "engineering"), ("ai", "agent", "llm", "rag", "python", "api", "architecture", "software", "大模型", "架构", "技术", "开发")),
        CategoryRule("Society", ("social", "culture", "workplace", "psychology"), ("society", "culture", "psychology", "career", "communication", "社会", "认知", "职场", "沟通", "心理")),
        CategoryRule("Art", ("design", "visual", "film", "creative"), ("art", "design", "visual", "film", "aesthetic", "艺术", "设计", "美学", "影视", "视觉")),
        CategoryRule("Music", ("audio", "sound"), ("music", "audio", "composition", "melody", "rhythm", "音乐", "作曲", "编曲", "乐理", "音频")),
        CategoryRule("Finance", ("business", "economics", "investment"), ("finance", "business", "market", "investment", "stock", "财经", "商业", "投资", "金融", "财报")),
        CategoryRule("Other", ("misc", "general", "uncategorized"), ()),
    )


_ZH_TO_DEFAULT_KEY = {
    "专业技术": "technology",
    "技术": "technology",
    "社会": "society",
    "艺术": "art",
    "音乐": "music",
    "财经与商业": "finance",
    "财经": "finance",
    "其他": "other",
}


def _rule_for_env_category(name: str) -> CategoryRule:
    lowered = name.strip().lower()
    mapped = _ZH_TO_DEFAULT_KEY.get(name.strip(), lowered)
    for preset in _default_rules():
        if preset.name.lower() == mapped or mapped in preset.aliases:
            return CategoryRule(name=name, aliases=preset.aliases, keywords=preset.keywords)
    return CategoryRule(name=name)


def load_taxonomy(config_path: str | Path | None = None) -> TaxonomyConfig:
    """Load taxonomy from KMM_TAXONOMY_FILE, KMM_CATEGORIES env, or example config."""
    env_cats = os.environ.get("KMM_CATEGORIES", "").strip()
    if env_cats and not config_path and not os.environ.get("KMM_TAXONOMY_FILE"):
        names = [part.strip() for part in env_cats.split(",") if part.strip()]
        if names:
            rules = tuple(_rule_for_env_category(n) for n in names)
            fallback = os.environ.get("KMM_FALLBACK_CATEGORY", "").strip() or names[-1]
            if fallback not in names:
                rules = rules + (_rule_for_env_category(fallback),)
            return TaxonomyConfig(fallback_category=fallback, categories=rules)

    explicit = Path(config_path or os.environ.get("KMM_TAXONOMY_FILE", "")).expanduser() if (config_path or os.environ.get("KMM_TAXONOMY_FILE")) else None
    path = explicit if explicit and explicit.exists() else (DEFAULT_TAXONOMY_PATH if DEFAULT_TAXONOMY_PATH.exists() else None)
    if path is None:
        return TaxonomyConfig(categories=_default_rules())

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw_cats = raw.get("categories") or []
    rules: list[CategoryRule] = []
    for item in raw_cats:
        if isinstance(item, str) and item.strip():
            rules.append(CategoryRule(name=item.strip()))
        elif isinstance(item, dict) and str(item.get("name", "")).strip():
            rules.append(
                CategoryRule(
                    name=str(item["name"]).strip(),
                    aliases=tuple(str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()),
                    keywords=tuple(str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()),
                )
            )
    if not rules:
        rules = list(_default_rules())
    names = [r.name for r in rules]
    fallback = str(raw.get("fallback_category") or names[-1]).strip()
    if fallback not in names:
        fallback = names[-1]
    threshold = float(raw.get("confidence_threshold", 0.7))
    return TaxonomyConfig(
        version=int(raw.get("version", 1)),
        fallback_category=fallback,
        confidence_threshold=threshold,
        categories=tuple(rules),
    )


def classify_category(
    title: str,
    content: str = "",
    *,
    requested_category: str | None = None,
    llm_fn: Callable[[str, str, tuple[str, ...]], tuple[str, float] | dict[str, Any] | str] | None = None,
    config: TaxonomyConfig | None = None,
) -> tuple[str, float, str]:
    """Classify into a closed-set category, returning (category, confidence, method)."""
    cfg = config or load_taxonomy()

    if requested_category is not None and str(requested_category).strip():
        resolved = cfg.resolve_name(str(requested_category))
        if not resolved:
            raise ValueError(
                f"Unsupported category {requested_category!r}; allowed categories: {list(cfg.allowed_names)}"
            )
        return resolved, 1.0, "explicit"

    if llm_fn is not None:
        try:
            verdict = llm_fn(title, content[:4000], cfg.allowed_names)
            cat_raw = ""
            conf = 0.0
            if isinstance(verdict, tuple) and len(verdict) >= 2:
                cat_raw, conf = str(verdict[0]), float(verdict[1])
            elif isinstance(verdict, dict):
                cat_raw = str(verdict.get("category") or "")
                conf = float(verdict.get("confidence", 0.0))
            elif isinstance(verdict, str):
                parsed = json.loads(verdict)
                cat_raw = str(parsed.get("category") or "")
                conf = float(parsed.get("confidence", 0.0))
            resolved = cfg.resolve_name(cat_raw)
            if resolved and conf >= cfg.confidence_threshold:
                return resolved, round(min(conf, 1.0), 2), "llm"
        except Exception:
            pass

    title_l = (title or "").lower()
    body_l = (content or "")[:12000].lower()
    scores: list[tuple[float, str]] = []
    for rule in cfg.categories:
        if rule.name == cfg.fallback_category or not rule.keywords:
            continue
        score = 0.0
        for kw in rule.keywords:
            kw_l = kw.lower()
            if kw_l in title_l:
                score += 3.0
            elif kw_l in body_l:
                hits = min(body_l.count(kw_l), 3)
                score += 1.0 + 0.25 * (hits - 1)
        if score > 0:
            scores.append((score, rule.name))

    scores.sort(key=lambda item: (-item[0], item[1]))
    if not scores:
        return cfg.fallback_category, 0.3, "fallback"

    top_score, top_cat = scores[0]
    second_score = scores[1][0] if len(scores) > 1 else 0.0
    total = sum(s for s, _ in scores)
    margin = (top_score - second_score) / max(top_score, 1.0)
    confidence = round(min(0.98, 0.55 + 0.25 * (top_score / max(total, 1.0)) + 0.2 * margin + 0.05 * min(top_score, 4.0)), 2)
    if top_score < 2.0 or confidence < cfg.confidence_threshold:
        return cfg.fallback_category, confidence, "fallback_low_confidence"
    return top_cat, confidence, "keywords"


def resolve_category_with_suggestion(
    title: str,
    content: str = "",
    *,
    requested_category: str | None = None,
    suggested_category: Any = None,
    config: TaxonomyConfig | None = None,
) -> tuple[str, float, str]:
    """Classify via rules first, falling back to an allowlisted LLM category suggestion when needed."""
    cfg = config or load_taxonomy()
    chosen_cat, cat_conf, cat_method = classify_category(
        title,
        content,
        requested_category=requested_category,
        config=cfg,
    )
    if not requested_category and suggested_category and chosen_cat == cfg.fallback_category:
        resolved_llm = cfg.resolve_name(str(suggested_category))
        if resolved_llm and resolved_llm != cfg.fallback_category:
            return resolved_llm, 0.8, "llm"
    return chosen_cat, cat_conf, cat_method


def sanitize_topic_name(name: str, *, max_len: int = 80) -> str:
    """Normalize a topic name into a safe single directory/file basename."""
    raw = (name or "").strip()
    if ".." in Path(raw).parts or raw in {".", ".."}:
        raise ValueError(f"Invalid topic name containing path traversal: {name!r}")
    raw = INVALID_FILENAME_CHARS_RE.sub("-", raw)
    raw = WHITESPACE_RE.sub(" ", raw).strip(" .-_\t")
    if raw.lower().endswith(".md"):
        raw = raw[:-3].strip(" .-_\t")
    if len(raw) > max_len:
        raw = raw[:max_len].strip(" .-_\t")
    if not raw or raw in {".", ".."}:
        raise ValueError(f"Empty or unsafe topic name: {name!r}")
    return raw


def resolve_obsidian_note_path(
    notes_root: Path,
    category: str,
    topic: str,
    *,
    config: TaxonomyConfig | None = None,
) -> tuple[Path, Path]:
    """Resolve and validate <notes_root>/<category>/<topic>/<topic>.md."""
    cfg = config or load_taxonomy()
    canonical_cat = cfg.resolve_name(category)
    if not canonical_cat:
        raise ValueError(f"Category {category!r} is not in allowlist {list(cfg.allowed_names)}")
    clean_topic = sanitize_topic_name(topic)
    root_resolved = notes_root.resolve()
    note_dir = (root_resolved / canonical_cat / clean_topic).resolve()
    note_path = (note_dir / f"{clean_topic}.md").resolve()
    if not note_path.is_relative_to(root_resolved):
        raise ValueError(f"Resolved note path escapes notes_root: {note_path}")
    return note_dir, note_path


def parse_allowed_remote_prefixes(raw: str | None = None) -> tuple[str, ...]:
    value = raw if raw is not None else os.environ.get("KMM_ALLOWED_REMOTE_PREFIXES", "")
    return tuple(p.strip().rstrip("/") for p in value.split(",") if p.strip())


def validate_remote_target(
    remote_target: str,
    *,
    allowed_prefixes: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Validate rclone remote:path against traversal, bad characters, and optional allowlist."""
    target = (remote_target or "").strip()
    remote_name, sep, remote_path = target.partition(":")
    if not sep or not remote_name:
        raise ValueError(f"remote target must be formatted like 'remote:path', got: {remote_target!r}")
    if any(bad in remote_name for bad in ('"', "'", "/", "\\", " ")):
        raise ValueError(f"invalid remote name: {remote_name!r}")
    raw_sub = remote_path.replace("\\", "/")
    has_leading_slash = raw_sub.startswith("/")
    normalized_path = raw_sub.strip("/")
    segments = [seg for seg in normalized_path.split("/") if seg]
    if any(seg in {".", ".."} or '"' in seg for seg in segments):
        raise ValueError(f"unsafe remote path segments in {remote_target!r}")
    prefix = "/" if has_leading_slash else ""
    canonical = f"{remote_name}:{prefix}{normalized_path}" if normalized_path else f"{remote_name}:{prefix}"

    prefixes = tuple(p.strip().rstrip("/") for p in allowed_prefixes) if allowed_prefixes is not None else parse_allowed_remote_prefixes()
    if prefixes:
        if not any(canonical == p or canonical.startswith(f"{p}/") for p in prefixes):
            raise ValueError(f"Unauthorized cloud remote target {canonical!r}; allowed prefixes: {list(prefixes)}")
    return canonical
