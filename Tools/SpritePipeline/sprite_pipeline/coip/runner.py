"""Execute a frozen comparison one pass at a time. All provider operations go through MotionBackend."""
from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
import hashlib
import json
from math import fsum
from pathlib import Path
import sqlite3

from pydantic import TypeAdapter

from ..jsonio import inside
from .backends.base import MotionBackend
from .contracts import Arm, CompiledRequest, FileRef, Id, InteractionEventPlan, Track
from .ledger import ExperimentLedger, LedgerConflict, Receipt, SubmissionDeferred


@dataclass(frozen=True)
class RunStep:
    """One provider operation. anchors_from imports stills, after only imposes ordering."""
    step_id: str
    arm: Arm
    track: Track
    backend: MotionBackend | None = None  # defaults to this trial's primary backend
    keyframe_at: int | None = None
    anchors_from: tuple[str, ...] = ()
    after: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepStatus:
    step_id: str
    request_id: str
    state: str
    compiled: CompiledRequest | None = None
    receipt: Receipt | None = None
    detail: str | None = None

    @property
    def approval_token(self) -> str | None:
        return self.compiled.fingerprint() if self.compiled else None


@dataclass(frozen=True)
class ArmUsage:
    call_limit: int
    declared_slots: int
    reserved_slots: int
    known_usd: float
    unpriced_slots: int

    @property
    def total_usd(self) -> float | None:
        return self.known_usd if not self.unpriced_slots else None


def _default_steps() -> tuple[RunStep, ...]:
    steps = [RunStep(f"{arm}-{track}", arm, track)
             for arm in ("isolated", "text_only", "coupled_dual_track") for track in ("actor", "prop")]
    return (*steps, RunStep("coupled_merged-merged", "coupled_merged", "merged"))


def _identity(backend: MotionBackend) -> tuple[str, str, bool]:
    caps = backend.capabilities()
    return caps.name, backend.variant, caps.billable


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class ExperimentRunner:
    """An equal per-arm POST ceiling enforced by a fixed set of individually approvable slots."""
    def __init__(self, root: Path, ledger: ExperimentLedger, plan: InteractionEventPlan, backend: MotionBackend,
                 *, trial_id: str, seed: int | None = None, max_billable_calls_per_arm: int = 2,
                 steps: Sequence[RunStep] | None = None):
        TypeAdapter(Id).validate_python(trial_id)
        if type(max_billable_calls_per_arm) is not int or max_billable_calls_per_arm < 0:
            raise ValueError("expected a nonnegative per-arm call ceiling")
        if seed is not None and type(seed) is not int:
            raise ValueError("seed must be an integer or absent")
        self.root, self.ledger = root.resolve(), ledger
        self._plan = InteractionEventPlan.model_validate(plan)
        self._seed = seed
        self._limit = max_billable_calls_per_arm
        if backend.root != self.root:
            raise ValueError("backend and trial must use the same experiment root")
        primary = _identity(backend)
        trial_key = _digest(trial_id, *primary[:2])
        self._steps: dict[str, RunStep] = {}
        self._identities = {}
        self._request_ids = {}
        declared = []
        billable = Counter()
        for step in _default_steps() if steps is None else steps:
            TypeAdapter(Id).validate_python(step.step_id)
            TypeAdapter(Arm).validate_python(step.arm)
            TypeAdapter(Track).validate_python(step.track)
            if step.step_id in self._steps or (step.track == "merged") != (step.arm == "coupled_merged"):
                raise ValueError("duplicate step ID or a track outside its experimental arm")
            if step.keyframe_at is not None and (type(step.keyframe_at) is not int
                                                 or not 0 <= step.keyframe_at < plan.spec.total_frames):
                raise ValueError("keyframe placement must lie within the event")
            adapter = step.backend if step.backend is not None else backend
            if adapter.root != self.root:
                raise ValueError("step backend belongs to another experiment root")
            step = replace(step, backend=adapter, anchors_from=tuple(step.anchors_from), after=tuple(step.after))
            dependencies = (*step.anchors_from, *step.after)
            if len(set(dependencies)) != len(dependencies) or any(
                dep not in self._steps or self._steps[dep].arm != step.arm for dep in dependencies
            ):
                raise ValueError("dependencies must be distinct earlier steps in the same arm")
            if step.anchors_from and (step.arm not in ("coupled_dual_track", "coupled_merged")
                                      or any(self._steps[dep].keyframe_at is None for dep in step.anchors_from)):
                raise ValueError("only coupled arms can bind declared keyframe outputs")
            identity = _identity(adapter)
            billable[step.arm] += int(identity[2])
            key = "coip-" + _digest(trial_key, step.step_id, step.arm, step.track, *identity[:2])
            self._steps[step.step_id] = step
            self._identities[step.step_id] = identity
            self._request_ids[step.step_id] = key
            declared.append({"step_id": step.step_id, "request_id": key, "arm": step.arm, "track": step.track,
                             "backend": identity, "keyframe_at": step.keyframe_at,
                             "anchors_from": step.anchors_from, "after": step.after})
        if not declared or max(billable.values()) > max_billable_calls_per_arm:
            raise ValueError("empty trial or declared operations exceed the common per-arm budget")
        file = ledger.file.resolve()
        locator = file.relative_to(self.root) if file.is_relative_to(self.root) else file
        manifest = {"version": 1, "trial_id": trial_id, "primary": primary, "base_plan": self.plan.fingerprint(),
                    "seed": seed, "max_billable_calls_per_arm": max_billable_calls_per_arm, "steps": declared,
                    "ledger": locator.as_posix()}
        self._freeze(trial_key, manifest)

    @property
    def plan(self) -> InteractionEventPlan:
        return self._plan

    def _freeze(self, trial_key: str, manifest: dict) -> None:
        # This table binds the study design only. M0 is the sole ledger of actual drawing submissions.
        serialized = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with closing(sqlite3.connect(inside(self.root, self.root / "coip-runs.sqlite3"), timeout=10)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS trials (id TEXT PRIMARY KEY, manifest TEXT NOT NULL)")
            row = db.execute("SELECT manifest FROM trials WHERE id=?", (trial_key,)).fetchone()
            if row is None:
                self.ledger.record_plan(self.plan, self.root)
                with db:
                    db.execute("INSERT INTO trials VALUES(?,?) ON CONFLICT(id) DO NOTHING", (trial_key, serialized))
                row = db.execute("SELECT manifest FROM trials WHERE id=?", (trial_key,)).fetchone()
            if row[0] != serialized:
                raise LedgerConflict("trial already bound to another plan, seed, budget, ledger or sequence")
        if self.ledger.plan(manifest["base_plan"]) != self.plan:
            raise LedgerConflict("the motion ledger's registered plan differs from the trial")

    def _with_anchors(self, step: RunStep) -> InteractionEventPlan:
        if not step.anchors_from:
            return self.plan
        snapshot = self.plan.model_dump()
        keys = {k["frame"]: k for k in snapshot["choreography"]["keyframe_specs"]}
        for name in step.anchors_from:
            producer = self._steps[name]
            result = self.ledger.result(self._request_ids[name])
            if result is None or len(result.raw_frames) != 1:
                raise ValueError("keyframe input requires exactly one original result frame")
            if (result.width, result.height) != (self.plan.spec.stage_width, self.plan.spec.stage_height):
                raise ValueError("keyframe needs explicit registration on the shared stage")
            field = producer.track + "_image"
            k = keys.setdefault(producer.keyframe_at, {"frame": producer.keyframe_at})
            ref = result.raw_frames[0]
            if k.get(field) is not None and FileRef.model_validate(k[field]) != ref:
                raise ValueError("conflicting materialized images for the same keyframe and track")
            k[field] = ref.model_dump()
        snapshot["choreography"]["keyframe_specs"] = [k for _, k in sorted(keys.items())]
        derived = InteractionEventPlan.model_validate(snapshot)
        try:
            self.ledger.plan(derived.fingerprint())
        except LedgerConflict:
            self.ledger.record_plan(derived, self.root)
        return derived

    def preview(self) -> tuple[StepStatus, ...]:
        """Compile eligible arm projections, including actual backend condition reports, without submission."""
        statuses = {}
        for name, step in self._steps.items():
            key = self._request_ids[name]
            if _identity(step.backend) != self._identities[name]:
                raise LedgerConflict("step backend settings changed after trial registration")
            waiting = [statuses[dep] for dep in (*step.anchors_from, *step.after) if statuses[dep].state != "completed"]
            if waiting:
                blocked = any(p.state in ("reserved", "unknown", "failed", "unsupported", "blocked") for p in waiting)
                statuses[name] = StepStatus(name, key, "blocked" if blocked else "waiting_for_inputs",
                                            detail=", ".join(f"{p.step_id}={p.state}" for p in waiting))
                continue
            try:
                plan = self._with_anchors(step)
                req = plan.for_track(request_id=key, arm=step.arm, track=step.track, seed=self._seed)
                history = self.ledger.history(key)
                # Only unsubmitted work uses today's compiler. Recovery and polling use the actual wire conditions.
                compiled = (self.ledger.request(key) if history else
                            CompiledRequest.model_validate(step.backend.compile_request(req)))
            except LedgerConflict:
                raise
            except (ValueError, OSError) as exc:
                statuses[name] = StepStatus(name, key, "unsupported", detail=str(exc))
                continue
            if (compiled.request != req or (compiled.condition_report.backend_name, compiled.backend_variant)
                    != self._identities[name][:2]):
                raise LedgerConflict("adapter changed its arm projection or compiled for another backend")
            receipt = history[-1] if history else None
            state = receipt.state if receipt else ("authorization_required" if self._identities[name][2] else "ready")
            statuses[name] = StepStatus(name, key, state, compiled, receipt)
        return tuple(statuses.values())

    def advance(self, *, approvals: Collection[str] = (), poll: bool = True) -> tuple[StepStatus, ...]:
        """One pass over currently eligible operations, at most one poll per job. No automatic retry."""
        preview = self.preview()
        tokens = set(approvals)
        if not tokens.issubset({row.approval_token for row in preview if row.compiled}):
            raise PermissionError("approval does not match an eligible compiled operation in this trial")
        updated = []
        for row in preview:
            backend = self._steps[row.step_id].backend
            approved = row.approval_token in tokens
            if row.state == "ready" or (row.state == "authorization_required" and approved):
                try:
                    receipt = backend.submit(row.compiled, self.ledger, authorized=approved)
                except SubmissionDeferred as exc:
                    updated.append(replace(row, state="waiting_for_capacity", detail=str(exc)))
                    continue
                row = replace(row, state=receipt.state, receipt=receipt)
            if poll and row.state == "submitted":
                try:
                    receipt = backend.refresh(row.compiled, self.ledger)
                except LedgerConflict:
                    raise
                except (OSError, ValueError, RuntimeError):
                    # A failed read leaves the original submitted job available for the next explicit pass.
                    row = replace(row, detail="poll_interrupted")
                else:
                    row = replace(row, state=receipt.state, receipt=receipt)
            updated.append(row)
        return tuple(updated)

    def submission_proof(self, step_id: str) -> FileRef:
        """Read the adapter's original acknowledgement, without making a submission."""
        row = next(item for item in self.preview() if item.step_id == step_id)
        if not row.compiled or not row.receipt:
            raise LedgerConflict("No original reservation")
        return self._steps[step_id].backend.submission_proof(row.compiled)

    def usage(self) -> dict[Arm, ArmUsage]:
        """A reservation consumes its slot even after uncertain acceptance. Count reported USD once per job."""
        report = {}
        for arm in dict.fromkeys(step.arm for step in self._steps.values()):
            names = [name for name, step in self._steps.items() if step.arm == arm and self._identities[name][2]]
            costs = []
            for name in names:
                key = self._request_ids[name]
                history = self.ledger.history(key)
                if not history:
                    continue
                receipt = history[-1]
                if receipt.state == "completed":
                    costs.append(self.ledger.result(key).cost_usd)
                elif receipt.failure_evidence:
                    costs.append(receipt.failure_evidence.cost_usd)
                else:
                    costs.append(None)
            report[arm] = ArmUsage(self._limit, len(names), len(costs), fsum(c for c in costs if c is not None),
                                   costs.count(None))
        return report
