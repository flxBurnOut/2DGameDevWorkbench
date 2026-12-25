"""Replay one measurement record or a directory of paired numeric study CSVs."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from . import Evidence, InterruptionPolicy, Replay, analyze


def _numbers(value):
    return tuple(map(int, value.split()))


def read_study(folder: Path):
    """Read only registered observations and retained-layer measurements, never labels."""
    clips = {}
    with (folder / "inputs.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            rows = clips.setdefault(row["code"], [])
            if int(row["t"]) != len(rows) or (rows and row["pos"] != rows[0]["pos"]):
                raise ValueError("片内帧号不连续或姿态库变化")
            rows.append(row)
    layers = {}
    with (folder / "prop_progress.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["code"] in layers or row["dual"] not in {"0", "1"}:
                raise ValueError("物件图层记录重复或分支无效")
            layers[row["code"]] = row
    if not clips or clips.keys() != layers.keys():
        raise ValueError("观测与物件图层编号不一致")
    for code, rows in clips.items():
        layer = layers[code]
        data = Evidence(position_mpx=_numbers(rows[0]["pos"]),
                        hand_mpx=[int(r["hand"]) if r["hand"] else None for r in rows],
                        gap_mpx=[int(r["gap"]) if r["gap"] else None for r in rows],
                        admitted=[_numbers(r["shared_none"]) for r in rows])
        edge = layer["edge"].split()
        blocked = None
        if layer["dual"] == "0":
            blocked = "merged_only"
        elif len(edge) != len(rows) or int(layer["verified"]) != len(rows) or "?" in edge:
            blocked = "unverified_layer"
        yield code, Replay(evidence=data, source_indices=_numbers(layer["indices"]),
                           retained_mpx=None if blocked else [1000 * int(x) for x in edge],
                           blocked=blocked)


def _reference(path):
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["code"], int(row["budget"]), int(row["eta"]), int(row["delta"])
            if key in result or row.get("error"):
                raise ValueError(f"重复或有误的对照记录 {key}")
            result[key] = row
    return result


def check_study(folder: Path):
    """Check numeric reproducibility, without interpreting agreement as validation."""
    clips = dict(read_study(folder))
    ranges = _reference(folder / "check_interval_cases.csv")
    questions = _reference(folder / "check_query_cases.csv")
    settings = {key[1:] for key in ranges}
    expected = {(code, *config) for config in settings for code in clips}
    if not settings or ranges.keys() != expected or questions.keys() != expected:
        raise ValueError("两份对照表须覆盖全部片段与参数组合")
    decisions, differences = Counter(), []
    for key, row in ranges.items():
        code, budget, hand, gap = key
        policy = InterruptionPolicy(fault_budget=budget, hand_error_mpx=hand, gap_error_mpx=gap)
        clip = clips[code].model_copy(update={"policy": policy})
        report = analyze(clip)
        decisions[report["decision"]] += 1
        if report.get("witness_status") != "complete":
            differences.append(dict(case=key, fields=["incomplete"]))
            continue
        values = dict(decision=report["decision"], lower=report["lower_mpx"], upper=report["upper_mpx"],
                      earliest=report["native_range"][0], latest=report["native_range"][1],
                      slot_first=report["slot_range"][0], slot_last=report["slot_range"][1],
                      slot_exact=int(report["slot_fixed"]))
        checks = dict(irreducible_slot=int("slot" in report["witnesses"]),
                      irreducible_event=int("event" in report["witnesses"]),
                      binary_slot_resolved=int(report["slot_question"] is not None))
        fields = [k for record, actual in ((row, values), (questions[key], checks))
                  for k, v in actual.items() if record[k] != ("" if v is None else str(v))]
        if fields:
            differences.append(dict(case=key, fields=fields))
    return dict(status="experimental", clips=len(clips), settings=len(settings), cases=len(ranges),
                counts=decisions, differences=differences)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="replay JSON, measurements.json or study directory")
    parser.add_argument("--summary", action="store_true", help="omit per-frame evidence and witnesses")
    parser.add_argument("--check-study", action="store_true", help="compare every recorded parameter setting")
    for field in InterruptionPolicy.model_fields:
        parser.add_argument("--" + field.replace("_", "-"), type=int)
    args = parser.parse_args()
    overrides = {k: getattr(args, k) for k in InterruptionPolicy.model_fields if getattr(args, k) is not None}
    try:
        if args.check_study:
            if overrides or not args.input.is_dir():
                parser.error("--check-study requires a study directory with its original settings")
            result = check_study(args.input)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return int(bool(result["differences"]))
        if args.input.is_dir():
            clips = read_study(args.input)
        else:
            raw = json.loads(args.input.read_text(encoding="utf-8"))
            if "interaction_quality" in raw:
                raw = raw["interaction_quality"]["interruption"]["replay"]
            clips = [("clip", Replay.model_validate(raw))]
        results = {}
        for code, clip in clips:
            policy = InterruptionPolicy.model_validate({**clip.policy.model_dump(), **overrides})
            report = analyze(clip.model_copy(update={"policy": policy}))
            if args.summary:
                for key in ("replay", "prefix_mpx", "feasible_poses", "witnesses"):
                    report.pop(key, None)
                report["policy"] = policy.model_dump(mode="json")
            results[code] = report
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(results, ensure_ascii=False, allow_nan=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
