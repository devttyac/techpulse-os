"""Versioned local state and TP28 transactional operation primitives.

This module does not store credentials. Callers must validate evidence and
protect secrets before using later integrations.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from src.operations import OperationEvent, OperationPolicy, membership_digest


_SCHEMA_VERSION = 6
_APPLICATION_ID = 0x54504F53
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TABLES = frozenset({
    "artifacts", "episodes", "episode_artifacts", "coverage",
    "control_revisions", "operation_journal",
})
_TABLES_V2 = _TABLES | frozenset({"operation_events", "effect_intents", "diagnostic_events"})
_TABLES_V3 = _TABLES_V2 | frozenset({"schedule_revisions", "schedule_slots", "run_claims"})
_TABLES_V4 = _TABLES_V3 | frozenset({"lifecycle_episode_status", "lifecycle_leases", "lifecycle_tombstones"})
_TABLES_V5 = _TABLES_V4 | frozenset({"provider_credentials"})
_TABLES_V6 = _TABLES_V5 | frozenset({"chat_attempts", "chat_events"})
_CHAT_STATES = ("running", "complete", "failed", "cancelled", "timeout", "interrupted")
_CHAT_STAGES = ("request_saved", "evidence_loaded", "provider_started", "provider_summary",
                "provider_finished", "validation_started", "terminal")
_CHAT_STATUSES = ("ok", "failed", "complete", "cancelled", "timeout", "interrupted")
_CHAT_KINDS = ("application_event", "provider_summary")
_CHAT_MAX_SUMMARY_CHARS = 2000
_CHAT_MAX_QUESTION_CHARS = 20000
_CHAT_REASON = re.compile(r"[A-Za-z0-9_:.;,=/ -]{0,200}\Z")
_CHAT_SECRET = re.compile(
    r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"
    r"|(?<![A-Za-z0-9])sk-[0-9A-Za-z_-]{16,}"
    r"|(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]{16,}"
)
_EXPECTED_COLUMNS = {
    "artifacts": ("artifact_id", "kind", "content_sha256", "byte_length", "metadata_json"),
    "episodes": ("episode_id", "metadata_json"),
    "episode_artifacts": ("episode_id", "artifact_id", "position"),
    "coverage": ("coverage_key", "episode_id"),
    "control_revisions": ("namespace", "control_key", "revision", "value"),
    "operation_journal": ("operation_id", "kind", "status", "metadata_json"),
    "operation_events": ("event_id", "operation_id", "kind", "phase", "component",
                         "observed_at", "fields_json", "context_json"),
    "effect_intents": ("operation_id", "kind", "status", "effect_status", "intent_event_id", "resolution_event_id"),
    "diagnostic_events": ("sequence", "event_id", "observed_at", "event_json", "byte_length"),
    "schedule_revisions": ("revision", "cron", "timezone_id", "rule_bytes", "rule_sha256",
                           "rule_provider", "effective_from_utc", "cursor_utc", "history_known"),
    "schedule_slots": ("schedule_revision", "nominal_local", "resolved_utc", "disposition",
                       "status", "run_id"),
    "run_claims": ("run_id", "nonce", "boot_id", "process_id", "process_start",
                   "context_json", "status", "claimed_utc", "finished_utc"),
    "lifecycle_episode_status": ("episode_id", "status"),
    "lifecycle_leases": ("lease_id", "artifact_id", "acquired_at"),
    "lifecycle_tombstones": ("operation_id", "episode_id", "artifact_id", "content_sha256",
                             "byte_length", "file_device", "file_inode", "file_mtime_ns",
                             "safe_path_digest", "prior_reference_count", "prior_lease_count",
                             "intended_effect"),
    "provider_credentials": ("provider", "source", "credential_revision",
                             "key_version", "envelope_json", "updated_at_utc"),
    "chat_attempts": ("attempt_id", "request_id", "attempt_number", "episode_id",
                      "client_idempotency_key", "request_digest", "question",
                      "settings_revision", "registry_revision", "credential_revision",
                      "state", "generation", "terminal_reason", "created_at_utc",
                      "terminal_at_utc", "answer_json", "answer_digest", "finish_reason",
                      "actual_provider", "actual_model", "usage_json", "actual_cost_usd"),
    "chat_events": ("attempt_id", "sequence", "kind", "stage", "status", "reason",
                    "observed_at_utc", "text"),
}


class StoreIntegrityError(RuntimeError):
    """The retained store is missing, incompatible, or not trustworthy."""


class ChatStateConflict(ValueError):
    """A chat attempt or event write contradicts retained chat state."""


def _json_object(value):
    if not isinstance(value, dict):
        raise ValueError("metadata must be an object")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _read_json_object(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise StoreIntegrityError("invalid retained metadata") from exc
    if not isinstance(value, dict):
        raise StoreIntegrityError("invalid retained metadata")
    return value


def _id(value):
    if not isinstance(value, str) or not value or len(value) > 256 or "\x00" in value:
        raise ValueError("invalid identifier")
    return value


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class StateStore:
    """Single-process SQLite index with immutable same-volume object files.

    Rollback journaling and FULL sync are used until TP49 qualifies WAL for a
    particular local filesystem. A returned write has flushed its object and
    database transaction; later deployment must still verify volume behavior.
    """

    def __init__(self, root, connection):
        self.root = Path(root)
        self._db = connection

    @classmethod
    def create(cls, root):
        """Initialize only an explicitly requested empty local retained root."""
        root = Path(root)
        if root.is_symlink() or (root.exists() and (not root.is_dir() or any(root.iterdir()))):
            raise StoreIntegrityError("retained root is not empty")
        root.mkdir(parents=True, exist_ok=True)
        (root / "objects").mkdir()
        (root / "staging").mkdir()
        db_path = root / "state.sqlite3"
        descriptor = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(descriptor)
        _sync_directory(root)
        try:
            db = cls._connect(db_path)
            schema = (Path(__file__).parent / "storage" / "schema_v1.sql").read_text(encoding="utf-8")
            db.executescript(schema)
            schema_v2 = (Path(__file__).parent / "storage" / "schema_v2.sql").read_text(encoding="utf-8")
            db.executescript(schema_v2)
            schema_v3 = (Path(__file__).parent / "storage" / "schema_v3.sql").read_text(encoding="utf-8")
            db.executescript(schema_v3)
            schema_v4 = (Path(__file__).parent / "storage" / "schema_v4.sql").read_text(encoding="utf-8")
            db.executescript(schema_v4)
            schema_v5 = (Path(__file__).parent / "storage" / "schema_v5.sql").read_text(encoding="utf-8")
            db.executescript(schema_v5)
            schema_v6 = (Path(__file__).parent / "storage" / "schema_v6.sql").read_text(encoding="utf-8")
            db.executescript(schema_v6)
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            db.commit()
            store = cls(root, db)
            store._verify()
            return store
        except (OSError, sqlite3.Error) as exc:
            raise StoreIntegrityError("failed to initialize retained store") from exc

    @classmethod
    def open(cls, root):
        """Open only a known, valid store. Never create state on this path."""
        root = Path(root)
        db_path = root / "state.sqlite3"
        if (root.is_symlink() or not root.is_dir() or not db_path.is_file()
                or db_path.is_symlink() or not (root / "objects").is_dir()
                or (root / "objects").is_symlink()
                or not (root / "staging").is_dir()
                or (root / "staging").is_symlink()):
            raise StoreIntegrityError("retained store is missing or incomplete")
        try:
            db = cls._connect(db_path)
            store = cls(root, db)
            store._verify()
            if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                store._migrate_v1()
                store._verify()
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                store._migrate_v2()
                store._verify()
            if db.execute("PRAGMA user_version").fetchone()[0] == 3:
                store._migrate_v3()
                store._verify()
            if db.execute("PRAGMA user_version").fetchone()[0] == 4:
                store._migrate_v4()
                store._verify()
            if db.execute("PRAGMA user_version").fetchone()[0] == 5:
                store._migrate_v5()
                store._verify()
            return store
        except sqlite3.Error as exc:
            raise StoreIntegrityError("retained database is unreadable") from exc

    @staticmethod
    def _connect(path):
        db = sqlite3.connect(f"file:{quote(str(path), safe='/')}?mode=rw", uri=True, timeout=5)
        db.execute("PRAGMA foreign_keys = ON")
        mode = db.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if mode.lower() != "delete":
            db.close()
            raise StoreIntegrityError("rollback journal unavailable")
        db.execute("PRAGMA synchronous = FULL")
        return db

    def _verify(self):
        try:
            if self._db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise StoreIntegrityError("retained database failed integrity check")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            app_id = self._db.execute("PRAGMA application_id").fetchone()[0]
            tables = {row[0] for row in self._db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            expected = (_TABLES if version == 1 else _TABLES_V2 if version == 2 else
                        _TABLES_V3 if version == 3 else _TABLES_V4 if version == 4 else
                        _TABLES_V5 if version == 5 else _TABLES_V6 if version == 6 else None)
            if expected is None or app_id != _APPLICATION_ID or not expected <= tables:
                raise StoreIntegrityError("retained schema is missing or incompatible")
            for table in expected:
                columns = tuple(row[1] for row in self._db.execute(f"PRAGMA table_info({table})"))
                if columns != _EXPECTED_COLUMNS[table]:
                    raise StoreIntegrityError("retained schema shape is incompatible")
            if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise StoreIntegrityError("retained database has broken references")
            if version >= 2:
                self._verify_effects()
            if version >= 3:
                self._verify_schedule()
            if version >= 4:
                self._verify_lifecycle()
            if version >= 5:
                self._verify_provider_credentials()
            if version >= 6:
                self._verify_chat()
        except sqlite3.Error as exc:
            raise StoreIntegrityError("retained database failed integrity check") from exc

    def _verify_effects(self):
        rows = self._db.execute(
            "SELECT e.operation_id, e.kind, e.status, e.effect_status, "
            "i.operation_id, i.kind, i.phase, i.fields_json, "
            "r.operation_id, r.kind, r.phase, r.fields_json "
            "FROM effect_intents e "
            "LEFT JOIN operation_events i ON i.event_id = e.intent_event_id "
            "LEFT JOIN operation_events r ON r.event_id = e.resolution_event_id"
        )
        for (operation_id, kind, status, effect_status, intent_op, intent_kind,
             intent_phase, intent_fields, result_op, result_kind, result_phase,
             result_fields) in rows:
            if (intent_op != operation_id or intent_kind != kind or intent_phase != "intent"
                    or kind not in ("deletion", "restoration")):
                raise StoreIntegrityError("effect intent has invalid required record")
            identity_key = "artifact_id" if kind == "deletion" else "episode_id"
            original = _read_json_object(intent_fields)
            if not original.get(identity_key):
                raise StoreIntegrityError("effect intent lacks retained identity")
            if status == "resolved" and result_op is None:
                raise StoreIntegrityError("resolved effect lacks durable result")
            if ((status == "pending" and effect_status not in ("unknown", "ambiguous"))
                    or (status == "resolved" and effect_status not in (
                        "verified_removed", "verified_present", "failed",
                        "observed_absent", "observed_present"))):
                raise StoreIntegrityError("effect status contradicts resolution state")
            if result_op is not None:
                if (result_op != operation_id or result_kind != kind
                        or result_phase not in ("result", "reconciliation")):
                    raise StoreIntegrityError("effect result record does not match intent")
                if ((result_phase == "result" and effect_status not in (
                        "verified_removed", "verified_present", "unknown", "failed"))
                        or (result_phase == "reconciliation" and effect_status not in (
                            "observed_absent", "observed_present", "ambiguous"))):
                    raise StoreIntegrityError("effect phase contradicts observed status")
                result = _read_json_object(result_fields)
                if (result.get(identity_key) != original[identity_key]
                        or result.get("outcome") != effect_status):
                    raise StoreIntegrityError("effect result contradicts retained state")
            elif effect_status != "unknown":
                raise StoreIntegrityError("effect status has no durable observation")

    def _migrate_v1(self):
        """Add v2 tables atomically without rewriting historical v1 records."""
        schema = (Path(__file__).parent / "storage" / "schema_v2.sql").read_text(encoding="utf-8")
        try:
            self._db.executescript("BEGIN IMMEDIATE;\n" + schema +
                                   "\nPRAGMA user_version = 2;\nCOMMIT;")
        except sqlite3.Error as exc:
            self._db.rollback()
            raise StoreIntegrityError("retained migration failed") from exc

    def _migrate_v2(self):
        """Add scheduling state atomically without changing v1/v2 records."""
        schema = (Path(__file__).parent / "storage" / "schema_v3.sql").read_text(encoding="utf-8")
        try:
            self._db.executescript("BEGIN IMMEDIATE;\n" + schema +
                                   "\nPRAGMA user_version = 3;\nCOMMIT;")
        except sqlite3.Error as exc:
            self._db.rollback()
            raise StoreIntegrityError("retained schedule migration failed") from exc

    def _migrate_v3(self):
        schema = (Path(__file__).parent / "storage" / "schema_v4.sql").read_text(encoding="utf-8")
        try:
            self._db.executescript("BEGIN IMMEDIATE;\n" + schema +
                                   "\nPRAGMA user_version = 4;\nCOMMIT;")
        except sqlite3.Error as exc:
            self._db.rollback()
            raise StoreIntegrityError("retained lifecycle migration failed") from exc

    def _migrate_v4(self):
        """Add provider_credentials table atomically without changing v1-v4 records."""
        schema = (Path(__file__).parent / "storage" / "schema_v5.sql").read_text(encoding="utf-8")
        try:
            exists = self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'provider_credentials'"
            ).fetchone() is not None
            if exists:
                columns = tuple(
                    row[1] for row in self._db.execute("PRAGMA table_info(provider_credentials)")
                )
                if columns != _EXPECTED_COLUMNS["provider_credentials"]:
                    raise StoreIntegrityError("retained provider credentials table is incompatible")
                self._verify_provider_credentials()
                self._db.executescript("BEGIN IMMEDIATE;\nPRAGMA user_version = 5;\nCOMMIT;")
            else:
                self._db.executescript("BEGIN IMMEDIATE;\n" + schema +
                                       "\nPRAGMA user_version = 5;\nCOMMIT;")
        except sqlite3.Error as exc:
            self._db.rollback()
            raise StoreIntegrityError("retained provider credentials migration failed") from exc

    def _migrate_v5(self):
        """Add chat attempt and event tables atomically without changing v1-v5 records."""
        schema = (Path(__file__).parent / "storage" / "schema_v6.sql").read_text(encoding="utf-8")
        try:
            present = {
                name for (name,) in self._db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('chat_attempts', 'chat_events')")
            }
            if present:
                # Mirrors the v4 step: tables already created by a later release are accepted
                # only when both exist with the exact expected shape and verify cleanly.
                if present != {"chat_attempts", "chat_events"}:
                    raise StoreIntegrityError("retained chat tables are incomplete or obstructed")
                for table in ("chat_attempts", "chat_events"):
                    columns = tuple(row[1] for row in self._db.execute(f"PRAGMA table_info({table})"))
                    if columns != _EXPECTED_COLUMNS[table]:
                        raise StoreIntegrityError("retained chat table is incompatible")
                self._verify_chat()
                self._db.executescript(
                    "BEGIN IMMEDIATE;\n"
                    "CREATE UNIQUE INDEX IF NOT EXISTS chat_attempts_one_running_per_request "
                    "ON chat_attempts (request_id) WHERE state = 'running';\n"
                    "PRAGMA user_version = 6;\nCOMMIT;")
            else:
                self._db.executescript("BEGIN IMMEDIATE;\n" + schema +
                                       "\nPRAGMA user_version = 6;\nCOMMIT;")
        except sqlite3.Error as exc:
            self._db.rollback()
            raise StoreIntegrityError("retained chat migration failed") from exc

    def schema_version(self):
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _verify_schedule(self):
        import hashlib
        for revision, data, digest in self._db.execute(
                "SELECT revision, rule_bytes, rule_sha256 FROM schedule_revisions"):
            if (type(revision) is not int or revision < 1 or not isinstance(data, bytes)
                    or not data.startswith(b"TZif") or hashlib.sha256(data).hexdigest() != digest):
                raise StoreIntegrityError("retained timezone rules are invalid")
        for raw in self._db.execute("SELECT context_json FROM run_claims"):
            _read_json_object(raw[0])

    def _verify_lifecycle(self):
        for op, episode_id, artifact_id, digest, size, device, inode, mtime, path_digest, refs, leases, effect in self._db.execute(
            "SELECT operation_id, episode_id, artifact_id, content_sha256, byte_length, "
            "file_device, file_inode, file_mtime_ns, safe_path_digest, "
            "prior_reference_count, prior_lease_count, intended_effect FROM lifecycle_tombstones"):
            row = self._db.execute(
                "SELECT e.status, i.fields_json FROM effect_intents e JOIN operation_events i "
                "ON i.event_id=e.intent_event_id WHERE e.operation_id=? AND e.kind='deletion'", (op,)).fetchone()
            fields = _read_json_object(row[1]) if row else {}
            expected_path = hashlib.sha256(f"objects/{digest}".encode()).hexdigest()
            if (row is None or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                    or not isinstance(path_digest, str) or path_digest != expected_path
                    or not all(type(value) is int and value >= 0 for value in
                               (size, device, inode, mtime, refs, leases))
                    or effect != "unlink_owned_main_audio" or refs != 1 or leases != 0
                    or any(fields.get(key) != value for key, value in {
                        "artifact_id": artifact_id, "episode_id": episode_id,
                        "evidence_digest": digest, "byte_count": size,
                        "file_device": device, "file_inode": inode,
                        "file_mtime_ns": mtime, "safe_path_digest": path_digest,
                        "prior_reference_count": refs, "prior_lease_count": leases,
                        "intended_effect": effect}.items())):
                raise StoreIntegrityError("lifecycle tombstone binding is invalid")

    def _verify_provider_credentials(self):
        for provider, source, revision, key_version, envelope_json, updated_at in self._db.execute(
            "SELECT provider, source, credential_revision, key_version, envelope_json, updated_at_utc "
            "FROM provider_credentials"
        ):
            if (provider not in ("gemini", "openrouter")
                    or source not in ("managed", "environment", "disabled")
                    or type(revision) is not int or revision < 1
                    or not isinstance(updated_at, str)):
                raise StoreIntegrityError("provider credential row is invalid")
            try:
                instant = datetime.fromisoformat(updated_at)
            except ValueError as exc:
                raise StoreIntegrityError("provider credential timestamp is invalid") from exc
            if instant.utcoffset() is None:
                raise StoreIntegrityError("provider credential timestamp lacks offset")
            if source == "managed":
                if (not isinstance(key_version, str) or not key_version
                        or not isinstance(envelope_json, str) or not envelope_json):
                    raise StoreIntegrityError("managed provider credential lacks envelope metadata")
            elif key_version is not None or envelope_json is not None:
                raise StoreIntegrityError("non-managed provider credential retains envelope data")

    @staticmethod
    def provider_credential_digest(provider, source, credential_revision, key_version, envelope_json):
        envelope_sha = (
            hashlib.sha256(envelope_json.encode("utf-8")).hexdigest()
            if envelope_json is not None else None
        )
        payload = {
            "credential_revision": credential_revision,
            "envelope_sha256": envelope_sha,
            "key_version": key_version,
            "provider": provider,
            "source": source,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def provider_rotation_digest(records):
        items = [
            {
                "credential_revision": item["new_revision"],
                "envelope_sha256": hashlib.sha256(item["envelope_json"].encode("utf-8")).hexdigest(),
                "key_version": item["key_version"],
                "provider": item["provider"],
                "source": "managed",
            }
            for item in sorted(records, key=lambda rec: rec["provider"])
        ]
        return hashlib.sha256(
            json.dumps(items, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()

    def read_provider_credentials(self):
        if self.schema_version() < 5:
            return {}
        rows = self._db.execute(
            "SELECT provider, source, credential_revision, key_version, envelope_json, updated_at_utc "
            "FROM provider_credentials ORDER BY provider"
        )
        return {
            provider: {
                "provider": provider,
                "source": source,
                "credential_revision": revision,
                "key_version": key_version,
                "envelope_json": envelope_json,
                "updated_at_utc": updated_at,
            }
            for provider, source, revision, key_version, envelope_json, updated_at in rows
        }

    def write_provider_credential_audited(
        self,
        provider,
        source,
        expected_revision,
        *,
        key_version=None,
        envelope_json=None,
        event,
    ):
        """Atomically persist one provider credential source/envelope revision with required audit."""
        self._require_event(event, "settings", "result")
        if provider not in ("gemini", "openrouter"):
            raise ValueError("unsupported provider")
        if source not in ("managed", "environment", "disabled"):
            raise ValueError("unsupported provider credential source")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("invalid provider credential revision")
        if source == "managed":
            if (not isinstance(key_version, str) or not key_version
                    or not isinstance(envelope_json, str) or not envelope_json):
                raise ValueError("managed provider credential requires key_version and envelope_json")
        elif key_version is not None or envelope_json is not None:
            raise ValueError("non-managed provider credential cannot carry envelope_json or key_version")
        if event.fields.get("control_key") != "provider_source":
            raise ValueError("provider credential audit requires control_key provider_source")
        allowed_outcomes = ("disabled", "committed") if source == "disabled" else ("committed",)
        with self._transaction():
            row = self._db.execute(
                "SELECT credential_revision FROM provider_credentials WHERE provider = ?",
                (provider,),
            ).fetchone()
            actual = row[0] if row else 0
            if actual != expected_revision:
                raise ValueError("stale provider credential revision")
            new_revision = actual + 1
            expected_digest = self.provider_credential_digest(
                provider, source, new_revision, key_version, envelope_json
            )
            if (event.fields.get("outcome") not in allowed_outcomes
                    or event.fields.get("control_revision") != new_revision
                    or event.fields.get("evidence_digest") != expected_digest):
                raise ValueError("provider credential audit contradicts committed state")
            now_utc = datetime.now(timezone.utc).isoformat()
            self._db.execute(
                "INSERT INTO provider_credentials VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET "
                "source = excluded.source, "
                "credential_revision = excluded.credential_revision, "
                "key_version = excluded.key_version, "
                "envelope_json = excluded.envelope_json, "
                "updated_at_utc = excluded.updated_at_utc",
                (provider, source, new_revision, key_version, envelope_json, now_utc),
            )
            self._insert_required_event(event)
            return new_revision

    def rotate_provider_key_envelopes_audited(self, rotated_records, event):
        """Atomically re-encrypt all managed provider envelopes under a new key_version with required audit."""
        self._require_event(event, "settings", "result")
        if event.fields.get("control_key") != "provider_source" or event.fields.get("outcome") != "committed":
            raise ValueError("provider key rotation audit requires committed provider_source event")
        if not isinstance(rotated_records, (list, tuple)) or not rotated_records:
            raise ValueError("rotated_records must be a non-empty sequence")
        by_provider = {}
        for item in rotated_records:
            if not isinstance(item, dict):
                raise ValueError("rotated record must be a dict")
            provider = item.get("provider")
            if provider not in ("gemini", "openrouter") or provider in by_provider:
                raise ValueError("duplicate or invalid provider in rotation batch")
            if (type(item.get("expected_revision")) is not int or item["expected_revision"] < 1
                    or type(item.get("new_revision")) is not int
                    or item["new_revision"] != item["expected_revision"] + 1
                    or not isinstance(item.get("key_version"), str) or not item["key_version"]
                    or not isinstance(item.get("envelope_json"), str) or not item["envelope_json"]):
                raise ValueError("invalid rotated record payload")
            by_provider[provider] = item
        with self._transaction():
            managed_rows = self._db.execute(
                "SELECT provider, credential_revision FROM provider_credentials WHERE source = 'managed' ORDER BY provider"
            ).fetchall()
            if {row[0] for row in managed_rows} != set(by_provider):
                raise ValueError("rotation batch must cover all managed providers atomically")
            for provider, current_rev in managed_rows:
                item = by_provider[provider]
                if current_rev != item["expected_revision"]:
                    raise ValueError("stale provider credential revision during rotation")
            max_rev = max(item["new_revision"] for item in by_provider.values())
            expected_digest = self.provider_rotation_digest(list(by_provider.values()))
            if (event.fields.get("control_revision") != max_rev
                    or event.fields.get("count") != len(by_provider)
                    or event.fields.get("evidence_digest") != expected_digest):
                raise ValueError("provider key rotation audit contradicts committed batch")
            now_utc = datetime.now(timezone.utc).isoformat()
            for provider in sorted(by_provider):
                item = by_provider[provider]
                self._db.execute(
                    "UPDATE provider_credentials SET credential_revision = ?, key_version = ?, "
                    "envelope_json = ?, updated_at_utc = ? WHERE provider = ? AND source = 'managed'",
                    (item["new_revision"], item["key_version"], item["envelope_json"], now_utc, provider),
                )
            self._insert_required_event(event)
            return sorted(by_provider)

    # --- TP20 durable chat attempts and ordered events (schema v6) -------------

    @staticmethod
    def _chat_instant(value):
        if not isinstance(value, str):
            raise ValueError("invalid chat timestamp")
        try:
            instant = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("invalid chat timestamp") from exc
        if instant.utcoffset() is None:
            raise ValueError("chat timestamp lacks offset")
        return value

    @staticmethod
    def _chat_reason(value):
        if (not isinstance(value, str) or not _CHAT_REASON.fullmatch(value)
                or _CHAT_SECRET.search(value)):
            raise ValueError("invalid chat reason")
        return value

    def _require_chat_schema(self):
        if self.schema_version() < 6:
            raise StoreIntegrityError("retained store has no chat state")

    @staticmethod
    def _chat_row(raw):
        return dict(zip(_EXPECTED_COLUMNS["chat_attempts"], raw))

    def _chat_select(self, where="", params=()):
        columns = ", ".join(_EXPECTED_COLUMNS["chat_attempts"])
        return self._db.execute(
            f"SELECT {columns} FROM chat_attempts {where} ORDER BY rowid", params).fetchall()

    def _chat_next_sequence(self, attempt_id):
        return self._db.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM chat_events WHERE attempt_id = ?",
            (attempt_id,)).fetchone()[0]

    def _chat_insert_event(self, attempt_id, sequence, kind, stage, status, reason, observed, text):
        self._db.execute(
            "INSERT INTO chat_events (attempt_id, sequence, kind, stage, status, reason, "
            "observed_at_utc, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (attempt_id, sequence, kind, stage, status, reason, observed, text))

    def begin_chat_attempt(self, record):
        """Persist one running attempt and its first event atomically; replay is deduplicated.

        Returns ``(created, row)``. A replay of the same episode and idempotency key
        returns the stored attempt without writing and never authorizes a second call.
        """
        self._require_chat_schema()
        if not isinstance(record, dict):
            raise ValueError("chat attempt record must be an object")
        values = {
            "attempt_id": _id(record.get("attempt_id")),
            "request_id": _id(record.get("request_id")),
            "episode_id": _id(record.get("episode_id")),
            "client_idempotency_key": _id(record.get("client_idempotency_key")),
            "credential_revision": record.get("credential_revision"),
        }
        digest = record.get("request_digest")
        question = record.get("question")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("invalid chat request digest")
        if (not isinstance(question, str) or not question.strip() or "\x00" in question
                or len(question) > _CHAT_MAX_QUESTION_CHARS or _CHAT_SECRET.search(question)):
            raise ValueError("invalid chat question")
        if not isinstance(values["credential_revision"], str) or len(values["credential_revision"]) > 256:
            raise ValueError("invalid chat credential revision")
        for key in ("attempt_number", "settings_revision", "registry_revision"):
            if type(record.get(key)) is not int or record[key] < (1 if key == "attempt_number" else 0):
                raise ValueError(f"invalid chat {key}")
            values[key] = record[key]
        created = self._chat_instant(record.get("created_at_utc"))
        with self._transaction():
            existing = self._chat_select(
                "WHERE episode_id = ? AND client_idempotency_key = ?",
                (values["episode_id"], values["client_idempotency_key"]))
            if existing:
                row = self._chat_row(existing[0])
                if (row["attempt_id"] != values["attempt_id"] or row["request_digest"] != digest
                        or row["request_id"] != values["request_id"]):
                    raise ChatStateConflict("idempotency_key_conflict")
                return False, row
            if self._db.execute("SELECT 1 FROM chat_attempts WHERE attempt_id = ?",
                                (values["attempt_id"],)).fetchone():
                raise ChatStateConflict("attempt_id_conflict")
            if self._db.execute("SELECT 1 FROM chat_attempts WHERE request_id = ? AND state = 'running'",
                                (values["request_id"],)).fetchone():
                raise ChatStateConflict("attempt_already_running")
            if self._db.execute("SELECT 1 FROM chat_attempts WHERE request_id = ? AND attempt_number = ?",
                                (values["request_id"], values["attempt_number"])).fetchone():
                raise ChatStateConflict("attempt_number_conflict")
            self._db.execute(
                "INSERT INTO chat_attempts (attempt_id, request_id, attempt_number, episode_id, "
                "client_idempotency_key, request_digest, question, settings_revision, "
                "registry_revision, credential_revision, state, generation, created_at_utc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', 1, ?)",
                (values["attempt_id"], values["request_id"], values["attempt_number"],
                 values["episode_id"], values["client_idempotency_key"], digest, question,
                 values["settings_revision"], values["registry_revision"],
                 values["credential_revision"], created))
            self._chat_insert_event(values["attempt_id"], 1, "application_event",
                                    "request_saved", "ok", "", created, None)
            return True, self._chat_row(self._chat_select(
                "WHERE attempt_id = ?", (values["attempt_id"],))[0])

    def append_chat_event(self, attempt_id, expected_generation, sequence, kind, stage, status,
                          reason, text, observed_at_utc):
        """Append one ordered event under a generation compare-and-set.

        Returns ``written``, ``duplicate`` (identical event already stored) or ``late``
        (the attempt is terminal or its generation moved on; nothing is written).
        """
        self._require_chat_schema()
        _id(attempt_id)
        if (type(expected_generation) is not int or expected_generation < 1
                or type(sequence) is not int or sequence < 1):
            raise ValueError("invalid chat event position")
        if (kind not in _CHAT_KINDS or stage not in _CHAT_STAGES or status not in _CHAT_STATUSES
                or stage == "terminal"):
            raise ValueError("invalid chat event vocabulary")
        self._chat_reason(reason)
        observed = self._chat_instant(observed_at_utc)
        if kind == "provider_summary":
            if (stage != "provider_summary" or not isinstance(text, str) or not text.strip()
                    or "\x00" in text or len(text) > _CHAT_MAX_SUMMARY_CHARS
                    or _CHAT_SECRET.search(text)):
                raise ValueError("invalid provider summary text")
        elif stage == "provider_summary" or text is not None:
            raise ValueError("application event cannot carry text")
        with self._transaction():
            row = self._db.execute(
                "SELECT state, generation FROM chat_attempts WHERE attempt_id = ?",
                (attempt_id,)).fetchone()
            if row is None:
                raise ChatStateConflict("unknown_attempt")
            stored = self._db.execute(
                "SELECT kind, stage, status, reason, text FROM chat_events "
                "WHERE attempt_id = ? AND sequence = ?", (attempt_id, sequence)).fetchone()
            if stored is not None and stored == (kind, stage, status, reason, text):
                return "duplicate"
            if row[0] != "running" or row[1] != expected_generation:
                return "late"
            if stored is not None:
                raise ChatStateConflict("event_sequence_conflict")
            if sequence != self._chat_next_sequence(attempt_id):
                raise ChatStateConflict("event_sequence_gap")
            self._chat_insert_event(attempt_id, sequence, kind, stage, status, reason, observed, text)
            return "written"

    def _chat_terminal_locked(self, attempt_id, state, reason, observed, expected_generation,
                              answer_json=None, answer_digest=None, finish_reason=None,
                              actual_provider=None, actual_model=None, usage_json=None,
                              actual_cost_usd=None):
        guard = "state = 'running'"
        params = [state, reason, observed, answer_json, answer_digest, finish_reason,
                  actual_provider, actual_model, usage_json, actual_cost_usd, attempt_id]
        if expected_generation is not None:
            guard += " AND generation = ?"
            params.append(expected_generation)
        cursor = self._db.execute(
            "UPDATE chat_attempts SET state = ?, generation = generation + 1, "
            "terminal_reason = ?, terminal_at_utc = ?, answer_json = ?, answer_digest = ?, "
            "finish_reason = ?, actual_provider = ?, actual_model = ?, usage_json = ?, "
            "actual_cost_usd = ? WHERE attempt_id = ? AND " + guard, params)
        if cursor.rowcount != 1:
            return False
        self._chat_insert_event(attempt_id, self._chat_next_sequence(attempt_id),
                                "application_event", "terminal", state, reason, observed, None)
        return True

    def finish_chat_attempt(self, attempt_id, expected_generation, *, answer_json, answer_digest,
                            finish_reason, actual_provider, actual_model, usage_json,
                            actual_cost_usd, observed_at_utc, reason="validated"):
        """Compare-and-set a running attempt to ``complete`` with its validated result."""
        self._require_chat_schema()
        _id(attempt_id)
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("invalid chat generation")
        self._chat_reason(reason)
        observed = self._chat_instant(observed_at_utc)
        answer = _read_json_object(answer_json) if isinstance(answer_json, str) else None
        if (answer is None or not isinstance(answer_digest, str) or not _DIGEST.fullmatch(answer_digest)
                or answer.get("answer_digest") != answer_digest or answer.get("status") != "validated"
                or answer.get("attempt_id") != attempt_id):
            raise ValueError("chat result does not match its validated answer")
        for value in (finish_reason, actual_provider, actual_model, usage_json, actual_cost_usd):
            if not isinstance(value, str) or not value:
                raise ValueError("complete chat attempt lacks provider result")
        _read_json_object(usage_json)
        with self._transaction():
            row = self._db.execute(
                "SELECT episode_id FROM chat_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise ChatStateConflict("unknown_attempt")
            if answer.get("episode_id") != row[0]:
                raise ChatStateConflict("answer_episode_mismatch")
            return self._chat_terminal_locked(
                attempt_id, "complete", reason, observed, expected_generation,
                answer_json, answer_digest, finish_reason, actual_provider, actual_model,
                usage_json, actual_cost_usd)

    def mark_chat_terminal(self, attempt_id, state, reason, observed_at_utc, *,
                           expected_generation=None, finish_reason=None, actual_provider=None,
                           actual_model=None, usage_json=None, actual_cost_usd=None):
        """Compare-and-set a running attempt to a non-complete terminal state.

        Returns ``False`` without writing when the attempt is no longer running (or its
        generation moved on), so a late writer can never overwrite a newer state.
        """
        self._require_chat_schema()
        _id(attempt_id)
        if state not in _CHAT_STATES or state in ("running", "complete"):
            raise ValueError("invalid chat terminal state")
        if not reason:
            raise ValueError("terminal chat state requires a reason")
        self._chat_reason(reason)
        observed = self._chat_instant(observed_at_utc)
        if expected_generation is not None and (
                type(expected_generation) is not int or expected_generation < 1):
            raise ValueError("invalid chat generation")
        for value in (finish_reason, actual_provider, actual_model, usage_json, actual_cost_usd):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError("invalid observed provider field")
        with self._transaction():
            if self._db.execute("SELECT 1 FROM chat_attempts WHERE attempt_id = ?",
                                (attempt_id,)).fetchone() is None:
                raise ChatStateConflict("unknown_attempt")
            return self._chat_terminal_locked(
                attempt_id, state, reason, observed, expected_generation, None, None,
                finish_reason, actual_provider, actual_model, usage_json, actual_cost_usd)

    def read_chat_attempts(self, *, episode_id=None, request_id=None, attempt_id=None):
        if self.schema_version() < 6:
            return []
        clauses, params = [], []
        for column, value in (("episode_id", episode_id), ("request_id", request_id),
                              ("attempt_id", attempt_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(_id(value))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return [self._chat_row(raw) for raw in self._chat_select(where, params)]

    def read_chat_events(self, attempt_id):
        if self.schema_version() < 6:
            return []
        rows = self._db.execute(
            "SELECT attempt_id, sequence, kind, stage, status, reason, observed_at_utc, text "
            "FROM chat_events WHERE attempt_id = ? ORDER BY sequence", (_id(attempt_id),))
        return [dict(zip(_EXPECTED_COLUMNS["chat_events"], raw)) for raw in rows]

    def reconcile_interrupted_chat_attempts(self, observed_at_utc):
        """Mark every stale running attempt ``interrupted``; no provider call, no retry."""
        self._require_chat_schema()
        observed = self._chat_instant(observed_at_utc)
        interrupted = []
        with self._transaction():
            for (attempt_id,) in self._db.execute(
                    "SELECT attempt_id FROM chat_attempts WHERE state = 'running' ORDER BY rowid"
            ).fetchall():
                if self._chat_terminal_locked(attempt_id, "interrupted", "process_restart",
                                              observed, None):
                    interrupted.append(attempt_id)
        return interrupted

    def _verify_chat(self):
        for raw in self._chat_select():
            row = self._chat_row(raw)
            attempt_id, state, generation = row["attempt_id"], row["state"], row["generation"]
            if (state not in _CHAT_STATES or type(generation) is not int
                    or generation != (1 if state == "running" else 2)):
                raise StoreIntegrityError("chat attempt state or generation is invalid")
            try:
                self._chat_instant(row["created_at_utc"])
                if state != "running":
                    self._chat_instant(row["terminal_at_utc"])
                    self._chat_reason(row["terminal_reason"])
            except ValueError as exc:
                raise StoreIntegrityError("chat attempt timestamp or reason is invalid") from exc
            if state == "complete":
                answer = _read_json_object(row["answer_json"])
                if (answer.get("status") != "validated"
                        or answer.get("answer_digest") != row["answer_digest"]
                        or answer.get("attempt_id") != attempt_id
                        or answer.get("request_id") != row["request_id"]
                        or answer.get("episode_id") != row["episode_id"]):
                    raise StoreIntegrityError("complete chat attempt lacks a verified result")
                _read_json_object(row["usage_json"])
            elif row["answer_json"] is not None or row["answer_digest"] is not None:
                raise StoreIntegrityError("incomplete chat attempt retains an answer")
            events = self._db.execute(
                "SELECT sequence, kind, stage, status, reason, text FROM chat_events "
                "WHERE attempt_id = ? ORDER BY sequence", (attempt_id,)).fetchall()
            if [event[0] for event in events] != list(range(1, len(events) + 1)) or not events:
                raise StoreIntegrityError("chat event sequence is not contiguous")
            if events[0][2] != "request_saved":
                raise StoreIntegrityError("chat events do not start at the saved request")
            terminal = [event for event in events if event[2] == "terminal"]
            if state == "running":
                if terminal:
                    raise StoreIntegrityError("running chat attempt has a terminal event")
            elif (len(terminal) != 1 or events[-1][2] != "terminal"
                  or terminal[0][3] != state or terminal[0][4] != row["terminal_reason"]):
                raise StoreIntegrityError("chat terminal event contradicts attempt state")
            for _, kind, stage, _, _, text in events:
                if kind == "provider_summary" and (
                        stage != "provider_summary" or text is None
                        or len(text) > _CHAT_MAX_SUMMARY_CHARS):
                    raise StoreIntegrityError("chat provider summary is invalid")

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _transaction(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _blob_path(self, digest):
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise StoreIntegrityError("invalid retained digest")
        return self.root / "objects" / digest

    def _verify_blob(self, digest, size):
        path = self._blob_path(digest)
        if path.is_symlink():
            raise StoreIntegrityError("retained object is not a regular local file")
        try:
            body = path.read_bytes()
        except OSError as exc:
            raise StoreIntegrityError("retained object unavailable") from exc
        if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
            raise StoreIntegrityError("retained object checksum mismatch")
        return body

    def put_artifact(self, artifact_id, kind, body, metadata):
        """Install verified bytes before committing the immutable index row."""
        artifact_id, kind = _id(artifact_id), _id(kind)
        if not isinstance(body, bytes):
            raise ValueError("artifact body must be bytes")
        encoded = _json_object(metadata)
        digest = hashlib.sha256(body).hexdigest()
        target = self._blob_path(digest)
        temporary = None
        try:
            if target.is_symlink():
                raise StoreIntegrityError("retained object is not a regular local file")
            if target.exists():
                self._verify_blob(digest, len(body))
            else:
                with tempfile.NamedTemporaryFile(dir=self.root / "staging", prefix="blob-", delete=False) as fp:
                    temporary = Path(fp.name)
                    os.chmod(temporary, 0o600)
                    fp.write(body)
                    fp.flush()
                    os.fsync(fp.fileno())
                self._verify_staged(temporary, digest, len(body))
                os.replace(temporary, target)
                temporary = None
                _sync_directory(target.parent)
            with self._transaction():
                self._db.execute(
                    "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
                    (artifact_id, kind, digest, len(body), encoded),
                )
            return digest
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _verify_staged(path, digest, size):
        staged = path.read_bytes()
        if len(staged) != size or hashlib.sha256(staged).hexdigest() != digest:
            raise StoreIntegrityError("staged object checksum mismatch")

    def read_artifact(self, artifact_id):
        if self.schema_version() >= 4 and self._db.execute(
                "SELECT 1 FROM lifecycle_tombstones WHERE artifact_id=?",
                (_id(artifact_id),)).fetchone() is not None:
            return None
        row = self._db.execute(
            "SELECT content_sha256, byte_length, metadata_json FROM artifacts WHERE artifact_id = ?",
            (_id(artifact_id),),
        ).fetchone()
        if row is None:
            return None
        digest, size, metadata = row
        return self._verify_blob(digest, size), _read_json_object(metadata)

    def list_artifact_ids(self):
        query = ("SELECT artifact_id FROM artifacts WHERE artifact_id NOT IN "
                 "(SELECT artifact_id FROM lifecycle_tombstones) ORDER BY artifact_id"
                 if self.schema_version() >= 4 else
                 "SELECT artifact_id FROM artifacts ORDER BY artifact_id")
        ids = [row[0] for row in self._db.execute(query)]
        for artifact_id in ids:
            self.read_artifact(artifact_id)
        return ids

    def publish_episode(self, episode_id, artifact_ids, coverage_keys, metadata):
        """Publish episode joins and coverage in one database transaction."""
        episode_id = _id(episode_id)
        ids = [_id(item) for item in artifact_ids]
        keys = [_id(item) for item in coverage_keys]
        if not ids or len(set(ids)) != len(ids) or len(set(keys)) != len(keys):
            raise ValueError("invalid publication references")
        encoded = _json_object(metadata)
        for item in ids:
            if self.read_artifact(item) is None:
                raise StoreIntegrityError("publication evidence unavailable")
        with self._transaction():
            self._insert_episode(episode_id, ids, keys, encoded)

    def _insert_episode(self, episode_id, ids, keys, encoded):
        self._db.execute("INSERT INTO episodes VALUES (?, ?)", (episode_id, encoded))
        self._db.executemany(
            "INSERT INTO episode_artifacts VALUES (?, ?, ?)",
            ((episode_id, item, index) for index, item in enumerate(ids)),
        )
        self._db.executemany(
            "INSERT INTO coverage VALUES (?, ?)",
            ((key, episode_id) for key in keys),
        )

    def publish_episode_audited(self, episode_id, artifact_ids, coverage_keys, metadata, event):
        """Commit publication and its required result in one transaction."""
        self._require_event(event, "publication", "result")
        episode_id = _id(episode_id)
        ids = [_id(item) for item in artifact_ids]
        keys = [_id(item) for item in coverage_keys]
        if not ids or len(set(ids)) != len(ids) or len(set(keys)) != len(keys):
            raise ValueError("invalid publication references")
        encoded = _json_object(metadata)
        for item in ids:
            if self.read_artifact(item) is None:
                raise StoreIntegrityError("publication evidence unavailable")
        with self._transaction():
            if event.fields.get("outcome") != "committed" or event.fields.get("episode_id") != episode_id:
                raise ValueError("publication audit result contradicts committed episode")
            if (event.fields.get("evidence_digest") != membership_digest(ids)
                    or event.fields.get("coverage_digest") != membership_digest(keys)
                    or event.fields.get("episode_revision") != hashlib.sha256(encoded.encode()).hexdigest()
                    or event.fields.get("evidence_count") != len(ids)
                    or event.fields.get("coverage_count") != len(keys)):
                raise ValueError("publication audit references do not match exact joins")
            self._insert_episode(episode_id, ids, keys, encoded)
            self._insert_required_event(event)

    def episode(self, episode_id):
        episode_id = _id(episode_id)
        row = self._db.execute("SELECT metadata_json FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
        if row is None:
            return None
        ids = [record[0] for record in self._db.execute(
            "SELECT artifact_id FROM episode_artifacts WHERE episode_id = ? ORDER BY position",
            (episode_id,),
        )]
        retired = (self.schema_version() >= 4 and self._db.execute(
            "SELECT 1 FROM lifecycle_episode_status WHERE episode_id=? AND status='retired'",
            (episode_id,)).fetchone() is not None)
        if not ids and not retired:
            raise StoreIntegrityError("published episode has no evidence")
        for item in ids:
            if self.read_artifact(item) is None:
                raise StoreIntegrityError("published evidence unavailable")
        return {"metadata": _read_json_object(row[0]), "artifacts": ids}

    def coverage_owner(self, key):
        row = self._db.execute("SELECT episode_id FROM coverage WHERE coverage_key = ?", (_id(key),)).fetchone()
        if row is None:
            return None
        if self.episode(row[0]) is None:
            raise StoreIntegrityError("coverage episode unavailable")
        return row[0]

    def artifact_file(self, artifact_id):
        row = self._db.execute("SELECT content_sha256 FROM artifacts WHERE artifact_id=?",
                               (_id(artifact_id),)).fetchone()
        if row is None:
            raise StoreIntegrityError("managed artifact is unknown")
        return self._blob_path(row[0])

    def active_episode_ids(self):
        rows = [row[0] for row in self._db.execute(
            "SELECT e.episode_id FROM episodes e LEFT JOIN lifecycle_episode_status l "
            "ON l.episode_id=e.episode_id WHERE l.episode_id IS NULL")]
        if any(re.fullmatch(r"ep-[0-9]+", item) is None for item in rows):
            raise StoreIntegrityError("committed episode order is unknown")
        for episode_id in rows:
            self.episode(episode_id)
        return sorted(rows, key=lambda item: int(item[3:]))

    def acquire_lifecycle_lease(self, lease_id, artifact_id):
        with self._transaction():
            if self._db.execute("SELECT 1 FROM artifacts WHERE artifact_id=?",
                                (_id(artifact_id),)).fetchone() is None:
                raise StoreIntegrityError("lease target is unknown")
            if self._db.execute("SELECT 1 FROM lifecycle_tombstones WHERE artifact_id=?",
                                (artifact_id,)).fetchone() is not None:
                raise StoreIntegrityError("retired media cannot be leased")
            self._db.execute("INSERT INTO lifecycle_leases VALUES (?, ?, ?)",
                             (_id(lease_id), artifact_id, datetime.now(timezone.utc).isoformat()))

    def release_lifecycle_lease(self, lease_id):
        with self._transaction():
            self._db.execute("DELETE FROM lifecycle_leases WHERE lease_id=?", (_id(lease_id),))

    def next_main_audio_version(self, episode_id):
        """Return next monotonic integer version (e.g. 2 after v1) for main-audio:{episode_id}:v<N>."""
        episode_id = _id(episode_id)
        prefix = f"main-audio:{episode_id}:v"
        rows = self._db.execute(
            "SELECT artifact_id FROM artifacts WHERE artifact_id GLOB ?",
            (f"{prefix}[0-9]*",),
        ).fetchall()
        max_ver = 0
        for (aid,) in rows:
            if isinstance(aid, str) and aid.startswith(prefix):
                tail = aid[len(prefix):]
                if tail.isdecimal():
                    max_ver = max(max_ver, int(tail))
        return max_ver + 1 if max_ver >= 1 else 1

    def swap_episode_main_audio_atomic(
        self,
        episode_id,
        *,
        new_audio_artifact_id,
        audio_meta,
        cue_contract,
        chapters,
        voiceover,
    ):
        """Atomically swap a managed episode's main_audio artifact, cue_contract, chapters, and voiceover."""
        episode_id = _id(episode_id)
        new_aid = _id(new_audio_artifact_id)
        if not isinstance(audio_meta, dict) or not isinstance(cue_contract, dict) or not isinstance(voiceover, dict):
            raise ValueError("audio_meta, cue_contract, and voiceover must be dicts")
        if not isinstance(chapters, list):
            raise ValueError("chapters must be a list")
        if self.read_artifact(new_aid) is None:
            raise StoreIntegrityError("new main_audio artifact unavailable")
        kind_row = self._db.execute(
            "SELECT kind FROM artifacts WHERE artifact_id = ?",
            (new_aid,),
        ).fetchone()
        if kind_row is None or kind_row[0] != "main_audio":
            raise StoreIntegrityError("replacement artifact is not main_audio")

        with self._transaction():
            if self.schema_version() >= 4 and self._db.execute(
                "SELECT 1 FROM lifecycle_episode_status WHERE episode_id = ? AND status = 'retired'",
                (episode_id,),
            ).fetchone() is not None:
                raise StoreIntegrityError("retired episode cannot be revoiced")
            ep_row = self._db.execute(
                "SELECT metadata_json FROM episodes WHERE episode_id = ?",
                (episode_id,),
            ).fetchone()
            if ep_row is None:
                raise StoreIntegrityError("managed episode is unknown")
            metadata = _read_json_object(ep_row[0])
            existing_rows = self._db.execute(
                "SELECT ea.artifact_id, a.kind FROM episode_artifacts ea "
                "JOIN artifacts a ON a.artifact_id = ea.artifact_id "
                "WHERE ea.episode_id = ? ORDER BY ea.position",
                (episode_id,),
            ).fetchall()
            if not existing_rows:
                raise StoreIntegrityError("published episode has no evidence")

            new_artifact_ids = []
            superseded_audio_ids = []
            inserted_audio = False
            for aid, kind in existing_rows:
                if kind == "main_audio":
                    if aid != new_aid:
                        superseded_audio_ids.append(aid)
                    if not inserted_audio:
                        new_artifact_ids.append(new_aid)
                        inserted_audio = True
                else:
                    new_artifact_ids.append(aid)
            if not inserted_audio:
                new_artifact_ids.append(new_aid)
            if len(set(new_artifact_ids)) != len(new_artifact_ids):
                raise StoreIntegrityError("duplicate episode artifact binding")

            updated_meta = dict(metadata)
            updated_meta["audio"] = dict(audio_meta)
            updated_meta["cue_contract"] = dict(cue_contract)
            updated_meta["chapters"] = list(chapters)
            updated_meta["voiceover"] = dict(voiceover)
            encoded_meta = _json_object(updated_meta)

            self._db.execute(
                "UPDATE episodes SET metadata_json = ? WHERE episode_id = ?",
                (encoded_meta, episode_id),
            )
            self._db.execute(
                "DELETE FROM episode_artifacts WHERE episode_id = ?",
                (episode_id,),
            )
            self._db.executemany(
                "INSERT INTO episode_artifacts (episode_id, artifact_id, position) VALUES (?, ?, ?)",
                ((episode_id, item, pos) for pos, item in enumerate(new_artifact_ids)),
            )
            for old_aid in superseded_audio_ids:
                ref_count = self._db.execute(
                    "SELECT COUNT(*) FROM episode_artifacts WHERE artifact_id = ?",
                    (old_aid,),
                ).fetchone()[0]
                lease_count = (
                    self._db.execute(
                        "SELECT COUNT(*) FROM lifecycle_leases WHERE artifact_id = ?",
                        (old_aid,),
                    ).fetchone()[0]
                    if self.schema_version() >= 4
                    else 0
                )
                tomb_count = (
                    self._db.execute(
                        "SELECT COUNT(*) FROM lifecycle_tombstones WHERE artifact_id = ?",
                        (old_aid,),
                    ).fetchone()[0]
                    if self.schema_version() >= 4
                    else 0
                )
                if ref_count == 0 and lease_count == 0 and tomb_count == 0:
                    self._db.execute("DELETE FROM artifacts WHERE artifact_id = ?", (old_aid,))
        return {"metadata": updated_meta, "artifacts": new_artifact_ids}

    def plan_lifecycle_retirement(self, episode_id):
        """Commit one exact media tombstone and visibility change with required audit."""
        episode_id = _id(episode_id)
        with self._transaction():
            if episode_id not in self.active_episode_ids():
                raise StoreIntegrityError("episode is not an active committed member")
            rows = self._db.execute(
                "SELECT a.artifact_id, a.content_sha256, a.byte_length FROM episode_artifacts ea "
                "JOIN artifacts a ON a.artifact_id=ea.artifact_id "
                "WHERE ea.episode_id=? AND a.kind='main_audio'", (episode_id,)).fetchall()
            if len(rows) != 1:
                raise StoreIntegrityError("exact managed main audio is not established")
            artifact_id, digest, size = rows[0]
            prior_refs = self._db.execute("SELECT COUNT(*) FROM episode_artifacts WHERE artifact_id=?",
                                          (artifact_id,)).fetchone()[0]
            prior_leases = self._db.execute("SELECT COUNT(*) FROM lifecycle_leases WHERE artifact_id=?",
                                            (artifact_id,)).fetchone()[0]
            if (prior_refs != 1 or self._db.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE content_sha256=?", (digest,)).fetchone()[0] != 1
                    or prior_leases):
                raise StoreIntegrityError("media is shared or actively leased")
            path = self._blob_path(digest)
            if path.is_symlink() or not path.is_file():
                raise StoreIntegrityError("managed media path is unavailable")
            self._verify_blob(digest, size)
            stat = path.stat(follow_symlinks=False)
            path_digest = hashlib.sha256(f"objects/{digest}".encode()).hexdigest()
            operation_id = f"retire-{uuid.uuid4().hex}"
            intent = OperationEvent.build("deletion", operation_id, "intent",
                {"artifact_id": artifact_id, "episode_id": episode_id,
                 "evidence_digest": digest, "byte_count": size,
                 "file_device": stat.st_dev, "file_inode": stat.st_ino,
                 "file_mtime_ns": stat.st_mtime_ns, "safe_path_digest": path_digest,
                 "prior_reference_count": prior_refs, "prior_lease_count": prior_leases,
                 "intended_effect": "unlink_owned_main_audio"}, component="lifecycle")
            self._insert_required_event(intent)
            self._db.execute("INSERT INTO effect_intents VALUES (?, 'deletion', 'pending', 'unknown', ?, NULL)",
                             (operation_id, intent.event_id))
            self._db.execute("INSERT INTO lifecycle_tombstones VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (operation_id, episode_id, artifact_id, digest, size,
                              stat.st_dev, stat.st_ino, stat.st_mtime_ns,
                              path_digest, prior_refs, prior_leases, "unlink_owned_main_audio"))
            self._db.execute("INSERT INTO lifecycle_episode_status VALUES (?, 'retired')", (episode_id,))
            self._db.execute("DELETE FROM episode_artifacts WHERE episode_id=? AND artifact_id=?",
                             (episode_id, artifact_id))
        return {"operation_id": operation_id, "episode_id": episode_id,
                "artifact_id": artifact_id, "digest": digest, "bytes": size,
                "device": stat.st_dev, "inode": stat.st_ino, "mtime_ns": stat.st_mtime_ns,
                "safe_path_digest": path_digest, "prior_reference_count": prior_refs,
                "prior_lease_count": prior_leases, "intended_effect": "unlink_owned_main_audio"}

    def pending_lifecycle(self):
        return [dict(zip(("operation_id", "episode_id", "artifact_id", "digest", "bytes",
                          "device", "inode", "mtime_ns", "safe_path_digest",
                          "prior_reference_count", "prior_lease_count", "intended_effect"), row)) for row in self._db.execute(
            "SELECT t.operation_id,t.episode_id,t.artifact_id,t.content_sha256,t.byte_length,"
            "t.file_device,t.file_inode,t.file_mtime_ns,t.safe_path_digest,"
            "t.prior_reference_count,t.prior_lease_count,t.intended_effect FROM lifecycle_tombstones t "
            "JOIN effect_intents e ON e.operation_id=t.operation_id WHERE e.status='pending' "
            "ORDER BY t.rowid")]

    def lifecycle_effect_eligible(self, tombstone):
        artifact_id = tombstone["artifact_id"]
        state = self.lifecycle_reference_state(tombstone)
        return not any(state.values())

    def lifecycle_reference_state(self, tombstone):
        artifact_id, digest = tombstone["artifact_id"], tombstone["digest"]
        return {
            "current_reference_count": self._db.execute(
                "SELECT COUNT(*) FROM episode_artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()[0],
            "current_lease_count": self._db.execute(
                "SELECT COUNT(*) FROM lifecycle_leases WHERE artifact_id=?", (artifact_id,)).fetchone()[0],
            "current_digest_owners": self._db.execute(
                "SELECT COUNT(*) FROM artifacts WHERE content_sha256=? AND artifact_id<>?",
                (digest, artifact_id)).fetchone()[0],
        }

    def record_lifecycle_result(self, tombstone, outcome):
        event = OperationEvent.build("deletion", tombstone["operation_id"], "result",
            {"artifact_id": tombstone["artifact_id"], "episode_id": tombstone["episode_id"],
             "outcome": outcome, "byte_count": tombstone["bytes"]}, component="lifecycle")
        self.record_effect_result(tombstone["operation_id"], outcome, event)

    def record_lifecycle_observation(self, tombstone, inspect):
        """Inspect and record one current observation under the same store lock."""
        with self._transaction():
            row = self._db.execute(
                "SELECT intent_event_id FROM effect_intents WHERE operation_id=? "
                "AND kind='deletion' AND status='pending'", (tombstone["operation_id"],)).fetchone()
            if row is None:
                raise StoreIntegrityError("lifecycle intent is no longer pending")
            inspected = inspect()
            state = self.lifecycle_reference_state(tombstone)
            outcome = "ambiguous" if any(state.values()) else inspected["status"]
            fields = {"artifact_id": tombstone["artifact_id"], "episode_id": tombstone["episode_id"],
                      "outcome": outcome, "observed_state": outcome,
                      "safe_path_digest": tombstone["safe_path_digest"],
                      "evidence_limit": "current_inspection_only", **state}
            fields.update({key: inspected[key] for key in ("file_device", "file_inode", "file_mtime_ns")
                           if key in inspected})
            event = OperationEvent.build("deletion", tombstone["operation_id"], "reconciliation",
                                         fields, component="lifecycle")
            self._require_event(event, "deletion", "reconciliation")
            self._check_effect_binding("deletion", row[0], event, outcome)
            event_id = self._insert_required_event(event)
            self._db.execute(
                "UPDATE effect_intents SET status=?,effect_status=?,resolution_event_id=? "
                "WHERE operation_id=? AND status='pending'",
                ("pending" if outcome == "ambiguous" else "resolved", outcome,
                 event_id, tombstone["operation_id"]),
            )
        return outcome

    def write_control(self, namespace, key, expected_revision, value):
        """Commit non-secret public settings or restoration control bytes by CAS."""
        if namespace not in ("settings_public", "restoration"):
            raise ValueError("unsupported control namespace")
        key = _id(key)
        if namespace == "settings_public" and key == "settings_snapshot":
            raise ValueError("Settings snapshots require bound required audit")
        if type(expected_revision) is not int or expected_revision < 0 or not isinstance(value, bytes):
            raise ValueError("invalid control revision or value")
        with self._transaction():
            return self._write_control(namespace, key, expected_revision, value)

    def _write_control(self, namespace, key, expected_revision, value):
        row = self._db.execute(
            "SELECT revision FROM control_revisions WHERE namespace = ? AND control_key = ?",
            (namespace, key),
        ).fetchone()
        actual = row[0] if row else 0
        if actual != expected_revision:
            raise ValueError("stale control revision")
        revision = actual + 1
        self._db.execute(
            "INSERT INTO control_revisions VALUES (?, ?, ?, ?) "
            "ON CONFLICT(namespace, control_key) DO UPDATE SET revision = excluded.revision, value = excluded.value",
            (namespace, key, revision, value),
        )
        return revision

    def write_control_audited(self, namespace, key, expected_revision, value, event, *, schedule=None):
        """Atomically write public control bytes and their required audit."""
        self._require_event(event, "settings", "result")
        if namespace != "settings_public":
            raise ValueError("audited settings require settings_public namespace")
        key = _id(key)
        if type(expected_revision) is not int or expected_revision < 0 or not isinstance(value, bytes):
            raise ValueError("invalid control revision or value")
        with self._transaction():
            revision = self._write_control(namespace, key, expected_revision, value)
            if (event.fields.get("outcome") != "committed"
                    or event.fields.get("control_key") != key
                    or event.fields.get("control_revision") != revision
                    or (key == "settings_snapshot" and
                        event.fields.get("evidence_digest") != hashlib.sha256(value).hexdigest())):
                raise ValueError("settings audit result contradicts committed control")
            self._insert_required_event(event)
            if schedule is not None:
                from datetime import datetime, timezone
                if key != "settings_snapshot" or not isinstance(schedule, dict):
                    raise ValueError("schedule must bind the Settings snapshot")
                required = {"cron", "timezone_id", "rule_bytes", "rule_sha256", "rule_provider"}
                if set(schedule) != required or not isinstance(schedule["rule_bytes"], bytes):
                    raise ValueError("invalid schedule rule binding")
                if (not schedule["rule_bytes"].startswith(b"TZif")
                        or hashlib.sha256(schedule["rule_bytes"]).hexdigest() != schedule["rule_sha256"]):
                    raise ValueError("invalid timezone rule bytes")
                effective = datetime.now(timezone.utc).isoformat()
                self._db.execute(
                    "INSERT INTO schedule_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (revision, schedule["cron"], schedule["timezone_id"],
                     schedule["rule_bytes"], schedule["rule_sha256"],
                     schedule["rule_provider"], effective, effective))
            return revision

    def read_control(self, namespace, key):
        if namespace not in ("settings_public", "restoration"):
            raise ValueError("unsupported control namespace")
        row = self._db.execute(
            "SELECT revision, value FROM control_revisions WHERE namespace = ? AND control_key = ?",
            (namespace, _id(key)),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def read_settings_control_verified(self, key):
        """Reject a Settings revision without its exact required audit result."""
        row = self.read_control("settings_public", key)
        if row is None:
            return None
        revision, value = row
        events = self.operation_events(f"settings-revision-{revision}")
        if len(events) != 1:
            raise StoreIntegrityError("Settings revision has no unique required audit")
        event = events[0]
        if (event["kind"] != "settings" or event["phase"] != "result"
                or event["component"] != "settings"
                or event["fields"].get("outcome") != "committed"
                or event["fields"].get("control_key") != key
                or event["fields"].get("control_revision") != revision
                or event["fields"].get("evidence_digest") != hashlib.sha256(value).hexdigest()):
            raise StoreIntegrityError("Settings revision audit does not bind retained value")
        return row

    def has_retained_records(self):
        """Distinguish an unused initialized store from one holding evidence."""
        return any(self._db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                   for table in _TABLES_V3)

    def schedule_revisions(self):
        rows = self._db.execute(
            "SELECT revision, cron, timezone_id, rule_bytes, rule_sha256, rule_provider, "
            "effective_from_utc, cursor_utc, history_known FROM schedule_revisions ORDER BY revision")
        return [{"revision": r[0], "cron": r[1], "timezone_id": r[2],
                 "rule_bytes": r[3], "rule_sha256": r[4], "rule_provider": r[5],
                 "effective_from_utc": r[6], "cursor_utc": r[7],
                 "history_known": bool(r[8])} for r in rows]

    def bootstrap_schedule_binding(self, revision, snapshot_digest, schedule, event):
        """Begin future-only TP05 history for a verified pre-TP05 Settings row."""
        from datetime import datetime, timezone
        self._require_event(event, "run", "result")
        if (event.fields.get("outcome") != "checked"
                or event.fields.get("trigger") != "recovery"):
            raise ValueError("schedule bootstrap requires a bound required record")
        with self._transaction():
            row = self.read_settings_control_verified("settings_snapshot")
            if row is None or row[0] != revision or hashlib.sha256(row[1]).hexdigest() != snapshot_digest:
                raise StoreIntegrityError("Settings changed before schedule bootstrap")
            payload = _read_json_object(row[1])
            config = payload.get("config")
            if (not isinstance(config, dict) or config.get("cron_schedule") != schedule["cron"]
                    or config.get("timezone_id") != schedule["timezone_id"]
                    or not isinstance(schedule.get("rule_bytes"), bytes)
                    or hashlib.sha256(schedule["rule_bytes"]).hexdigest() != schedule.get("rule_sha256")):
                raise StoreIntegrityError("schedule binding differs from Settings")
            if self._db.execute("SELECT 1 FROM schedule_revisions LIMIT 1").fetchone():
                return False
            effective = datetime.now(timezone.utc).isoformat()
            self._db.execute(
                "INSERT INTO schedule_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (revision, schedule["cron"], schedule["timezone_id"], schedule["rule_bytes"],
                 schedule["rule_sha256"], schedule["rule_provider"], effective, effective))
            self._insert_required_event(event)
            return True

    def schedule_slots(self, *, status=None):
        query = ("SELECT schedule_revision, nominal_local, resolved_utc, disposition, status, run_id "
                 "FROM schedule_slots")
        rows = self._db.execute(query + (" WHERE status = ?" if status else "") +
                                " ORDER BY resolved_utc, schedule_revision, nominal_local",
                                (status,) if status else ())
        return [{"schedule_revision": row[0], "nominal_local": row[1],
                 "resolved_utc": row[2], "disposition": row[3], "status": row[4],
                 "run_id": row[5]} for row in rows]

    def record_schedule_slot(self, revision, nominal, resolved, disposition, status, *, event=None):
        """Persist one intended wall slot; another fold offset is not another run."""
        from datetime import datetime
        if (type(revision) is not int or revision < 1
                or disposition not in ("on_time", "gap", "fold_first")
                or status not in ("due", "missed", "skipped_active")):
            raise ValueError("invalid scheduled slot")
        if status == "skipped_active":
            self._require_event(event, "run", "result")
            if (event.fields.get("outcome") != "skipped"
                    or event.fields.get("trigger") != "scheduled"):
                raise ValueError("active skip requires required schedule audit")
        intended = datetime.fromisoformat(nominal)
        actual = datetime.fromisoformat(resolved)
        if intended.tzinfo is not None or actual.utcoffset() is None:
            raise ValueError("invalid scheduled slot times")
        with self._transaction():
            row = self._db.execute(
                "SELECT effective_from_utc FROM schedule_revisions WHERE revision = ?",
                (revision,)).fetchone()
            if row is None or actual < datetime.fromisoformat(row[0]):
                raise ValueError("slot is outside its schedule revision")
            later = self._db.execute(
                "SELECT MIN(effective_from_utc) FROM schedule_revisions WHERE revision > ?",
                (revision,)).fetchone()[0]
            if later is not None and actual >= datetime.fromisoformat(later):
                raise ValueError("stale schedule revision cannot create future slot")
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO schedule_slots VALUES (?, ?, ?, ?, ?, NULL)",
                (revision, nominal, resolved, disposition, status))
            if cursor.rowcount == 1 and event is not None:
                self._insert_required_event(event)
            return cursor.rowcount == 1

    def set_schedule_slot_status(self, revision, nominal, expected, status, *, run_id=None,
                                 event=None):
        if (expected not in ("due", "missed")
                or status not in ("handled", "skipped_active", "superseded", "missed")
                or (status == "missed" and expected != "due")
                or (status == "handled" and run_id is None)
                or (run_id is not None and status != "handled")):
            raise ValueError("invalid slot transition")
        if run_id is not None:
            _id(run_id)
        if event is not None:
            self._require_event(event, "run", "result")
            if status != "skipped_active" or event.fields.get("outcome") != "skipped":
                raise ValueError("slot transition audit does not match skip")
        with self._transaction():
            cursor = self._db.execute(
                "UPDATE schedule_slots SET status = ?, run_id = ? "
                "WHERE schedule_revision = ? AND nominal_local = ? AND status = ?",
                (status, run_id, revision, nominal, expected))
            if cursor.rowcount == 1 and event is not None:
                self._insert_required_event(event)
            return cursor.rowcount == 1

    def advance_schedule_cursor(self, revision, expected, updated):
        from datetime import datetime
        if datetime.fromisoformat(updated) < datetime.fromisoformat(expected):
            raise ValueError("schedule cursor cannot move backward")
        with self._transaction():
            cursor = self._db.execute(
                "UPDATE schedule_revisions SET cursor_utc = ? WHERE revision = ? AND cursor_utc = ?",
                (updated, revision, expected))
            return cursor.rowcount == 1

    def active_run(self):
        row = self._db.execute(
            "SELECT run_id, nonce, boot_id, process_id, process_start, context_json, "
            "claimed_utc FROM run_claims WHERE status = 'active'").fetchone()
        if row is None:
            return None
        return {"run_id": row[0], "nonce": row[1], "boot_id": row[2],
                "process_id": row[3], "process_start": row[4],
                "context": _read_json_object(row[5]), "claimed_utc": row[6]}

    def latest_run(self):
        row = self._db.execute(
            "SELECT run_id, status, claimed_utc, finished_utc FROM run_claims "
            "ORDER BY claimed_utc DESC, rowid DESC LIMIT 1").fetchone()
        return ({"run_id": row[0], "status": row[1], "claimed_utc": row[2],
                 "finished_utc": row[3]} if row else None)

    def claim_run(self, run_id, nonce, boot_id, process_id, process_start, context,
                  *, intent_event, schedule_slot=None, missed_slots=()):
        """Claim exactly one active run, preserving all terminal history."""
        from datetime import datetime, timezone
        if type(process_id) is not int or process_id < 1:
            raise ValueError("invalid process identity")
        for value in (run_id, nonce, boot_id, process_start):
            _id(value)
        encoded = _json_object(context)
        self._require_event(intent_event, "run", "intent")
        if intent_event.operation_id != run_id:
            raise ValueError("run intent identity mismatch")
        with self._transaction():
            if self.active_run() is not None:
                return False
            if schedule_slot is not None:
                revision, nominal, expected_status = schedule_slot
                row = self._db.execute(
                    "SELECT status FROM schedule_slots WHERE schedule_revision = ? AND nominal_local = ?",
                    (revision, nominal)).fetchone()
                if row is None or row[0] != expected_status:
                    raise ValueError("scheduled slot was already handled")
            for revision, nominal in missed_slots:
                row = self._db.execute(
                    "SELECT status FROM schedule_slots WHERE schedule_revision = ? AND nominal_local = ?",
                    (revision, nominal)).fetchone()
                if row != ("missed",):
                    raise ValueError("confirmed missed slot changed during claim")
            self._db.execute(
                "INSERT INTO run_claims VALUES (?, ?, ?, ?, ?, ?, 'active', ?, NULL)",
                (run_id, nonce, boot_id, process_id, process_start, encoded,
                 datetime.now(timezone.utc).isoformat()))
            if schedule_slot is not None:
                revision, nominal, expected_status = schedule_slot
                self._db.execute(
                    "UPDATE schedule_slots SET status = 'handled', run_id = ? "
                    "WHERE schedule_revision = ? AND nominal_local = ? AND status = ?",
                    (run_id, revision, nominal, expected_status))
            for revision, nominal in missed_slots:
                self._db.execute(
                    "UPDATE schedule_slots SET status = 'handled', run_id = ? "
                    "WHERE schedule_revision = ? AND nominal_local = ? AND status = 'missed'",
                    (run_id, revision, nominal))
            self._insert_required_event(intent_event)
            return True

    def finish_run(self, run_id, nonce, status, *, result_event):
        from datetime import datetime, timezone
        if status not in ("completed", "failed", "interrupted", "cancelled"):
            raise ValueError("invalid run completion")
        self._require_event(result_event, "run", "result")
        if result_event.operation_id != run_id:
            raise ValueError("run result identity mismatch")
        with self._transaction():
            cursor = self._db.execute(
                "UPDATE run_claims SET status = ?, finished_utc = ? "
                "WHERE run_id = ? AND nonce = ? AND status = 'active'",
                (status, datetime.now(timezone.utc).isoformat(), _id(run_id), _id(nonce)))
            if cursor.rowcount == 1:
                self._insert_required_event(result_event)
            return cursor.rowcount == 1

    def begin_operation(self, operation_id, kind, metadata):
        if kind not in ("publication", "restoration"):
            raise ValueError("unsupported operation kind")
        with self._transaction():
            self._db.execute(
                "INSERT INTO operation_journal VALUES (?, ?, 'pending', ?)",
                (_id(operation_id), kind, _json_object(metadata)),
            )

    def finish_operation(self, operation_id, status):
        if status not in ("completed", "interrupted", "failed"):
            raise ValueError("invalid operation outcome")
        with self._transaction():
            cursor = self._db.execute(
                "UPDATE operation_journal SET status = ? WHERE operation_id = ? AND status = 'pending'",
                (status, _id(operation_id)),
            )
            if cursor.rowcount != 1:
                raise ValueError("operation is not pending")

    def pending_operations(self):
        return [
            {"id": operation_id, "kind": kind, "metadata": _read_json_object(metadata)}
            for operation_id, kind, metadata in self._db.execute(
                "SELECT operation_id, kind, metadata_json FROM operation_journal "
                "WHERE status = 'pending' ORDER BY operation_id"
            )
        ]

    @staticmethod
    def _require_event(event, kind, phase):
        if (not isinstance(event, OperationEvent) or event.kind != kind
                or event.phase != phase or event.duty != OperationPolicy.duty(kind)
                or event.schema_version != 2):
            raise ValueError("event does not match the required operation boundary")
        event.validate()

    def _insert_required_event(self, event):
        if not isinstance(event, OperationEvent) or event.duty != "required":
            raise ValueError("required event expected")
        event.validate()
        self._db.execute(
            "INSERT INTO operation_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event.event_id, event.operation_id, event.kind, event.phase,
             event.component, event.observed_at, _json_object(event.fields),
             _json_object(event.context)),
        )
        return event.event_id

    def operation_events(self, operation_id):
        """Read required records without interpreting intent as success."""
        rows = self._db.execute(
            "SELECT event_id, kind, phase, component, observed_at, fields_json, context_json "
            "FROM operation_events "
            "WHERE operation_id = ? ORDER BY rowid", (_id(operation_id),),
        )
        return [{"event_id": event_id, "kind": kind, "phase": phase,
                 "component": component, "observed_at": observed_at,
                 "fields": _read_json_object(fields), "context": _read_json_object(context)}
                for event_id, kind, phase, component, observed_at, fields, context in rows]

    def record_run_event(self, event):
        """Persist a run observation; callers must not use this for effects."""
        self._require_event(event, "run", "result")
        with self._transaction():
            return self._insert_required_event(event)

    def begin_effect(self, operation_id, kind, intent):
        """Persist authorization before a caller attempts any physical effect."""
        if kind not in ("deletion", "restoration") or operation_id != intent.operation_id:
            raise ValueError("effect intent identity mismatch")
        self._require_event(intent, kind, "intent")
        identity_key = "artifact_id" if kind == "deletion" else "episode_id"
        if not intent.fields.get(identity_key):
            raise ValueError("effect intent lacks bound retained identity")
        with self._transaction():
            event_id = self._insert_required_event(intent)
            self._db.execute(
                "INSERT INTO effect_intents VALUES (?, ?, 'pending', 'unknown', ?, NULL)",
                (_id(operation_id), kind, event_id),
            )

    def record_effect_result(self, operation_id, effect_status, result):
        """Persist verified result; failed commit leaves the original pending."""
        if effect_status not in ("verified_removed", "verified_present", "unknown", "failed"):
            raise ValueError("invalid effect status")
        operation_id = _id(operation_id)
        if result.operation_id != operation_id:
            raise ValueError("effect result identity mismatch")
        with self._transaction():
            row = self._db.execute(
                "SELECT kind, intent_event_id FROM effect_intents WHERE operation_id = ? AND status = 'pending'",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("effect intent is not pending")
            self._require_event(result, row[0], "result")
            self._check_effect_binding(row[0], row[1], result, effect_status)
            event_id = self._insert_required_event(result)
            status = "pending" if effect_status == "unknown" else "resolved"
            self._db.execute(
                "UPDATE effect_intents SET status = ?, effect_status = ?, resolution_event_id = ? "
                "WHERE operation_id = ? AND status = 'pending'",
                (status, effect_status, event_id, operation_id),
            )

    def reconcile_effect(self, operation_id, observed_state, observation):
        """Save a caller's current inspection, never replaying its effect."""
        if observed_state not in ("observed_absent", "observed_present", "ambiguous"):
            raise ValueError("invalid reconciliation observation")
        operation_id = _id(operation_id)
        if observation.operation_id != operation_id:
            raise ValueError("reconciliation identity mismatch")
        with self._transaction():
            row = self._db.execute(
                "SELECT kind, intent_event_id FROM effect_intents WHERE operation_id = ? AND status = 'pending'",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("effect intent is not pending")
            self._require_event(observation, row[0], "reconciliation")
            self._check_effect_binding(row[0], row[1], observation, observed_state)
            event_id = self._insert_required_event(observation)
            status = "pending" if observed_state == "ambiguous" else "resolved"
            self._db.execute(
                "UPDATE effect_intents SET status = ?, effect_status = ?, resolution_event_id = ? "
                "WHERE operation_id = ? AND status = 'pending'",
                (status, observed_state, event_id, operation_id),
            )

    def _check_effect_binding(self, kind, intent_event_id, event, outcome):
        identity_key = "artifact_id" if kind == "deletion" else "episode_id"
        row = self._db.execute("SELECT fields_json FROM operation_events WHERE event_id = ?",
                               (intent_event_id,)).fetchone()
        if row is None:
            raise StoreIntegrityError("effect intent record unavailable")
        original = _read_json_object(row[0])
        if (event.fields.get(identity_key) != original.get(identity_key)
                or event.fields.get("outcome") != outcome):
            raise ValueError("effect outcome does not match bound intent and observation")

    def pending_effects(self):
        rows = self._db.execute(
            "SELECT operation_id, kind, effect_status, intent_event_id FROM effect_intents "
            "WHERE status = 'pending' ORDER BY operation_id"
        )
        return [{"id": op_id, "kind": kind, "effect_status": effect_status,
                 "intent_event_id": intent_id} for op_id, kind, effect_status, intent_id in rows]

    def append_diagnostic(self, event, *, max_records=1000, max_bytes=1024 * 1024):
        if not isinstance(event, OperationEvent) or event.duty != "diagnostic":
            raise ValueError("diagnostic event expected")
        self._require_event(event, event.kind, "result")
        if (type(max_records) is not int or max_records < 1 or
                type(max_bytes) is not int or max_bytes < 256):
            raise ValueError("invalid diagnostic bound")
        encoded = _json_object({"kind": event.kind, "operation_id": event.operation_id,
                                "phase": event.phase, "component": event.component,
                                "fields": event.fields, "context": event.context})
        byte_length = len(encoded.encode("utf-8"))
        if byte_length > max_bytes:
            raise ValueError("diagnostic event exceeds storage bound")
        with self._transaction():
            self._db.execute("INSERT INTO diagnostic_events(event_id, observed_at, event_json, byte_length) "
                             "VALUES (?, ?, ?, ?)",
                             (event.event_id, event.observed_at, encoded, byte_length))
            while True:
                count, size = self._db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(byte_length), 0) FROM diagnostic_events"
                ).fetchone()
                if count <= max_records and size <= max_bytes:
                    break
                self._db.execute("DELETE FROM diagnostic_events WHERE sequence = "
                                 "(SELECT MIN(sequence) FROM diagnostic_events)")

    def operation_usage(self):
        """Measure current storage, keeping required and diagnostic distinct."""
        required = self._db.execute("SELECT COUNT(*) FROM operation_events").fetchone()[0]
        diagnostic, diagnostic_bytes = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(byte_length), 0) FROM diagnostic_events"
        ).fetchone()
        pages = self._db.execute("PRAGMA page_count").fetchone()[0]
        page_size = self._db.execute("PRAGMA page_size").fetchone()[0]
        object_bytes = sum(path.stat().st_size for path in (self.root / "objects").iterdir()
                           if path.is_file() and not path.is_symlink())
        return {"required_records": required, "diagnostic_records": diagnostic,
                "diagnostic_payload_bytes": diagnostic_bytes,
                "database_bytes": pages * page_size, "object_bytes": object_bytes}
