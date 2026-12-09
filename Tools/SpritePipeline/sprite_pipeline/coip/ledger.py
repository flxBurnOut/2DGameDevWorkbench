"""Append-only experiment requests and receipts. Each reservation commits before any submission."""
from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .contracts import BackendResult, CompiledRequest, Contract, FailureEvidence, FileRef, Hash, Id, InteractionEventPlan, Text

State = Literal["reserved", "submitted", "unknown", "failed", "completed"]


def readonly_uri(file: Path) -> str:
    """SQLite treats the '?' in a Windows extended I/O path as a URI host."""
    path = file.resolve(strict=True)
    absolute = path.as_posix()
    if absolute.startswith("//?/"):
        local = absolute[4:]
        path = Path("//" + local[4:] if local.startswith("UNC/") else local)
    uri = path.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri[7:]  # UNC paths are paths, not SQLite authorities.
    return uri + "?mode=ro"


class LedgerConflict(ValueError):
    pass


class SubmissionDeferred(RuntimeError):
    """Capacity is occupied. This new operation has neither a reservation nor a provider call."""


class OriginalSubmission(Contract):
    """Sanitized evidence reconstructed from the original provider acknowledgement or lookup."""
    request_id: Id
    compiled_sha256: Hash
    backend_name: Id
    provider_job_id: Text


@dataclass(frozen=True)
class Receipt:
    request_id: str
    state: State
    job_id: str | None
    reason: str | None
    recorded_at: str
    failure_evidence: FailureEvidence | None
    recovery_proof: FileRef | None


class ExperimentLedger:
    def __init__(self, file: Path):
        self.file = file
        file.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError(f"unsupported COIP ledger version: {version}")
            db.execute("CREATE TABLE IF NOT EXISTS plans (digest TEXT PRIMARY KEY, snapshot TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, plan_digest TEXT NOT NULL REFERENCES plans(digest),
                digest TEXT NOT NULL, snapshot TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, request_id TEXT NOT NULL REFERENCES requests(id),
                state TEXT NOT NULL, job_id TEXT, reason TEXT, result TEXT, proof TEXT,
                recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))""")
            db.execute("CREATE INDEX IF NOT EXISTS request_events ON events(request_id, seq)")
            for table in ("plans", "requests", "events"):
                for action in ("UPDATE", "DELETE"):
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS immutable_{table}_{action} BEFORE {action} ON {table}
                                   BEGIN SELECT RAISE(ABORT, 'COIP ledger is append-only'); END""")
            db.execute("PRAGMA user_version=1")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.file, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _latest(db, request_id):
        return db.execute("SELECT * FROM events WHERE request_id=? ORDER BY seq DESC LIMIT 1",
                          (request_id,)).fetchone()

    @staticmethod
    def _receipt(row) -> Receipt:
        evidence = FailureEvidence.model_validate_json(row["result"]) if row["state"] == "failed" and row["result"] else None
        proof = FileRef.model_validate_json(row["proof"]) if row["proof"] else None
        return Receipt(row["request_id"], row["state"], row["job_id"], row["reason"], row["recorded_at"], evidence, proof)

    def _append(self, db, request_id, state, job_id=None, reason=None, result=None, proof=None) -> Receipt:
        db.execute("INSERT INTO events(request_id,state,job_id,reason,result,proof) VALUES(?,?,?,?,?,?)",
                   (request_id, state, job_id, reason, result, proof.canonical_json() if proof else None))
        return self._receipt(self._latest(db, request_id))

    def history(self, request_id: str) -> tuple[Receipt, ...]:
        with closing(sqlite3.connect(self.file)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM events WHERE request_id=? ORDER BY seq", (request_id,))
            return tuple(self._receipt(row) for row in rows)

    def record_plan(self, plan: InteractionEventPlan, root: Path) -> str:
        """Freeze both reference identities and the full plan outside the renderer's input."""
        for image in {plan.spec.actor_image, plan.spec.prop_image, *plan.choreography.key_images()}:
            image.verify(root)
        digest = plan.fingerprint()
        with self._transaction() as db:
            db.execute("INSERT INTO plans VALUES(?,?) ON CONFLICT(digest) DO NOTHING", (digest, plan.canonical_json()))
        return digest

    @staticmethod
    def _plan(db, digest: str) -> InteractionEventPlan:
        row = db.execute("SELECT snapshot FROM plans WHERE digest=?", (digest,)).fetchone()
        if row is None:
            raise LedgerConflict("record the immutable event plan before submission")
        return InteractionEventPlan.model_validate_json(row[0])

    def plan(self, digest: str) -> InteractionEventPlan:
        with closing(sqlite3.connect(self.file)) as db:
            return self._plan(db, digest)

    @staticmethod
    def _snapshot(db, request_id: str) -> CompiledRequest:
        row = db.execute("SELECT snapshot FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise KeyError(request_id)
        return CompiledRequest.model_validate_json(row[0])

    def request(self, request_id: str) -> CompiledRequest:
        with closing(sqlite3.connect(self.file)) as db:
            return self._snapshot(db, request_id)

    def result(self, request_id: str) -> BackendResult | None:
        with closing(sqlite3.connect(self.file)) as db:
            db.row_factory = sqlite3.Row
            row = self._latest(db, request_id)
            return BackendResult.model_validate_json(row["result"]) if row and row["state"] == "completed" else None

    @classmethod
    def read_completed(cls, file: Path, request_id: str) -> tuple[CompiledRequest, BackendResult]:
        """Read one immutable terminal result without initializing or writing an archived ledger."""
        uri = readonly_uri(file)
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = cls._latest(db, request_id)
            if row is None or row["state"] != "completed":
                raise ValueError("export requires an existing completed request")
            return cls._snapshot(db, request_id), BackendResult.model_validate_json(row["result"])

    def reserve(self, compiled: CompiledRequest, *, allow_new: bool,
                max_in_flight: int | None = None) -> tuple[Receipt, bool]:
        """Only the first caller owns the submission. Even a crashed reservation is never reissued."""
        key, fingerprint = compiled.request.request_id, compiled.fingerprint()
        with self._transaction() as db:
            previous = db.execute("SELECT digest FROM requests WHERE id=?", (key,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise LedgerConflict("request ID already bound to different inputs or settings")
                return self._receipt(self._latest(db, key)), False
            if not allow_new:
                raise PermissionError("a new billable submission requires authorization")
            req = compiled.request
            plan = self._plan(db, req.plan_sha256)
            if plan.for_track(request_id=key, arm=req.arm, track=req.track, seed=req.seed) != req:
                raise LedgerConflict("request differs from the registered plan's arm projection")
            if max_in_flight is not None:
                if type(max_in_flight) is not int or max_in_flight < 1:
                    raise ValueError("max_in_flight must be a positive integer")
                name = compiled.condition_report.backend_name
                # Same BEGIN IMMEDIATE as the reservation, across arms, routes and runner processes.
                # Unknowns can be live provider jobs; retain their slots until positively reconciled.
                active = db.execute("""SELECT COUNT(*) FROM requests r JOIN events e ON e.seq=(
                    SELECT MAX(seq) FROM events WHERE request_id=r.id)
                    WHERE json_extract(r.snapshot, '$.condition_report.backend_name')=?
                    AND e.state IN ('reserved','submitted','unknown')""", (name,)).fetchone()[0]
                if active >= max_in_flight:
                    raise SubmissionDeferred(f"{name}: {active}/{max_in_flight} in flight in this ledger")
            db.execute("INSERT INTO requests VALUES(?,?,?,?)", (key, req.plan_sha256, fingerprint, compiled.canonical_json()))
            return self._append(db, key, "reserved"), True

    def _transition(self, request_id: str, state: State, *, job_id: str | None = None,
                    reason: str | None = None, result: BackendResult | FailureEvidence | None = None,
                    proof: FileRef | None = None) -> Receipt:
        allowed = {
            "unknown": ("reserved",), "submitted": ("reserved", "unknown"),
            "failed": ("reserved", "unknown", "submitted"), "completed": ("submitted",),
        }
        with self._transaction() as db:
            old = self._latest(db, request_id)
            if old is None:
                raise KeyError(request_id)
            if job_id and old["job_id"] and job_id != old["job_id"]:
                raise LedgerConflict("provider job ID changed")
            identity = job_id or old["job_id"]
            payload = result.canonical_json() if result is not None else None
            if isinstance(result, BackendResult):
                saved = self._snapshot(db, request_id)
                if result.provider_job_id != old["job_id"] or result.condition_report != saved.condition_report:
                    raise LedgerConflict("result is not bound to the submitted job and its condition report")
            if (state, identity, reason, payload) == (old["state"], old["job_id"], old["reason"], old["result"]):
                return self._receipt(old)
            if old["state"] not in allowed[state]:
                raise LedgerConflict(f"invalid receipt transition: {old['state']} → {state}")
            if old["state"] == "unknown" and state == "submitted" and proof is None:
                raise LedgerConflict("an unknown submission requires its original receipt")
            return self._append(db, request_id, state, identity, reason, payload, proof)

    def submitted(self, request_id: str, job_id: str) -> Receipt:
        """Record the response to the submission that owns the durable reservation."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("missing provider job ID")
        return self._transition(request_id, "submitted", job_id=job_id)

    def reconcile(self, request_id: str, proof: FileRef, root: Path) -> Receipt:
        record = OriginalSubmission.model_validate_json(proof.read_bytes(root))
        compiled = self.request(request_id)
        if (record.request_id, record.compiled_sha256, record.backend_name) != (
                request_id, compiled.fingerprint(), compiled.condition_report.backend_name):
            raise LedgerConflict("original receipt belongs to another request or backend")
        return self._transition(request_id, "submitted", job_id=record.provider_job_id, proof=proof)

    def unknown(self, request_id: str) -> Receipt:
        return self._transition(request_id, "unknown", reason="submission_unconfirmed")

    def failed(self, request_id: str, reason: Literal["invalid_input", "provider_rejected", "job_failed"],
               *, evidence: FailureEvidence | None = None, root: Path | None = None) -> Receipt:
        if reason not in ("invalid_input", "provider_rejected", "job_failed"):
            raise ValueError("expected a failure code, not a provider response body")
        if evidence and evidence.files:
            if root is None:
                raise ValueError("failed artifact verification requires the experiment root")
            for file in evidence.files:
                file.verify(root)
        return self._transition(request_id, "failed", reason=reason, result=evidence)

    def complete(self, result: BackendResult, root: Path) -> Receipt:
        for frame in set(result.raw_frames):
            frame.verify(root)
        return self._transition(result.request_id, "completed", job_id=result.provider_job_id, result=result)
