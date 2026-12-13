"""One receipted TokenHub multimodal chat call. Planning precedes the motion ledger's first plan."""
from __future__ import annotations

import base64
from contextlib import closing
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Literal, TypeVar

import httpx
from PIL import Image
from pydantic import BaseModel, TypeAdapter

from ..collaboration.model_config import ModelProfile, ModelRegistry
from ..jsonio import inside
from ..providers.base import DEFAULT_MAX_IMAGE_BYTES, normalize_image_bytes
from ..settings import HarnessSettings
from ..vision_review import PROVIDERS
from .contracts import Contract, Count, FileRef, Hash, Id
from .ledger import LedgerConflict


T = TypeVar("T", bound=BaseModel)
_DEFAULT_MODEL = "kimi-k3.1-pro"
_LEGACY_MODEL = "minimax-m4"
_KNOWN_IMAGE_MODELS = {_DEFAULT_MODEL, _LEGACY_MODEL, "kimi-k2.8-preview", "glm-5.3-flash", "glm-5.3-flashx",
                      "hy-vision-2.0-instruct"}
_ENDPOINT = PROVIDERS["hunyuan"]["endpoint"]
_MAX_RESPONSE = 4 * 1024 * 1024


def _hash_json(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class VLMReceipt(Contract):
    request_id: Id
    input_sha256: Hash
    model: str
    source: Literal["mock", "tokenhub"]
    state: Literal["reserved", "completed", "failed", "unknown"]
    reason: str | None = None
    provider_id: str | None = None
    response_model: str | None = None
    prompt_tokens: Count | None = None
    completion_tokens: Count | None = None
    cost_usd: float | None = None
    output_sha256: Hash | None = None


class VLMCallError(RuntimeError):
    def __init__(self, receipt: VLMReceipt):
        self.receipt = receipt
        super().__init__(f"VLM request {receipt.request_id}: {receipt.state} ({receipt.reason or 'already reserved'})")


def _database(root: Path) -> sqlite3.Connection:
    db = sqlite3.connect(inside(root, root / "coip-vlm.sqlite3"), timeout=10)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY, input TEXT NOT NULL, receipt TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS outcomes (
        id TEXT PRIMARY KEY REFERENCES reservations(id), receipt TEXT NOT NULL, output TEXT)""")
    return db


def _saved(db: sqlite3.Connection, request_id: str):
    return db.execute("""SELECT COALESCE(o.receipt,r.receipt), o.output FROM reservations r
                         LEFT JOIN outcomes o ON o.id=r.id WHERE r.id=?""", (request_id,)).fetchone()


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous duplicate JSON key")
    return obj


def _answer(reply: dict) -> str:
    choices = reply.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError("expected one chat completion")
    choice = choices[0]
    message = choice.get("message")
    if (choice.get("finish_reason") != "stop" or not isinstance(message, dict)
            or message.get("role", "assistant") != "assistant" or message.get("refusal")
            or message.get("tool_calls") or message.get("function_call") or not isinstance(message.get("content"), str)):
        raise ValueError("expected a complete structured assistant answer")
    return message["content"]


def _invalid_constant(token: str) -> None:
    raise ValueError(f"invalid JSON number: {token}")


def _validate_answer(output: str, model: str, response_type: type[T], context: dict | None) -> T:
    if model == _LEGACY_MODEL:
        # M4 has no response_format. Only remove one pair of complete outer fence lines.
        first, _, rest = output.strip(" \t\r\n").partition("\n")
        if first.rstrip(" \t\r").lower() in ("```json", "```"):
            body, newline, last = rest.rpartition("\n")
            if newline and last.strip(" \t\r") == "```":
                output = body
    json.loads(output, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
    return response_type.model_validate_json(output, strict=True, context=context)


def _metadata(reply: dict) -> dict:
    """Keep only documented scalar receipt fields, never provider diagnostics or image data."""
    result = {}
    for field, name in (("id", "provider_id"), ("model", "response_model")):
        value = reply.get(field)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,191}", value):
            result[name] = value
    usage = reply.get("usage")
    if isinstance(usage, dict):
        for field in ("prompt_tokens", "completion_tokens"):
            value = usage.get(field)
            if type(value) is int and value >= 0:
                result[field] = value
    cost = reply.get("cost_usd", usage.get("cost_usd", usage.get("usd")) if isinstance(usage, dict) else None)
    if type(cost) in (int, float) and 0 <= cost <= sys.float_info.max:
        result["cost_usd"] = cost
    return result


def _image_part(root: Path, ref: FileRef) -> dict:
    if inside(root, root / ref.path).stat().st_size > DEFAULT_MAX_IMAGE_BYTES:
        raise ValueError("VLM reference exceeds the byte limit")
    data = ref.read_bytes(root)
    image = normalize_image_bytes(data, max_width=None, max_height=None, max_pixels=16_777_216)
    with Image.open(BytesIO(data)) as source:
        if getattr(source, "n_frames", 1) != 1:
            raise ValueError("expected a still VLM reference")
    uri = f"data:image/{image.source_format};base64," + base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": uri, "detail": "high"}}


class TokenHubVLM:
    """Use the workbench coordinator profile when settings are supplied; tests inject MockTransport."""
    def __init__(self, profile: ModelProfile | dict | None = None, *, settings: HarnessSettings | None = None,
                 api_key: str | None = None, transport: httpx.MockTransport | None = None):
        if transport is not None and not isinstance(transport, httpx.MockTransport):
            raise TypeError("inject an in-memory MockTransport or use the standard TokenHub transport")
        if profile is None and settings is not None:
            registry = ModelRegistry(settings)
            if registry.path.is_file():
                profile = registry.profile("coordinator")
        if profile is None:
            profile = {"model": _DEFAULT_MODEL, "supports_images": True}
        raw = profile.model_dump(exclude_unset=True) if isinstance(profile, ModelProfile) else profile
        selected = ModelProfile.model_validate(raw)
        if selected.provider != "tokenhub" or selected.model.lower() in ("glm-5.2", "glm-5.3"):
            raise ValueError("expected an image-capable TokenHub model")
        if selected.model not in _KNOWN_IMAGE_MODELS and raw.get("supports_images") is not True:
            raise ValueError("a custom profile must explicitly declare supports_images=true")
        if selected.model == _LEGACY_MODEL:
            if selected.token_parameter == "max_completion_tokens":
                raise ValueError("minimax-m4 uses max_tokens")
            if selected.reasoning_effort != "auto":
                raise ValueError("the TokenHub minimax-m4 profile uses adaptive reasoning; select auto")
        self._profile = selected
        self._settings, self._key, self._transport = settings, api_key, transport

    @property
    def profile(self) -> ModelProfile:
        return self._profile.model_copy(deep=True)

    @staticmethod
    def receipt(root: Path, request_id: str) -> VLMReceipt | None:
        with closing(_database(root)) as db:
            row = _saved(db, request_id)
        return VLMReceipt.model_validate_json(row[0]) if row else None

    def _body(self, root: Path, instructions: str, text: str, images: tuple[tuple[str, FileRef], ...],
              schema: dict) -> dict:
        profile = self._profile
        content = [{"type": "text", "text": text}]
        for role, ref in images:
            content.extend(({"type": "text", "text": role}, _image_part(root, ref)))
        content.append({"type": "text", "text": "Return exactly one JSON object matching this schema. "
                                                + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))})
        token_parameter = profile.token_parameter
        if token_parameter == "auto":
            token_parameter = "max_completion_tokens" if profile.model.startswith("kimi-k3") else "max_tokens"
        body = {"model": profile.model, "stream": False, token_parameter: profile.max_output_tokens,
                "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": content}]}
        if profile.model == _LEGACY_MODEL:
            # M4 always thinks. TokenHub advises against combining this with JSON mode.
            # Keep its reasoning separate and validate only the final answer against the schema.
            body["reasoning_split"] = True
        else:
            body["response_format"] = {"type": "json_object"}
        if profile.reasoning_effort != "auto":
            body["reasoning_effort"] = profile.reasoning_effort
        if profile.model == "hy-vision-2.0-instruct":
            body["temperature"] = 0
        return body

    def _post(self, body: dict, key: str) -> tuple[int, bytes]:
        with httpx.Client(transport=self._transport, timeout=self._profile.timeout_seconds,
                          follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", _ENDPOINT, headers={"Authorization": "Bearer " + key,
                               "Accept-Encoding": "identity"}, json=body) as response:
                if response.status_code != 200:
                    return response.status_code, b""
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("unexpected VLM response encoding")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65_536):
                    if len(data) + len(chunk) > _MAX_RESPONSE:
                        raise ValueError("VLM response exceeds the byte limit")
                    data.extend(chunk)
        return 200, bytes(data)

    def _outcome(self, reservation: VLMReceipt, body: dict, key: str, response_type: type[T],
                 context: dict | None) -> tuple[VLMReceipt, str | None, T | None]:
        try:
            status, data = self._post(body, key)
        except (httpx.HTTPError, ValueError, OSError):
            return reservation.model_copy(update={"state": "unknown", "reason": "submission_unconfirmed"}), None, None
        if status != 200:
            state = "failed" if status in (400, 401, 403, 404, 405, 413, 415, 422, 429) else "unknown"
            return reservation.model_copy(update={"state": state, "reason": f"http_{status}"}), None, None

        meta = {}
        reason = "invalid_response"
        try:
            reply = json.loads(data, object_pairs_hook=_unique_keys)
            if not isinstance(reply, dict):
                raise ValueError("expected a completion envelope")
            meta = _metadata(reply)
            output = _answer(reply)
            meta["output_sha256"] = hashlib.sha256(output.encode()).hexdigest()
            reason = "invalid_structured_output"
            result = _validate_answer(output, reservation.model, response_type, context)
        except (ValueError, TypeError, RecursionError):
            return reservation.model_copy(update={**meta, "state": "failed", "reason": reason}), None, None
        return reservation.model_copy(update={**meta, "state": "completed"}), output, result

    def complete(self, root: Path, *, request_id: str, instructions: str, text: str,
                 images: tuple[tuple[str, FileRef], ...], response_type: type[T],
                 authorized: bool = False, context: dict | None = None) -> T:
        """Reserve one synchronous call, or read its validated original answer on replay."""
        TypeAdapter(Id).validate_python(request_id)
        if not images or len({role for role, _ in images}) != len(images):
            raise ValueError("expected distinctly labelled image inputs")
        schema = response_type.model_json_schema()
        source = "mock" if self._transport is not None else "tokenhub"
        snapshot = {"version": 1, "source": source, "endpoint": _ENDPOINT,
                    "profile": self._profile.model_dump(), "instructions_sha256": _hash_json(instructions),
                    "text_sha256": _hash_json(text), "schema_sha256": _hash_json(schema),
                    "images": [(role, ref.model_dump()) for role, ref in images]}
        reservation = VLMReceipt(request_id=request_id, input_sha256=_hash_json(snapshot),
                                 model=self._profile.model, source=source, state="reserved")
        with closing(_database(root)) as db:
            row = _saved(db, request_id)
            if row is None:
                # Keep historical inputs replayable without permitting new M4 spending.
                if self._transport is None and self._profile.model.casefold() == _LEGACY_MODEL:
                    raise ValueError("minimax-m4 is replay-only for COIP. Select an active vision model.")
                if authorized is not True:
                    raise PermissionError("a new VLM request requires its own authorization")
                body = self._body(root, instructions, text, images, schema)
                key = self._key
                if key is None and self._transport is not None:
                    key = "coip-offline-mock"
                if key is None:
                    key = ModelRegistry(self._settings or HarnessSettings.load()).key("tokenhub")
                if not key:
                    raise ValueError("TokenHub credential is required")
                with db:
                    owner = db.execute("INSERT INTO reservations VALUES(?,?,?) ON CONFLICT(id) DO NOTHING",
                                       (request_id, json.dumps(snapshot), reservation.canonical_json())).rowcount
                if not owner:
                    row = _saved(db, request_id)
            if row is not None:
                receipt = VLMReceipt.model_validate_json(row[0])
                if receipt.request_id != request_id or receipt.input_sha256 != reservation.input_sha256:
                    raise LedgerConflict("VLM request ID already bound to another input or model")
                if receipt.state != "completed":
                    raise VLMCallError(receipt)
                if not isinstance(row[1], str) or hashlib.sha256(row[1].encode()).hexdigest() != receipt.output_sha256:
                    raise LedgerConflict("saved VLM answer differs from the original receipt")
                return _validate_answer(row[1], receipt.model, response_type, context)

            # The reservation is durable before this sole POST. A crash leaves it for inspection.
            receipt, output, result = self._outcome(reservation, body, key, response_type, context)
            with db:
                db.execute("INSERT INTO outcomes VALUES(?,?,?)", (request_id, receipt.canonical_json(), output))
        if result is None:
            raise VLMCallError(receipt)
        return result
