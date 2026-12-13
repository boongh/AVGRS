"""Shared proposal and synthesis literature parsing, identity and linking."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .._common import require_field_type
from .contracts import (
    LIT_CATEGORIES,
    LIT_RELATIONS,
    Finding,
    Link,
    Record,
)

if TYPE_CHECKING:
    from ..research_batch import ResearchBatch


def _normalize_source_ref(value: object) -> str:
    """Canonicalize an arXiv or DOI reference for deduplication."""
    ref = value.strip().casefold() if isinstance(value, str) else ""
    arxiv = re.fullmatch(
        r"(?:arxiv:\s*|https?://(?:[a-z0-9-]+\.)?arxiv\.org/(?:abs|pdf|html|e-print)/)?"
        r"((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z-]+)?/\d{7})(?:v\d+)?)"
        r"(?:\.pdf)?/?(?:[?#]\S*)?",
        ref,
    )
    if arxiv:
        return f"arxiv:{arxiv.group(1)}"
    doi = re.fullmatch(r"(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)", ref)
    return doi.group(1) if doi else ref


def _normalize_lit_title(value: object) -> str:
    """Collapse whitespace and case differences in a literature title."""
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _index_literature_record(
    lit_id: str,
    record: Record,
    lit_by_source_ref: dict[str, str],
    lit_by_title: dict[str, str],
) -> None:
    """Index the first matching literature ID by normalized reference and title."""
    if ref_key := _normalize_source_ref(record.get("source_ref")):
        lit_by_source_ref.setdefault(ref_key, lit_id)
    if title_key := _normalize_lit_title(record.get("title")):
        lit_by_title.setdefault(title_key, lit_id)


def _parse_new_literature(raw_entries: object) -> list[Finding]:
    """Validate proposal findings and return title, category, summary and optional source tuples."""
    if raw_entries is None:
        return []
    require_field_type(raw_entries, list, "new_literature must be a list")
    parsed = []
    for entry in raw_entries:
        require_field_type(entry, dict, "Each new_literature entry must be an object")
        raw_title = entry.get("title")
        raw_summary = entry.get("summary")
        raw_category = entry.get("category")
        raw_ref = entry.get("source_ref")
        if raw_ref is not None and not isinstance(raw_ref, str):
            raise ValueError("new_literature source_ref must be a string or null")
        item_title = raw_title.strip() if isinstance(raw_title, str) else ""
        item_summary = raw_summary.strip() if isinstance(raw_summary, str) else ""
        category = raw_category.strip() if isinstance(raw_category, str) else ""
        source_ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
        if not item_title or not item_summary:
            raise ValueError("new_literature entries require non-empty title and summary")
        if category not in LIT_CATEGORIES:
            raise ValueError(f"Invalid new_literature category {category!r}")
        parsed.append((item_title, category, item_summary, source_ref or None))
    return parsed


def _parse_literature_links(raw_links: object) -> list[Link]:
    """Validate edges and return source, destination, relation and optional rationale tuples."""
    if raw_links is None:
        return []
    require_field_type(raw_links, list, "literature_links must be a list")
    parsed = []
    for entry in raw_links:
        require_field_type(entry, dict, "Each literature_links entry must be an object")
        raw_src = entry.get("src")
        raw_dst = entry.get("dst")
        raw_rel = entry.get("relation")
        raw_rat = entry.get("rationale")
        if raw_rat is not None and not isinstance(raw_rat, str):
            raise ValueError("literature_links rationale must be a string or null")
        src = raw_src.strip() if isinstance(raw_src, str) else ""
        dst = raw_dst.strip() if isinstance(raw_dst, str) else ""
        relation = raw_rel.strip() if isinstance(raw_rel, str) else ""
        rationale = raw_rat.strip() if isinstance(raw_rat, str) else ""
        if not src or not dst:
            raise ValueError("literature_links entries require non-empty src and dst")
        if relation not in LIT_RELATIONS:
            raise ValueError(f"Invalid literature_links relation {relation!r}")
        parsed.append((src, dst, relation, rationale or None))
    return parsed


def _resolve_lit_ref(
    ref: str,
    literature: dict[str, Record],
    lit_by_source_ref: dict[str, str],
    lit_by_title: dict[str, str],
) -> str | None:
    """Resolve an ID, source reference or title to a literature ID when possible."""
    if ref in literature:
        return ref
    ref_key = _normalize_source_ref(ref)
    if ref_key and ref_key in lit_by_source_ref:
        return lit_by_source_ref[ref_key]
    title_key = _normalize_lit_title(ref)
    if title_key and title_key in lit_by_title:
        return lit_by_title[title_key]
    return None


def _record_new_literature(
    batch: ResearchBatch,
    entries: list[Finding],
    literature: dict[str, Record],
    lit_by_source_ref: dict[str, str],
    lit_by_title: dict[str, str],
) -> list[str]:
    """Reuse or insert findings and return their IDs in input order."""
    added_ids = []
    for item_title, category, item_summary, source_ref in entries:
        ref_key = _normalize_source_ref(source_ref)
        title_key = _normalize_lit_title(item_title)
        matched_id = (
            lit_by_source_ref.get(ref_key) if ref_key else None
        ) or lit_by_title.get(title_key)
        if matched_id is not None:
            added_ids.append(matched_id)
            continue
        lit = batch.cli(
            "db_cli",
            "add-lit",
            f"--title={item_title}",
            "--category",
            category,
            f"--summary={item_summary}",
            *([f"--source-ref={source_ref}"] if source_ref else []),
        )
        new_lit_id = lit["lit_id"]
        literature[new_lit_id] = lit
        if ref_key:
            lit_by_source_ref.setdefault(ref_key, new_lit_id)
        lit_by_title.setdefault(title_key, new_lit_id)
        added_ids.append(new_lit_id)
    return added_ids


def _record_literature_links(
    batch: ResearchBatch,
    links: list[Link],
    literature: dict[str, Record],
    lit_by_source_ref: dict[str, str],
    lit_by_title: dict[str, str],
) -> list[Record]:
    """Persist resolvable edges and return the successfully recorded relationships."""
    recorded = []
    for src_ref, dst_ref, relation, rationale in links:
        src_id = _resolve_lit_ref(src_ref, literature, lit_by_source_ref, lit_by_title)
        dst_id = _resolve_lit_ref(dst_ref, literature, lit_by_source_ref, lit_by_title)
        if not src_id or not dst_id:
            batch.log(
                f"Skipping unresolved literature link {src_ref!r} -[{relation}]-> {dst_ref!r}"
            )
            continue
        if src_id == dst_id:
            batch.log(f"Skipping self-referential literature link on {src_id}")
            continue
        try:
            edge = batch.cli(
                "db_cli",
                "add-lit-edge",
                "--src",
                src_id,
                "--dst",
                dst_id,
                "--relation",
                relation,
                *([f"--rationale={rationale}"] if rationale else []),
            )
            recorded.append(edge)
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            batch.log(f"Could not save literature link {src_id}->{dst_id}: {exc}")
    return recorded
