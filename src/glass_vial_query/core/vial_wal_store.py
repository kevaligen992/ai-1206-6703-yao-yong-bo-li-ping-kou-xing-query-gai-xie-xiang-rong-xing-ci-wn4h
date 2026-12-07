"""SQLite WAL persistence, optimistic locking, atomic JSON export, and config-hash registry."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


class VialQueryError(Exception):
    """Base domain error with structured machine-readable error code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class StaleDictionaryVersionError(VialQueryError):
    """Raised when an optimistic-locked dictionary mutation supplies an outdated version."""


@dataclass(frozen=True)
class StorageHealthStatus:
    db_path: str
    storage_mode: str
    wal_enabled: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class AtomicExportReceipt:
    requested_path: str
    written_path: str | None
    storage_mode: str
    bytes_written: int
    checksum_sha256: str
    warnings: tuple[str, ...] = ()
    fallback_payload: str | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_config_hash(payload: Any) -> str:
    """Produce a deterministic SHA-256 digest over canonicalized JSON rules."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def project_root_dir() -> Path:
    return Path(__file__).resolve().parents[3]


def default_config_dir() -> Path:
    env_dir = os.environ.get("GVQ_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return project_root_dir() / "configs"


def default_db_path() -> Path:
    env_path = os.environ.get("GVQ_DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return Path(tempfile.gettempdir()) / "glass_vial_query" / "vial_compat.sqlite3"


def default_export_dir() -> Path:
    env_dir = os.environ.get("GVQ_EXPORT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(tempfile.gettempdir()) / "glass_vial_query" / "exports"


def load_json_config(filename: str, config_dir: Path | None = None) -> dict[str, Any]:
    base = config_dir or default_config_dir()
    target = base / filename
    raw_bytes = target.read_bytes()
    text = raw_bytes.decode("utf-8-sig")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise VialQueryError("ERR_INVALID_CONFIG", f"Config {filename} must be a JSON object")
    return data


@dataclass
class CacheInvalidationRegistry:
    """Tracks active dictionary config_hash and broadcasts invalidations to downstream caches."""

    active_version: int = 0
    active_config_hash: str = ""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _subscribers: dict[str, Callable[[str, int], None]] = field(default_factory=dict, repr=False)
    _epoch_by_module: dict[str, str] = field(default_factory=dict, repr=False)
    _invalidation_log: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def register(self, module_name: str, callback: Callable[[str, int], None]) -> None:
        with self._lock:
            self._subscribers[module_name] = callback
            if self.active_config_hash:
                self._epoch_by_module[module_name] = self.active_config_hash

    def notify(self, config_hash: str, version: int, reason: str = "publish") -> list[str]:
        with self._lock:
            self.active_config_hash = config_hash
            self.active_version = version
            notified: list[str] = []
            for module_name, callback in sorted(self._subscribers.items()):
                callback(config_hash, version)
                self._epoch_by_module[module_name] = config_hash
                notified.append(module_name)
            self._invalidation_log.append(
                {
                    "timestamp": utc_now_iso(),
                    "reason": reason,
                    "version": version,
                    "config_hash": config_hash,
                    "notified_modules": notified,
                }
            )
            if len(self._invalidation_log) > 64:
                self._invalidation_log = self._invalidation_log[-64:]
            return notified

    def is_fresh(self, module_name: str, candidate_hash: str) -> bool:
        with self._lock:
            if not self.active_config_hash:
                return True
            return candidate_hash == self.active_config_hash

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_version": self.active_version,
                "active_config_hash": self.active_config_hash,
                "module_epochs": dict(self._epoch_by_module),
                "recent_events": list(self._invalidation_log[-10:]),
            }


def atomic_write_json(target_path: Path | str, payload: Any) -> AtomicExportReceipt:
    """Atomically persist JSON using NamedTemporaryFile + fsync + os.replace with read-only fallback."""
    dest = Path(target_path)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    encoded = serialized.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()

    tmp_name: str | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=f".{dest.stem}_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
        return AtomicExportReceipt(
            requested_path=str(dest),
            written_path=str(dest),
            storage_mode="atomic_disk",
            bytes_written=len(encoded),
            checksum_sha256=digest,
            warnings=(),
        )
    except OSError as exc:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return AtomicExportReceipt(
            requested_path=str(dest),
            written_path=None,
            storage_mode="degraded_memory_fallback",
            bytes_written=len(encoded),
            checksum_sha256=digest,
            warnings=(f"WARN_READONLY_STORAGE_FALLBACK:{type(exc).__name__}",),
            fallback_payload=serialized,
        )


class VialWalDatabase:
    """SQLite WAL connection wrapper with BEGIN IMMEDIATE optimistic locking and fallback."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        resolved = Path(db_path) if db_path is not None else default_db_path()
        self.requested_path = str(resolved)
        self._lock = threading.RLock()
        self._warnings: list[str] = []
        self._storage_mode = "sqlite_wal"
        self._wal_enabled = False
        self._conn = self._open_connection(resolved)
        self._init_schema()

    def _open_connection(self, target: Path) -> sqlite3.Connection:
        if str(target) == ":memory:":
            self._storage_mode = "sqlite_memory"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), timeout=5.0, check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            mode_row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._wal_enabled = bool(mode_row and str(mode_row[0]).lower() == "wal")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self._storage_mode = "degraded_memory_fallback"
            self._warnings.append(f"WARN_READONLY_STORAGE_FALLBACK:{type(exc).__name__}")
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vial_dict_versions (
                    version INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    change_note TEXT NOT NULL,
                    rules_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vial_dict_state (
                    state_key TEXT PRIMARY KEY,
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vial_rewrite_traces (
                    trace_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    dict_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    is_ood INTEGER NOT NULL,
                    delamination_blocked INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS material_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    procurement_no TEXT NOT NULL,
                    grade_alias TEXT NOT NULL,
                    canonical_id TEXT NOT NULL,
                    hydrolytic_class INTEGER NOT NULL,
                    authority_tier INTEGER NOT NULL,
                    doc_ref TEXT NOT NULL,
                    applicable_specs_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    withdrawn_at TEXT,
                    withdrawal_reason TEXT
                );
                """
            )
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_material_evidence_idem
                ON material_evidence(procurement_no, idempotency_key)
                WHERE idempotency_key <> '';
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS procurement_ledger_state (
                    procurement_no TEXT PRIMARY KEY,
                    current_generation INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spec_recommendations (
                    recommendation_id TEXT PRIMARY KEY,
                    procurement_no TEXT NOT NULL,
                    spec_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    canonical_id TEXT,
                    hydrolytic_class INTEGER,
                    basis_evidence_ids_json TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    compat_decision_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    invalidated_at TEXT,
                    invalidation_reason TEXT
                );
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_spec_reco_proc_spec
                ON spec_recommendations(procurement_no, spec_key, status);
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger_events (
                    event_id TEXT PRIMARY KEY,
                    procurement_no TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    related_evidence_id TEXT,
                    related_recommendation_id TEXT,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS ix_ledger_events_proc
                ON ledger_events(procurement_no);
                """
            )

    def status(self) -> StorageHealthStatus:
        with self._lock:
            return StorageHealthStatus(
                db_path=self.requested_path,
                storage_mode=self._storage_mode,
                wal_enabled=self._wal_enabled,
                warnings=tuple(self._warnings),
            )

    def execute_immediate(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                result = fn(self._conn)
                self._conn.execute("COMMIT;")
                return result
            except Exception:
                try:
                    self._conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
