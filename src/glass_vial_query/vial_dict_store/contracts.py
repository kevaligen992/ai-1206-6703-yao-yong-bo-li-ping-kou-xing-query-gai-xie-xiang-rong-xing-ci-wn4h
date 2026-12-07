"""Data contracts for optimistic-locked dictionary publishing, rollback, and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DictionaryPublishRequest:
    """Payload to hot-publish a new compatibility dictionary version."""

    expected_version: int
    operator: str
    change_note: str
    ph_rules: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra_synonyms: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DictionaryPublishRequest:
        if "expected_version" not in raw:
            raise ValueError("expected_version is required")
        return cls(
            expected_version=int(raw["expected_version"]),
            operator=str(raw.get("operator", "api_operator")),
            change_note=str(raw.get("change_note", "Hot dictionary publish")),
            ph_rules=dict(raw.get("ph_rules", {})),
            extra_synonyms=tuple(raw.get("extra_synonyms", [])),
        )


@dataclass(frozen=True)
class DictionaryRollbackRequest:
    """Payload to roll back active dictionary rules to a previous recorded version."""

    target_version: int
    expected_version: int
    operator: str = "rollback_operator"
    reason: str = "Compatibility rollback"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DictionaryRollbackRequest:
        if "target_version" not in raw or "expected_version" not in raw:
            raise ValueError("target_version and expected_version are required")
        return cls(
            target_version=int(raw["target_version"]),
            expected_version=int(raw["expected_version"]),
            operator=str(raw.get("operator", "rollback_operator")),
            reason=str(raw.get("reason", "Compatibility rollback")),
        )


@dataclass(frozen=True)
class DictionarySnapshot:
    """Immutable snapshot of a persisted compatibility dictionary version."""

    version: int
    config_hash: str
    operator: str
    change_note: str
    rules_payload: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "config_hash": self.config_hash,
            "operator": self.operator,
            "change_note": self.change_note,
            "rules_payload": self.rules_payload,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PropagationReceipt:
    """Confirmation of dictionary commit and downstream config_hash invalidation."""

    action: str
    active_version: int
    active_config_hash: str
    previous_version: int
    invalidated_modules: tuple[str, ...]
    snapshot: DictionarySnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "active_version": self.active_version,
            "active_config_hash": self.active_config_hash,
            "previous_version": self.previous_version,
            "invalidated_modules": list(self.invalidated_modules),
            "snapshot": self.snapshot.to_dict(),
        }
