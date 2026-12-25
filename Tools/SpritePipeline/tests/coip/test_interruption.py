"""Independent small oracles for the experimental switch diagnostic."""
from __future__ import annotations

import json
from fractions import Fraction
from functools import lru_cache
from itertools import combinations, combinations_with_replacement, product
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest

from sprite_pipeline.coip.interaction_policy import InteractionPolicy, InterruptionPolicy
from sprite_pipeline.coip.interruption import Evidence, Replay, analyze, travel
from sprite_pipeline.coip.interruption.__main__ import check_study, main, read_study
from sprite_pipeline.coip.interruption.synchronization import question, synchronize


@lru_cache(maxsize=None)
def _pair(units, props):
    """Enumerate assignments of each *individual unit*, including unused ones."""
    if not units or not props:
        return 0
    best = _pair(units[1:], props)
    for i, p in enumerate(props):
        if abs(p - units[0]) <= 1:
            best = max(best, 1 + _pair(units[1:], props[:i] + props[i + 1:]))
    return best


def _prefix(hand, prop, gates):
    def units(values, t):
        result = []
        for i in range(t):
            if gates[i] and values[i] is not None and values[i + 1] is not None:
                peak = max(x for x in values[:i + 1] if x is not None)
                result.extend([i] * max(0, values[i + 1] - peak))
        return tuple(result)

    return [_pair(units(hand, t), units(prop, t)) for t in range(len(prop))]


def _oracle(data, policy):
    """Enumerate complete paths, integer hand intervals and proximity outcomes."""
    n = len(data.admitted)
    hands = [range(x - policy.hand_error_mpx, x + policy.hand_error_mpx + 1)
             if x is not None else [None] for x in data.hand_mpx]
    flags = [[False] if d is None else {d + sign * policy.gap_error_mpx <= 4000 for sign in (-1, 1)}
             for d in data.gap_mpx]
    gates = {tuple(a or b for a, b in zip(v, v[1:])) for v in product(*flags)}
    for path in combinations_with_replacement(range(len(data.position_mpx)), n):
        if sum(q not in row for q, row in zip(path, data.admitted)) > policy.fault_budget:
            continue
        prop = [data.position_mpx[q] for q in path]
        for hand in product(*hands):
            for mask in gates:
                prefix = _prefix(hand, prop, mask)
                cross = next((i for i, x in enumerate(prefix) if x >= data.threshold), n)
                yield path, prefix, cross


def test_all_prefixes_conditioned_times_and_identical_pose_counterexamples():
    rng = Random(4419)
    for _ in range(60):
        n = 4
        hand = [rng.choice([None, 0, 1, 3, 4]) for _ in range(n)]
        data = Evidence(position_mpx=[0, rng.randrange(5), 4],
                        admitted=[[q for q in range(3) if rng.random() < .65] for _ in hand],
                        hand_mpx=hand, gap_mpx=[rng.choice([0, 4000, 5000, None])
                                               if x is not None else None for x in hand])
        policy = InterruptionPolicy(fault_budget=rng.randrange(3), hand_error_mpx=rng.randrange(2),
                                    gap_error_mpx=1)
        slots = rng.choice([2, 4])
        worlds = list(_oracle(data, policy))
        actual = travel.solve(data, policy, slots)
        if not worlds:
            assert actual is None
            continue
        assert actual.prefix == [(min(v), max(v)) for v in zip(*(prefix for _, prefix, _ in worlds))]
        for t, row in enumerate(actual.conditioned):
            by_pose = {}
            for path, _, cross in worlds:
                by_pose.setdefault(path[t], set()).add(cross)
            assert row == {q: (min(v), max(v)) for q, v in by_pose.items()}
        for kind in ("slot", "event"):
            by_path = {}
            for path, _, cross in worlds:
                outcome = cross < n if kind == "event" else travel.display_slot(cross, n, slots)
                by_path.setdefault(path, set()).add(outcome)
            assert (kind in actual.witnesses) == any(len(v) > 1 for v in by_path.values())
            if kind not in actual.witnesses:
                continue
            w = actual.witnesses[kind]
            assert len(by_path[w["pose_indices"]]) > 1
            assert w["lower_mpx"] < data.threshold <= w["upper_mpx"]
            for key, bound, delta in (("low", "lower", 1), ("high", "upper", -1)):
                xs = w[key + "_hand_mpx"]
                assert all((v is None and x is None) or abs(v - x) <= policy.hand_error_mpx
                           for x, v in zip(hand, xs))
                close = [x is not None and x + delta <= 4000 for x in data.gap_mpx]
                mask = [a or b for a, b in zip(close, close[1:])]
                prop = [data.position_mpx[q] for q in w["pose_indices"]]
                assert _prefix(xs, prop, mask)[w["through"]] == w[bound + "_mpx"]


def example():
    return Replay(evidence=Evidence(position_mpx=[0, 3000, 15000],
                                    admitted=[[0]] * 12 + [[2]] * 13,
                                    hand_mpx=[0] * 12 + [9000] * 13, gap_mpx=[4000] * 25),
                  policy=InterruptionPolicy(fault_budget=0, hand_error_mpx=0, physics_hz=120),
                  source_indices=[0, 3, 7, 10, 14, 17, 21, 24],
                  retained_mpx=[0] * 11 + [3000] + [15000] * 13)


def test_legacy_hash_opt_in_and_strict_validation():
    plain = InteractionPolicy(version=1, contact=(.25, .75), send_timing=True)
    assert "interruption" not in plain.model_dump(mode="json")
    assert plain.fingerprint() == InteractionPolicy(**plain.model_dump(), interruption=None).fingerprint()
    active = InteractionPolicy(**plain.model_dump(), interruption={})
    assert active.cue() == plain.cue()
    assert active.fingerprint() != plain.fingerprint()
    assert active.interruption.physics_hz == 60
    for patch in (dict(physics_hz=True), dict(fault_budget=3), dict(hand_error_mpx=-1),
                  dict(gap_error_mpx=1.1), dict(max_lag_ms=1001), dict(auto_apply=True)):
        with pytest.raises(ValueError):
            InterruptionPolicy(**patch)
    body = example().evidence.model_dump()
    for patch in (dict(position_mpx=[3, 2, 4]), dict(position_mpx=[0, 0]),
                  dict(admitted=[[0, 0]] * 25), dict(admitted=[[3]] * 25),
                  dict(hand_mpx=[None] * 25), dict(hand_mpx=[True] * 25), dict(gap_mpx=[0])):
        with pytest.raises(ValueError):
            Evidence(**{**body, **patch})


def test_suffix_budget_missing_hands_and_precision():
    # The initially admitted high pose cannot be extended without a second fault.
    data = Evidence(position_mpx=[0, 10], admitted=[[1], [0], [0], [1]],
                    hand_mpx=[0, 10, None, 20], gap_mpx=[0, 0, None, 0])
    assert travel.solve(data, InterruptionPolicy(fault_budget=0), 8) is None
    world = travel.solve(data, InterruptionPolicy(hand_error_mpx=0), 8)
    assert world.conditioned[0].keys() == {0}
    assert world.prefix[-1] == (0, 0)
    repeated = Evidence(position_mpx=[0, 10], admitted=[[0], [0], [0], [0], [1]],
                        hand_mpx=[10, None, 0, 6, 11], gap_mpx=[0, None, 0, 0, 0])
    assert travel.solve(repeated, InterruptionPolicy(fault_budget=0, hand_error_mpx=0), 8).prefix[-1] == (1, 1)
    # A missing hand cannot mint a new increment, a missing target cannot erase hand history.
    uncertain = Evidence(position_mpx=[0, 4], admitted=[[0], [1]], hand_mpx=[0, 4],
                         gap_mpx=[None, 4000])
    result = travel.solve(uncertain, InterruptionPolicy(fault_budget=0, hand_error_mpx=0, gap_error_mpx=1), 8)
    assert result.prefix[-1] == (0, 4)
    assert result.witnesses["event"]["pose_indices"] == (0, 1)


def test_question_guarantees_both_answers_for_the_entire_reported_margin():
    # The middle coordinate can legitimately produce either answer under noise.
    rows = [{0: (1, 1), 1: (2, 2), 2: (4, 4)}]
    def decide(span):
        return span if span[1] - span[0] <= 2 else None
    ask = question(rows, [0, 10, 100], decide, 5)
    assert ask == dict(frame=0, comparator=">=", cut_mpx=50, strict_error_mpx=50,
                       no=(1, 2), yes=(2, 4))
    assert question(rows, [0, 10, 100], decide, 50) is None
    assert question([{0: (1, 1), 1: (4, 4)}], [0, 0], decide, 0) is None


def test_clock_quantization_verified_layer_and_exclusions():
    path = Path(__file__).resolve().parents[2] / "examples" / "interruption.json"
    clip = Replay.model_validate_json(path.read_text())
    world = travel.solve(clip.evidence, clip.policy, 8)
    assert world.span == (12, 14)
    assert analyze(clip)["slot_range"] == [4, 4]
    def preview(hz, **kwargs):
        return synchronize(world, clip.evidence, InterruptionPolicy(physics_hz=hz, fault_budget=0), clip.source_indices,
                           clip.retained_mpx, **kwargs)
    assert preview(60)["action"] == "review"
    assert preview(30)["action"] == "review"
    plan = preview(120)["plan"]
    assert plan == dict(native_range=[12, 14], issue_slot=5, physics_tick=75, worst_lag_ms="125", changed_slots=1,
                        indices=[0, 3, 7, 10, 11, 17, 21, 24], max_shift=3, peak_jump_mpx=12000)
    assert preview(120, excluded=[11])["plan"]["indices"][4] < 11
    assert preview(120, excluded=[0])["action"] == "review"
    # Retaining a uniquely witnessed contact may require another edit.
    assert preview(120, groups=[[14]])["plan"]["indices"] == [0, 3, 7, 10, 11, 14, 21, 24]
    assert preview(120, groups=[[14, 11]])["plan"] == plan
    assert preview(120, groups=[[14], [17], [21]])["action"] == "review"
    with pytest.raises(ValueError):
        Replay(**{**clip.model_dump(), "required_groups": [[2, 4]]})
    assert analyze(example())["synchronization"]["plan"]["changed_slots"] == 0
    for blocked in ["merged_only", "unsupported_branch", "unverified_layer"]:
        replay = Replay(**{**clip.model_dump(), "retained_mpx": None, "blocked": blocked})
        assert analyze(replay)["synchronization"] == {"action": "review", "reason": blocked}
    repeat = Replay(**{**clip.model_dump(), "source_indices": [0, 3, 3, 10, 14, 17, 21, 24]})
    assert analyze(repeat)["synchronization"]["reason"] == "repeated_frame"


def test_schedules_against_exhaustive_index_and_issue_search():
    rng = Random(719)
    for _ in range(120):
        n = 11
        base = (0, *sorted(rng.sample(range(1, n - 1), 6)), n - 1)
        a = rng.randrange(1, n + 1)
        b = rng.choice((a, min(n, a + 1)))
        policy = InterruptionPolicy(physics_hz=rng.choice([8, 10, 60, 120]), max_lag_ms=250)
        world = SimpleNamespace(span=(a, b), conditioned=[{0: (a, b)}])
        data = Evidence(position_mpx=[0, 5, 10], admitted=[[0]] * n, hand_mpx=[0] * n, gap_mpx=[0] * n)
        progress = sorted(rng.choices([0, 5, 10], k=n))
        excluded = {rng.randrange(1, n - 1)} if rng.random() > .5 else set()
        groups = [{rng.choice(base), rng.randrange(n)} for _ in range(rng.randrange(4))]
        def peak(path):
            return max(abs(progress[i] - progress[j]) for i, j in zip(path, path[1:]))
        choices = []
        for mid in combinations(range(1, n - 1), 6):
            path = (0, *mid, n - 1)
            if excluded.intersection(path) or peak(path) > peak(base) or any(g.isdisjoint(path) for g in groups):
                continue
            for issue in range(9):
                hz = policy.physics_hz
                tick = (issue * hz + 7) // 8
                if issue == 8:
                    if a != n:
                        continue
                elif Fraction(issue, 8) < Fraction(b, n - 1) or Fraction(tick, hz) > Fraction(a, n - 1) + Fraction(1, 4):
                    continue
                if all((t < a and progress[t] < 5) if k < issue else (t >= b and progress[t] >= 5)
                       for k, t in enumerate(path)):
                    d = [abs(i - j) for i, j in zip(path, base)]
                    choices.append((max(d), sum(d), sum(x > 0 for x in d), issue, path))
        result = synchronize(world, data, policy, base, tuple(progress), excluded, groups)
        if choices:
            radius, _, edits, issue, path = min(choices)
            assert result["action"] == "direct"
            plan = result["plan"]
            assert (plan["max_shift"], plan["changed_slots"], plan["issue_slot"], plan["indices"]) == (
                radius, edits, issue if issue < 8 else None, list(path))
        else:
            assert result["action"] == "review"


def test_conflict_and_resource_limits_do_not_become_certainty(monkeypatch):
    data = example().model_dump()
    data["evidence"]["admitted"] = [[]] * 25
    assert analyze(Replay(**data))["decision"] == "conflict"
    data = example().model_dump()
    data["evidence"]["gap_mpx"] = [None] * 25
    no_marker = analyze(Replay(**data))
    assert no_marker["decision"] == "unavailable"
    assert no_marker["reason"] == "insufficient_observation"
    assert no_marker["replay"]["evidence"]["hand_mpx"] == list(example().evidence.hand_mpx)
    monkeypatch.setattr(travel, "MAX_PAIRS", 0)
    uncertain = example().model_copy(update={"policy": InterruptionPolicy(gap_error_mpx=1)})
    report = analyze(uncertain)
    assert report["decision"] == "maybe" and report["witness_status"] == "product_limit"
    monkeypatch.setattr(travel, "MAX_ARCS", 2)
    report = analyze(example())
    assert report["reason"] == "graph_limit" and report["decision"] == "unavailable"


def test_json_measurement_replay_and_paired_study_csv(tmp_path, monkeypatch, capsys):
    clip = example()
    measurement = tmp_path / "measurements.json"
    measurement.write_text(json.dumps({"interaction_quality": {"interruption": analyze(clip)}}))
    monkeypatch.setattr("sys.argv", ["interruption", str(measurement), "--physics-hz", "60"])
    main()
    answer = json.loads(capsys.readouterr().out)["clip"]
    assert answer["decision"] == "yes" and answer["status"] == "experimental"
    assert answer["replay"]["policy"]["physics_hz"] == 60
    assert answer["applied_to_playback"] is answer["applied_to_measured_tracks"] is False
    rows = ["code,t,pos,hand,gap,shared_none"]
    rows.extend(f"A,{t},0 8000,{int(t >= 4) * 8000},1000,{int(t >= 4)}" for t in range(8))
    (tmp_path / "inputs.csv").write_text("\n".join(rows))
    layers = tmp_path / "prop_progress.csv"
    layers.write_text("code,dual,verified,edge,indices\nA,1,7,0 0 0 0 8 8 8 ?,0 1 2 3 4 5 6 7")
    assert dict(read_study(tmp_path))["A"].blocked == "unverified_layer"
    (tmp_path / "check_interval_cases.csv").write_text(
        "code,budget,eta,delta,decision,lower,upper,earliest,latest,slot_first,slot_last,slot_exact\n"
        "A,0,0,0,yes,8000,8000,4,4,4,4,1")
    queries = tmp_path / "check_query_cases.csv"
    queries.write_text("code,budget,eta,delta,irreducible_slot,irreducible_event,binary_slot_resolved\n"
                       "A,0,0,0,0,0,0")
    assert not check_study(tmp_path)["differences"]
    queries.write_text(queries.read_text()[:-1] + "1")
    assert check_study(tmp_path)["differences"][0]["fields"] == ["binary_slot_resolved"]
    layers.write_text("code,dual,verified,edge,indices\nB,0,0,,0 1 2 3 4 5 6 7")
    with pytest.raises(ValueError):
        list(read_study(tmp_path))
