"""Contracts for closure synonym DAG planning, BIO transition masks, and delamination tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


LEGAL_BIO_TRANSITIONS: dict[str, frozenset[str]] = {
    "START": frozenset({"O", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX"}),
    "O": frozenset({"O", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX"}),
    "B-VIAL": frozenset({"I-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "I-VIAL": frozenset({"I-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "B-NECK": frozenset({"I-NECK", "B-VIAL", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "I-NECK": frozenset({"I-NECK", "B-VIAL", "B-GLASS", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "B-GLASS": frozenset({"I-GLASS", "B-VIAL", "B-NECK", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "I-GLASS": frozenset({"I-GLASS", "B-VIAL", "B-NECK", "B-STOPPER", "B-CAP", "B-CTX", "O"}),
    "B-STOPPER": frozenset({"I-STOPPER", "B-VIAL", "B-NECK", "B-GLASS", "B-CAP", "B-CTX", "O"}),
    "I-STOPPER": frozenset({"I-STOPPER", "B-VIAL", "B-NECK", "B-GLASS", "B-CAP", "B-CTX", "O"}),
    "B-CAP": frozenset({"I-CAP", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CTX", "O"}),
    "I-CAP": frozenset({"I-CAP", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CTX", "O"}),
    "B-CTX": frozenset({"I-CTX", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "O"}),
    "I-CTX": frozenset({"I-CTX", "B-VIAL", "B-NECK", "B-GLASS", "B-STOPPER", "B-CAP", "O"}),
}


def is_legal_bio_transition(prev_tag: str, next_tag: str) -> bool:
    allowed = LEGAL_BIO_TRANSITIONS.get(prev_tag)
    if allowed is None:
        return False
    return next_tag in allowed


@dataclass(frozen=True)
class ClosureSynonymEdge:
    """Directed synonym expansion rule between vial/closure terms."""

    src: str
    dst: str
    src_hydrolytic_class: int
    dst_hydrolytic_class: int
    weight: float
    slot_tag: str = "B-VIAL"

    @property
    def is_delamination_downgrade(self) -> bool:
        return self.dst_hydrolytic_class > self.src_hydrolytic_class

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "src_hydrolytic_class": self.src_hydrolytic_class,
            "dst_hydrolytic_class": self.dst_hydrolytic_class,
            "weight": round(self.weight, 4),
            "slot_tag": self.slot_tag,
        }


@dataclass(frozen=True)
class CycleBreakReport:
    """Audit record of strongly connected cycles broken via iterative Tarjan SCC."""

    sccs_detected: tuple[tuple[str, ...], ...]
    self_loops_removed: tuple[str, ...]
    broken_edges: tuple[ClosureSynonymEdge, ...]
    is_acyclic_after_break: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sccs_detected": [list(comp) for comp in self.sccs_detected],
            "self_loops_removed": list(self.self_loops_removed),
            "broken_edges": [edge.to_dict() for edge in self.broken_edges],
            "is_acyclic_after_break": self.is_acyclic_after_break,
        }


@dataclass(frozen=True)
class DelaminationBlockTicket:
    """Blocked substitution ticket emitted when dst_hydrolytic_class > src_hydrolytic_class."""

    ticket_code: str
    src_term: str
    dst_term: str
    src_hydrolytic_class: int
    dst_hydrolytic_class: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_code": self.ticket_code,
            "src_term": self.src_term,
            "dst_term": self.dst_term,
            "src_hydrolytic_class": self.src_hydrolytic_class,
            "dst_hydrolytic_class": self.dst_hydrolytic_class,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RewriteBranch:
    """Single length-normalized rewrite path produced by bounded beam search."""

    path_terms: tuple[str, ...]
    bio_tags: tuple[str, ...]
    raw_score: float
    normalized_score: float
    effective_hydrolytic_class: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path_terms": list(self.path_terms),
            "bio_tags": list(self.bio_tags),
            "raw_score": round(self.raw_score, 6),
            "normalized_score": round(self.normalized_score, 6),
            "effective_hydrolytic_class": self.effective_hydrolytic_class,
        }


@dataclass(frozen=True)
class RewriteTreePlan:
    """Complete closure rewrite tree, broken-cycle audit, and delamination block tickets."""

    config_hash: str
    seed_terms: tuple[str, ...]
    branches: tuple[RewriteBranch, ...]
    blocked_tickets: tuple[DelaminationBlockTicket, ...]
    cycle_report: CycleBreakReport
    cache_hit: bool = False
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "seed_terms": list(self.seed_terms),
            "branches": [branch.to_dict() for branch in self.branches],
            "blocked_tickets": [t.to_dict() for t in self.blocked_tickets],
            "cycle_report": self.cycle_report.to_dict(),
            "cache_hit": self.cache_hit,
            "diagnostics": list(self.diagnostics),
        }
