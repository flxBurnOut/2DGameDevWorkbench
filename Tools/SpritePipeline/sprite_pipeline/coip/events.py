"""Durable Forge interaction events. Reads cannot submit, retry or spend credits."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Literal
from zipfile import BadZipFile

from PIL import Image
from pydantic import Field, StrictBool, StrictInt, ValidationError

from ..errors import ConflictError, NotFoundError, ValidationHarnessError
from ..jsonio import atomic_write_json, inside, read_json, sha256_file, windows_io_path
from . import event_video as video
from .event_delivery import inspect_delivery, publish, reading_frames
from .event_stage import EventSpec, Input, References, stage_images, stage_preview
from .ledger import LedgerConflict


class Command(Input):
    operation: Literal["reference", "preview", "freeze", "invalidate", "submit", "get", "list",
                       "poll", "recover", "playback", "sample"]
    id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    revision: StrictInt | None = Field(default=None, ge=0)
    role: Literal["actor", "prop", "terminal", "surface_reference"] | None = None
    png: str | None = Field(default=None, max_length=12*1024*1024)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    spec: EventSpec | None = None
    approval: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    authorized: StrictBool = False
    sample: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",",":"), allow_nan=False).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def fingerprint(record):
    fields = {k:record[k] for k in ("id","revision","spec","request","anchors","fixture")}
    if "geometry_version" in record:
        if record["geometry_version"] != 2:
            raise ConflictError("无法识别事件的几何快照版本")
        fields.update(geometry_version=2, preview=record["preview"])
    return digest(fields)


def directory(root, identity):
    if not identity or not re.fullmatch("[a-f0-9]{32}", identity):
        raise ValueError("交互事件编号无效")
    return inside(root, root / identity)


class Events:
    def __init__(self, service):
        self.service = service
        self.root = windows_io_path(service.settings.data_root / "coip" / "events")

    @property
    def refs(self):
        # Listing already published events must not need the editing service.
        return References(self.service)

    def record(self, identity):
        path = directory(self.root, identity) / "event.json"
        if not path.is_file():
            raise NotFoundError("未找到交互事件")
        row = read_json(path)
        if row["id"] != identity or row["approval"] != fingerprint(row):
            raise ConflictError("交互事件记录校验失败")
        return row

    def save(self, row):
        row["updatedAt"] = now()
        atomic_write_json(directory(self.root, row["id"]) / "event.json", row)

    def rows(self):
        for path in self.root.glob("*/event.json"):
            try:
                yield self.record(path.parent.name)
            except (KeyError, TypeError, ValueError, OSError, ConflictError, NotFoundError):
                continue

    def path(self, row):
        folder = directory(self.root, row["id"])
        return inside(folder, folder / str(row["revision"]))

    def public(self, row):
        result = dict(row)
        if row["state"] != "frozen":
            result.pop("approval", None)
        result["viewPath"] = "/tools/interaction-event?event=" + row["id"]
        return result

    def _fixture(self, spec):
        if not spec.sample:
            return None, None
        folder, frozen = video.sample_data(spec.sample, self.refs)
        if spec != EventSpec.model_validate(frozen):
            raise ConflictError("当前输入已与归档样例不同，请使用新事件或重新选择样例")
        return folder, sha256_file(folder / "sample.json")

    def freeze(self, cmd, identity, previous):
        if not cmd.spec or (previous and previous["state"] not in ("draft", "frozen")):
            raise ConflictError("只能冻结未提交的事件")
        images, preview = stage_preview(self.refs, cmd.spec)
        if not preview["valid"] or not images:
            raise ValueError(preview["message"])
        fixture, fixture_hash = self._fixture(cmd.spec)
        revision = (previous["revision"] if previous else 0) + 1
        root = directory(self.root, identity) / str(revision)
        # A pre-submission crash may have left a partial revision. Never reuse its approval.
        while root.exists():
            revision += 1
            root = root.parent / str(revision)
        root.mkdir(parents=True)
        for key, image in images.items():
            image.save(root / (key + ".png"))
        snapshot = cmd.spec.model_dump(mode="json")
        request = video.prepare(root, identity, cmd.spec, images, preview, fixture)
        row = dict(id=identity, revision=revision, state="frozen", geometry_version=2,
                   spec=snapshot, preview=preview, request=request,
                   anchors={k:sha256_file(root / (k+".png")) for k in images}, fixture=fixture_hash,
                   createdAt=previous["createdAt"] if previous else now(), receipt=None, result=None)
        row["approval"] = fingerprint(row)
        self.save(row)
        return self.public(row)

    def _legacy_geometry(self, row, *, before_submit):
        """A v1 approval binds the spec and anchor PNGs but not the derived preview."""
        spec = EventSpec.model_validate(row["spec"])
        try:
            if before_submit:
                images, current = stage_preview(self.refs, spec)
                if not current["valid"]:
                    raise ValueError("旧版预检与当前输入不兼容")
                for report in row["request"].get("orientation", []):
                    if any(report.get(k) != current["orientation"].get(k)
                           for k in ("status", "expected_force", "expected_rotation")):
                        raise ValueError("旧版受力见证已变化")
            else:
                # A wording change must not invalidate an accepted job.
                images, current = stage_images(self.refs, spec)
        except (ConflictError, NotFoundError, ValidationHarnessError) as exc:
            raise ValueError("旧版几何缺少可核对的参考图") from exc
        for key in ("ground", "pivot", "offsets", "kinematics"):
            # The earliest events have no kinematics. Recompute from the bound
            # inputs below, and never overwrite the old receipt or approval.
            if key == "kinematics" and key not in row["preview"]:
                continue
            if digest(current.get(key)) != digest(row["preview"].get(key)):
                raise ValueError("旧版几何快照已变化")
        # _bound and publish also check the frozen PNG hashes. Compare rendered
        # pixels here so encoder version differences cannot block recovery.
        for name in row["anchors"]:
            with Image.open(self.path(row) / (name + ".png")) as frozen:
                actual = images[name].convert("RGBA")
                if actual.size != frozen.size or actual.tobytes() != frozen.convert("RGBA").tobytes():
                    raise ValueError("旧版锚图与重算几何不一致")
        return current

    def _bound(self, row):
        spec = EventSpec.model_validate(row["spec"])
        if "geometry_version" not in row:
            try:
                self._legacy_geometry(row, before_submit=True)
            except (ValueError, KeyError) as exc:
                raise ConflictError("旧版几何预览已变化，请重新冻结") from exc
        for binding in (spec.actor, spec.prop, spec.terminal, spec.surface_reference):
            if binding:
                self.refs.resolve(binding)
        _, fixture_hash = self._fixture(spec)
        if row["fixture"] != fixture_hash or row["request"]["offline"] != video.offline():
            raise ConflictError("本机后端或样例已变更，请重新确认")
        for name, sha in row["anchors"].items():
            if sha256_file(self.path(row) / (name+".png")) != sha:
                raise ConflictError("冻结图已变化，请重新确认")

    def advance(self, cmd, row):
        if row["approval"] != fingerprint(row):
            raise ConflictError("交互事件记录校验失败")
        root, request = self.path(row), row["request"]
        state = row["state"]
        if cmd.operation == "submit":
            if (state != "frozen" or not cmd.authorized or cmd.approval != row["approval"]
                    or cmd.spec is None or cmd.spec.model_dump(mode="json") != row["spec"]):
                raise ConflictError("必须明确授权当前版本、输入和预算对应的唯一请求")
            self._bound(row)
            step, _, _ = video.current(root, row["id"])
            if step.state != "authorization_required" or step.approval_token != request["approval_token"]:
                raise ConflictError("该笔已有回执或条件已变化，请恢复原作业")
            # Persist this guard before the POST. An interrupted write may only be reconciled.
            row["state"] = "unknown"
            row["receipt"] = dict(request_id=step.request_id, state="unknown", job_id=None)
            self.save(row)
            action = "submit"
            args = ["--approve", request["approval_token"]]
        else:
            if state not in ("submitted", "unknown", "processing", "attention_required"):
                return self.public(row)
            if state == "unknown":
                if cmd.operation != "recover":
                    return self.public(row)
                try:
                    recovered = video.reconcile(root, row["id"])
                except (FileNotFoundError, ValueError, LedgerConflict):
                    recovered = None
                if not recovered or recovered.state in ("authorization_required", "reserved", "unknown"):
                    return self.public(row)
            action, args = "poll", []
        try:
            output = video.execute(root, action, row["id"], args)
        except (OSError, RuntimeError, ValueError):
            row["message"] = "请求未确认，请按原回执恢复。" if action == "submit" else "查询中断，请继续查询原作业。"
            row["receipt"] = {**(row.get("receipt") or {}), "interrupted": True, "hint": row["message"]}
            self.save(row)
            return self.public(row)
        step, = output["steps"]
        if step["request_id"] != request["request_id"]:
            raise ConflictError("原请求编号不匹配")
        row["receipt"] = {k:step.get(k) for k in ("request_id","state","job_id","hint")}
        row["receipt"]["interrupted"] = step.get("detail") == "poll_interrupted"
        row["state"] = {"reserved":"unknown","completed":"processing"}.get(step["state"], step["state"])
        row["message"] = {
            "submitted": "原作业已受理，可随时返回制作记录查看。",
            "unknown": "未能确认是否受理。仅凭原始回执恢复，不会重新提交。",
            "processing": "视频已取回，正在本机处理。",
        }.get(row["state"], step.get("hint"))
        if row["receipt"]["interrupted"]:
            row["message"] = step.get("hint") or "查询中断，请恢复原作业。"
        self.save(row)
        if row["state"] == "processing":
            try:
                replay = None
                if row["fixture"]:
                    replay = video.samples().get(row["spec"]["sample"])
                    if not replay or sha256_file(replay/"sample.json") != row["fixture"]:
                        raise ConflictError("离线回放样例已变化")
                    for name, key in read_json(replay/"sample.json")["hashes"].items():
                        if sha256_file(inside(replay, replay/name)) != key:
                            raise ConflictError("回放文件已变化")
                verified = row
                if "geometry_version" not in row:
                    verified = {**row, "preview": self._legacy_geometry(row, before_submit=False)}
                row["result"] = publish(root, verified, replay)
                row["state"], row["message"] = "completed", None
            except (OSError, ValueError, KeyError, BadZipFile, RuntimeError) as exc:
                row["state"] = "attention_required"
                row["message"] = f"原片已保存，交付未完成（{type(exc).__name__}）。仅可恢复本机处理。"
            self.save(row)
        return self.public(row)

    def handle(self, cmd: Command):
        op = cmd.operation
        if op == "list":
            items = [dict(id=r["id"], revision=r["revision"], title=r["spec"]["intent"],
                          state=r["state"], updatedAt=r["updatedAt"]) for r in self.rows()]
            return dict(items=sorted(items,key=lambda r:r["updatedAt"],reverse=True), offline=video.offline(),
                        samples=[dict(id=k,title=read_json(folder/"sample.json")["title"])
                                 for k,folder in video.samples().items()])
        if op == "sample":
            return EventSpec.model_validate(video.sample_data(cmd.sample,self.refs)[1]).model_dump(mode="json")
        if op == "reference":
            if not cmd.role or bool(cmd.png) == bool(cmd.sha256):
                raise ValueError("请选择一张角色或物件参考图")
            key = cmd.sha256 or self.refs.put(base64.b64decode(cmd.png, validate=True))
            return self.refs.describe(key, cmd.role)
        if op == "preview":
            if not cmd.spec:
                raise ValueError("预览缺少事件输入")
            return stage_preview(self.refs, cmd.spec)[1]
        identity = cmd.id or (uuid.uuid4().hex if op == "freeze" else None)
        folder = directory(self.root, identity)
        if op == "get":
            row = self.record(identity)
            if row["state"] == "frozen":
                try:
                    self._bound(row)
                except (ConflictError, ValueError, OSError):
                    row.update(state="stale", message="参考图、结构或后端已变化，请重新冻结。")
            return self.public(row)
        if op == "playback":
            row = self.record(identity)
            path = self.file(row,"package")
            measurements = read_json(self.file(row, "measurements"))
            contract, _, media = inspect_delivery(path, playback=True, measurements=measurements)
            report = (measurements.get("interaction_quality") or {}).get("interruption")
            if report and not row.get("fixture"):
                media["reading_frames"] = reading_frames(path.parent, report, contract["stage"]["size"])
            return dict(**media, measurements=measurements)
        with self.service.store.global_lock("event-"+identity, timeout_seconds=2):
            previous = self.record(identity) if (folder/"event.json").exists() else None
            if cmd.revision != (previous["revision"] if previous else 0):
                raise ConflictError("该事件已在其他窗口更新，请重新读取")
            if op == "freeze":
                return self.freeze(cmd, identity, previous)
            if not previous:
                raise NotFoundError("未找到交互事件")
            if op == "invalidate":
                if previous["state"] not in ("draft","frozen"):
                    raise ConflictError("当前事件已经提交")
                previous["state"] = "draft"
                self.save(previous)
                return self.public(previous)
            return self.advance(cmd, previous)

    def asset(self, row):
        result = row["result"]
        return dict(id="event:"+row["id"], title=row["spec"]["intent"], kind="event",
                    eventId=row["id"], status="exported", statusLabel="双轨已交付" if result["verdict"] == "PASS_DUAL_TRACK" else "合体降级",
                    createdAt=row["createdAt"],updatedAt=row["updatedAt"],availability="available",
                    width=result["stage"]["size"][0],height=result["stage"]["size"][1],
                    fps=result["stage"]["fps"],frameCount=len(result["stage"]["source_indices"]),
                    verdict=result["verdict"],previewKind="animation", contentHash=result["sha256"])

    def file(self, row, key):
        if row["state"] != "completed":
            raise ConflictError("交互事件尚未交付")
        for file in row["result"]["files"]:
            if file["key"] == key:
                root = self.path(row)
                path = inside(root, root / file["name"])
                if not path.is_file() or sha256_file(path) != file["sha256"]:
                    raise ConflictError("交付文件与回执不一致")
                return path
        raise NotFoundError("未登记的交互事件文件")

    def detail(self, identity):
        row = self.record(identity)
        if row["state"] != "completed":
            raise NotFoundError("交互事件尚未交付")
        for file in row["result"]["files"]:
            self.file(row, file["key"])
        return {**self.asset(row), "files":row["result"]["files"], "stage":row["result"]["stage"],
                "reasons":row["result"]["reasons"]}


def create_event_router(service):
    from fastapi import APIRouter
    router = APIRouter()
    events = Events(service)

    @router.post("/v1/interaction-events")
    def command(body: Command):
        try:
            if (
                body.spec is not None
                and body.spec.interaction is not None
                and body.spec.interaction.sampling == "rd_variable_hold"
            ):
                raise ValueError("离线研究变拍采样仅限研究路径使用，普通 HTTP 接口不受理")
            return {"ok": True, "data": events.handle(body)}
        except LedgerConflict as exc:
            raise ConflictError("事件账本与本次操作不匹配") from exc
        except ValidationError as exc:
            raise ValidationHarnessError("事件输入或锚点无效") from exc
        except ValueError as exc:
            raise ValidationHarnessError(str(exc)) from exc

    return router
