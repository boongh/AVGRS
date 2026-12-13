"""Schemas and common evidence constraints for all backends."""

from typing import Any

Record = dict[str, Any]
Finding = tuple[str, str, str, str | None]
Link = tuple[str, str, str, str | None]
SynthesisResult = tuple[str, str, Record | None, str | None]

LIT_CATEGORIES = ("KNOWN_BASELINE", "KNOWN_DEAD_END", "RELATED_PRIOR_ART")
LIT_RELATIONS = ("EXTENDS", "CITES", "CONTRADICTS", "COMPLEMENTS")
LITERATURE_LINK_SCHEMA = {
    "type": "object",
    "properties": {
        "src": {"type": "string"},
        "dst": {"type": "string"},
        "relation": {
            "type": "string",
            "enum": list(LIT_RELATIONS),
        },
        "rationale": {"type": ["string", "null"]},
    },
    "required": ["src", "dst", "relation", "rationale"],
}
RESEARCH_LITERATURE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "category": {
            "type": "string",
            "enum": list(LIT_CATEGORIES),
        },
        "summary": {"type": "string"},
        "source_ref": {"type": ["string", "null"]},
    },
    "required": ["title", "category", "summary", "source_ref"],
}
PROPOSAL_PROPERTIES = {
    "title": {"type": "string"},
    "hypothesis": {"type": "string"},
    "hypothesis_markdown": {"type": "string"},
    "parent_exp_id": {"type": ["string", "null"]},
    "secondary_parent_exp_id": {"type": ["string", "null"]},
    "relation": {
        "type": "string",
        "enum": ["EXTENDS", "PIVOTS_FROM", "CONTRADICTS", "COMBINES"],
    },
    "rationale": {"type": "string"},
    "lit_ids": {"type": "array", "items": {"type": "string"}},
    "new_literature": {"type": "array", "items": RESEARCH_LITERATURE_SCHEMA},
    "literature_links": {"type": "array", "items": LITERATURE_LINK_SCHEMA},
    "mechanism_tags": {"type": "array", "items": {"type": "string"}},
}
PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": PROPOSAL_PROPERTIES,
    "required": [
        key
        for key in PROPOSAL_PROPERTIES
        if key not in {"parent_exp_id", "secondary_parent_exp_id"}
    ],
}
VERIFY_SCHEMA = {
    "type": "object",
    "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["approved", "reason"],
}
LITERATURE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "category": {
            "type": "string",
            "enum": list(LIT_CATEGORIES),
        },
        "summary": {"type": "string"},
    },
    "required": ["title", "category", "summary"],
}
SYNTH_SCHEMA = {
    "type": "object",
    "properties": {
        "writeup_markdown": {"type": "string"},
        "literature": {"type": "array", "items": LITERATURE_SCHEMA},
        "literature_links": {"type": "array", "items": LITERATURE_LINK_SCHEMA},
    },
    "required": ["writeup_markdown", "literature", "literature_links"],
}
EVIDENCE_GUIDANCE = (
    "A past benchmark loader skipped src/__init__.py. Treat historical writeups, comparisons "
    "and dead-end claims as provisional until checked against current real COMPLETED telemetry. "
    "For experiments with loader_recovery.json, use only corrected results from loader version 2 "
    "or later. Archived runs and pending recovery jobs cannot support recommendations. "
)
IMPORT_GUIDANCE = (
    "The benchmark imports src as a package, including src/__init__.py. Follow inherited "
    "registrations and verify that src.candidate.CandidateLearner resolves to the intended "
    "implementation after package initialization. Prefer explicit exports in candidate.py "
    "and avoid adding monkey patches in __init__.py."
)
# Researcher lineage context keeps only the best and worst N scored neighbors so
# heavily-branched seeds don't inflate the uncached prompt.
INITIAL_CONTEXT_TOP_K = 3


def evidence_failure(reason: str) -> bool:
    """Identify size or read failures that make evidence unsuitable for synthesis."""
    return any(code in reason for code in ("_SIZE_EXCEEDED", "ARTIFACT_READ_FAILED"))
