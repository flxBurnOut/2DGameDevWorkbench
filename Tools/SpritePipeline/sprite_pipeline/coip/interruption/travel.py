"""Sharp bounds on proximity-gated, one-native-step common forward travel.

One nondecreasing pose path and one global observation-fault budget apply to
the whole clip, even when asking about a prefix. The two weighted graphs
implement the minimum vertex cover and maximum matching recurrences from
the interval experiment. They retain all arcs for later pose conditioning.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import accumulate

from ..interaction_policy import InterruptionPolicy
from .evidence import AnalysisLimit, Evidence

Span = tuple[int, int]  # inclusive earliest and latest, n denotes never
State = tuple[int, int, int, int, bool]  # pose, faults, peak, residual, flag
Layer = dict[State, list[tuple[State, int]]]
Graph = list[Layer]
MAX_ARCS = 160_000
MAX_PAIRS = 2_000_000
MAX_FRONTIER = 40_000


def display_slot(t: int, n: int, slots: int) -> int:
    """Bin the source time, keeping the endpoint in the last slot."""
    return slots if t == n else min(slots - 1, t * slots // (n - 1))


def combine(spans) -> Span:
    a, b = zip(*spans)
    return min(a), max(b)


@dataclass
class Travel:
    prefix: list[Span]
    span: Span
    conditioned: list[dict[int, Span]]
    witnesses: dict
    witness_status: str


class _Motion:
    def __init__(self, data: Evidence, policy: InterruptionPolicy):
        self.pos = data.position_mpx
        self.n = len(data.admitted)
        error = policy.hand_error_mpx
        self.hands = [None if h is None else (h - error, h + error) for h in data.hand_mpx]
        self.origin = min((h[0] for h in self.hands if h is not None), default=0)
        # Missing proximity contributes no evidence. A gate opens if either
        # endpoint is close. These two limiting masks are jointly attainable.
        self.gates = []
        for delta in (policy.gap_error_mpx, -policy.gap_error_mpx):
            near = [g is not None and g + delta <= 4000 for g in data.gap_mpx]
            self.gates.append([False] + [a or b for a, b in zip(near, near[1:])])

    def start(self, pose: int, faults: int, upper: bool) -> State:
        first = self.hands[0]
        peak = self.origin if upper or first is None else first[1]
        return pose, faults, peak, 0, False

    def advance(self, state: State, q: int, faults: int, t: int, upper: bool):
        """Yield (state, weight, hand value). The upper side decides hand t-1."""
        prev, _, peak, pending, flag = state
        gate = self.gates[upper][t]
        prop = self.pos[q] - self.pos[prev] if gate else 0
        last, hand = self.hands[t - 1], self.hands[t]
        active = gate and last is not None and hand is not None
        if upper:
            # Spend the previous hand's unused capacity on this prop first,
            # then enforce its lower endpoint. Match expiring prop mass first.
            prior = min(prop, max(0, last[1] - peak)) if flag else 0
            peak += prior
            prop -= prior
            x = None
            if last is not None:
                peak = max(peak, last[0])
                x = peak if peak <= last[1] else last[0]
            gain = min(pending + prop, max(0, hand[1] - peak)) if active else 0
            residual = prop - max(0, gain - pending)
            yield (q, faults, peak + gain, residual, active), prior + gain, x
            return

        # In a minimum cover, omitting a hand forces both incident props.
        # Charge each prop at most once. Free hands raise the record as far
        # as possible, paid hands raise it minimally. Missing hands keep it.
        for omit in ((False, True) if active else (False,)):
            cost = pending if omit else 0
            if flag or omit:
                cost += prop
            x = hand[0 if active and not omit else 1] if hand is not None else None
            if active and not omit:
                cost += max(0, x - peak)
            new_peak = max(peak, x) if x is not None else peak
            yield (q, faults, new_peak, 0 if flag or omit else prop, omit), cost, x

    def graph(self, admitted, budget: int, upper: bool) -> Graph | None:
        # suffix[t][q] is the minimum cost strictly after t with pose q at t.
        costs = [[int(q not in row) for q in range(len(self.pos))] for row in admitted]
        suffix = [[0] * len(self.pos) for _ in costs]
        for t in range(self.n - 1, 0, -1):
            need = [a + b for a, b in zip(costs[t], suffix[t])]
            suffix[t - 1] = list(accumulate(reversed(need), min))[::-1]
        current = dict.fromkeys(self.start(q, c, upper) for q, c in enumerate(costs[0])
                                if c + suffix[0][q] <= budget)
        if not current:
            return None
        graph = []
        count = 0
        for t in range(1, self.n):
            layer, after = {}, {}
            for state in current:
                prev, used = state[:2]
                edges = []
                for q in range(prev, len(self.pos)):
                    faults = used + costs[t][q]
                    if faults + suffix[t][q] > budget:
                        continue
                    for dest, gain, _ in self.advance(state, q, faults, t, upper):
                        edges.append((dest, gain))
                        after[dest] = None
                layer[state] = edges
                count += len(edges)
                if count > MAX_ARCS:
                    raise AnalysisLimit("graph_limit")
            graph.append(layer)
            current = after
        return graph

    def fixed_path(self, path, stop: int, upper: bool):
        """Reconstruct hand values attaining one extreme on a fixed prefix."""
        first = self.hands[0]
        init = () if upper else (None if first is None else first[1],)
        current = {self.start(path[0], 0, upper): (0, init)}
        for t in range(1, stop + 1):
            after = {}
            for src, (old, xs) in current.items():
                for dest, gain, x in self.advance(src, path[t], 0, t, upper):
                    if dest not in after or old + gain < after[dest][0]:
                        after[dest] = old + gain, xs + (x,)
            current = after
        # The upper recurrence is deterministic on a fixed path.
        key, (value, xs) = min(current.items(), key=lambda item: item[1][0])
        if upper:
            last = self.hands[stop]
            xs += (None if last is None else last[0] if key[2] > last[1]
                   else max(last[0], key[2]),)
        tail = tuple(None if h is None else h[0] for h in self.hands[stop + 1:])
        return value, xs + tail


def _project(graph: Graph, threshold: int, reduce):
    """Optimize each prefix separately, conditioning on any single pose-time node.

    Prefix and suffix vectors meet on the same graph state. A suffix contributes
    zero to every prefix ending before the join. Use the *whole* path for
    feasibility even when the crossing predates the conditioned pose.
    """
    n = len(graph) + 1
    zeros = (0,) * n

    def relax(table, key, value):
        table[key] = value if key not in table else tuple(map(reduce, table[key], value))

    def add(row, t, amount):
        return row if amount == 0 else row[:t] + tuple(x + amount for x in row[t:])

    left = [dict.fromkeys(graph[0], zeros)]
    for t, layer in enumerate(graph, 1):
        after = {}
        for src, edges in layer.items():
            for dest, gain in edges:
                relax(after, dest, add(left[-1][src], t, gain))
        left.append(after)
    bounds = tuple(map(reduce, zip(*left[-1].values())))
    right = dict.fromkeys(left[-1], zeros)
    first = []
    for t in reversed(range(n)):
        by_pose = {}
        for state, row in left[t].items():
            suffix = right[state]
            crossing = next((i for i, (x, y) in enumerate(zip(row, suffix))
                             if x + y >= threshold), n)
            # Minimizing mass delays the crossing, maximizing advances it.
            q = state[0]
            earlier_or_later = max if reduce is min else min
            by_pose[q] = earlier_or_later(by_pose.get(q, crossing), crossing)
        first.append(by_pose)
        if t:
            back = {}
            for src, edges in graph[t - 1].items():
                for dest, gain in edges:
                    relax(back, src, add(right[dest], t, gain))
            right = back
    return bounds, first[::-1]


def _counterexamples(motion: _Motion, left: Graph, right: Graph, threshold: int, slots: int):
    """Synchronize both machines on the entire pose path, pruning dominated pairs."""
    n = motion.n
    starts = {key[:2]: key for key in right[0]}
    current = {(k, starts[k[:2]]): [(0, 0, (k[0],))] for k in left[0]}
    result = {}
    count = 0
    for t, (a, b) in enumerate(zip(left, right), 1):
        by_pose = {k: {dest[0]: (dest, d) for dest, d in arcs} for k, arcs in b.items()}
        after = defaultdict(list)
        size = 0
        for (ka, kb), pairs in current.items():
            for la, delta in a[ka]:
                lb, extra = by_pose[kb][la[0]]
                front = after[la, lb]
                for low, high, path in pairs:
                    count += 1 + len(front)
                    if count > MAX_PAIRS:
                        raise AnalysisLimit("product_limit")
                    x, y = low + delta, high + extra
                    if any(p <= x and q >= y for p, q, _ in front):
                        continue
                    size -= len(front)
                    front[:] = [(p, q, u) for p, q, u in front if not (p >= x and q <= y)]
                    front.append((x, y, path + (la[0],)))
                    size += len(front)
                    if size > MAX_FRONTIER:
                        raise AnalysisLimit("product_limit")
        current = after
        if t < n - 1 and ("slot" in result or
                          display_slot(t, n, slots) == display_slot(t + 1, n, slots)):
            continue
        pair = next(((ka, path) for (ka, _), pairs in current.items()
                     for low, high, path in pairs if low < threshold <= high), None)
        if pair is None:
            continue
        state, path = pair
        for layer in left[t:]:
            state = layer[state][0][0]
            path += (state[0],)
        lo, lo_hand = motion.fixed_path(path, t, False)
        hi, hi_hand = motion.fixed_path(path, t, True)
        example = dict(through=t, pose_indices=path, lower_mpx=lo, upper_mpx=hi,
                       low_hand_mpx=lo_hand, high_hand_mpx=hi_hand)
        result.setdefault("slot", example)
        if t == n - 1:
            result["event"] = example
    return result


def solve(data: Evidence, policy: InterruptionPolicy, slots: int) -> Travel | None:
    """None means no feasible path. Decline expensive cases without truncating paths."""
    motion = _Motion(data, policy)
    left = motion.graph(data.admitted, policy.fault_budget, False)
    if left is None:
        return None
    right = motion.graph(data.admitted, policy.fault_budget, True)
    lower, latest = _project(left, data.threshold, min)
    upper, earliest = _project(right, data.threshold, max)
    rows = [{q: (a[q], b[q]) for q in a} for a, b in zip(earliest, latest)]
    span = combine(rows[0].values())
    witnesses = {}
    status = "complete"
    if display_slot(span[0], motion.n, slots) != display_slot(span[1], motion.n, slots):
        try:
            witnesses = _counterexamples(motion, left, right, data.threshold, slots)
        except AnalysisLimit as exc:
            # A bounded witness search cannot invalidate already exact bounds.
            status = str(exc)
    return Travel(list(zip(lower, upper)), span, rows, witnesses, status)
