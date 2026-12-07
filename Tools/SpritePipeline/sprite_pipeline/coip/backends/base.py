"""Adapters receive only the inputs visible to their experimental arm."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Literal, Self

from pydantic import model_validator

from ..contracts import (BackendCapabilities, BackendRequest, BackendResult, CompiledRequest,
                         Contract, FailureEvidence, FileRef, Text)
from ..ledger import ExperimentLedger, LedgerConflict, Receipt


class PollResult(Contract):
    job_id: Text
    status: Literal["pending", "succeeded", "failed"]
    raw_output: FileRef | None = None  # Sanitized local output manifest, including frame order.
    failure_evidence: FailureEvidence | None = None

    @model_validator(mode="after")
    def has_completed_output(self) -> Self:
        if (self.status == "succeeded") != (self.raw_output is not None):
            raise ValueError("only a successful poll has an output manifest")
        if self.failure_evidence is not None and self.status != "failed":
            raise ValueError("failure evidence belongs to a failed poll")
        return self


class SubmissionRejected(Exception):
    """Use only for a definitive rejection before the provider accepted the job."""


class MotionBackend(ABC):
    max_in_flight: int | None = None

    def __init__(self, root: Path):
        self.root = root.resolve()

    @abstractmethod
    def capabilities(self) -> BackendCapabilities: ...

    @property
    @abstractmethod
    def variant(self) -> str:
        """Stable identity covering the adapter, model and all output-affecting settings."""

    @abstractmethod
    def compile_request(self, request: BackendRequest) -> CompiledRequest: ...

    @abstractmethod
    def _submit(self, compiled: CompiledRequest) -> str: ...

    @abstractmethod
    def poll(self, job_id: str) -> PollResult: ...

    @abstractmethod
    def normalize_output(self, raw: PollResult, compiled: CompiledRequest) -> BackendResult: ...

    def _check_backend(self, compiled: CompiledRequest) -> None:
        if compiled.condition_report.backend_name != self.capabilities().name or compiled.backend_variant != self.variant:
            raise LedgerConflict("compiled request belongs to another backend configuration")

    def submit(self, compiled: CompiledRequest, ledger: ExperimentLedger, *, authorized: bool = False) -> Receipt:
        self._check_backend(compiled)
        receipt, owner = ledger.reserve(compiled, allow_new=not self.capabilities().billable or authorized is True,
                                        max_in_flight=self.max_in_flight)
        if not owner:
            return receipt
        key = compiled.request.request_id
        try:
            for ref in compiled.request.files():
                ref.verify(self.root)
        except (OSError, ValueError):
            return ledger.failed(key, "invalid_input")
        try:
            job_id = self._submit(compiled)
        except SubmissionRejected:
            return ledger.failed(key, "provider_rejected")
        except Exception:
            # A timeout, disconnect or malformed reply can happen after acceptance.
            return ledger.unknown(key)
        if not isinstance(job_id, str) or not job_id.strip():
            return ledger.unknown(key)
        return ledger.submitted(key, job_id)

    def refresh(self, compiled: CompiledRequest, ledger: ExperimentLedger) -> Receipt:
        """Poll exactly the saved job. A poll error leaves its existing receipt recoverable."""
        self._check_backend(compiled)
        receipt, _ = ledger.reserve(compiled, allow_new=False)
        if receipt.state != "submitted":
            return receipt
        raw = self.poll(receipt.job_id)
        if raw.job_id != receipt.job_id:
            raise LedgerConflict("poll returned an unrelated provider job")
        if raw.status == "pending":
            return receipt
        if raw.status == "failed":
            return ledger.failed(receipt.request_id, "job_failed", evidence=raw.failure_evidence, root=self.root)
        result = self.normalize_output(raw, compiled)
        if result.request_id != receipt.request_id or result.provider_job_id != receipt.job_id:
            raise LedgerConflict("normalized output belongs to another submission")
        return ledger.complete(result, self.root)
