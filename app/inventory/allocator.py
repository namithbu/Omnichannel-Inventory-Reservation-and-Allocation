"""Fulfilment-node allocation: fewest shipments first, then shortest total distance.

Pure functions: no database, no HTTP, no runtime state. Every input is passed in explicitly.

Problem (docs/DESIGN.md §8)
---------------------------
Given order lines {sku: qty}, per-(sku, node) stock with safety stock, and each node's distance (km) to the
order's delivery zone, choose a set of nodes S and quantities so that every line is filled from sellable
stock (available - safety_stock), minimising, in this order:

    1. |S|                         the number of shipments (one shipment per node used)
    2. sum of km over S            total distance
    3. sorted [(km, node_id) for n in S], compared lexicographically   (deterministic tie-break)

Algorithm
---------
1. Candidates: nodes with sellable stock for at least one line, sorted by (km, node_id).
2. Capped coverage: c(n)_i = min(sellable(n, i), qty_i). A set S fills the order iff, for every line,
   sum over S of c(n)_i >= qty_i. Capping makes "how much of this order can a node help with" comparable.
3. K-dominance pruning (K = max shipments searched). Node A dominates B if c(A) >= c(B) component-wise and
   A comes earlier in (km, node_id) order. A node with at least K surviving dominators is dropped.
   Safe: if an optimal set S (|S| <= K) contained such a B, at most K-1 of B's dominators are in S, so some
   dominator A is outside S. Replacing B by A keeps S feasible, keeps |S|, does not increase km and makes
   the tie-break key strictly smaller - contradicting optimality. So the optimum (including the tie-break)
   never contains a pruned node, and searching the survivors finds exactly the same answer.
   Bound: at most K survivors per distinct capped vector, so survivors <= K * (prod(qty_i + 1) - 1).
4. Exact search by increasing k = 1..K. For each k, a depth-first branch-and-bound over the survivors in
   (km, node_id) order finds the best k-set. It stops at the first k that has any feasible set.
   Pruning inside a level:
     - distance: the cheapest possible completion is the next r candidates (they are sorted by km);
       if partial_km + that >= best_km, no later branch can win (equal km loses the tie-break);
     - coverage: if r more nodes cannot cover a line even at the best remaining per-line coverage, stop.
5. Effort budget: a deterministic count of search steps (never wall-clock time, so the same input always
   gives the same output). If it runs out, the result is labelled honestly (see ``Quality``).
6. Fallback when no set of <= K nodes can fill the order, or the budget ran out before any feasible set:
   greedy set cover, labelled HEURISTIC.
7. Quantities: within the chosen set, each line is filled nearest-node-first. For a minimum-size set every
   chosen node receives at least one unit (otherwise a smaller set would have been feasible).
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum


class InvalidAllocationInput(ValueError):
    """The caller passed malformed input (a programming or data error, not an out-of-stock situation)."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class StockLevel:
    sku: str
    node_id: str
    available: int
    safety_stock: int

    @property
    def sellable(self) -> int:
        """Units online orders may take. Safety stock is never sellable online."""
        return max(0, self.available - self.safety_stock)


@dataclass(frozen=True, slots=True)
class SearchLimits:
    max_shipments: int = 4        # K: largest node set searched exactly (also the pruning parameter)
    budget: int = 100_000         # maximum branch-and-bound steps per allocation

    def __post_init__(self) -> None:
        if not _is_int(self.max_shipments) or self.max_shipments < 1:
            raise InvalidAllocationInput(f"max_shipments must be an int >= 1, got {self.max_shipments!r}")
        if not _is_int(self.budget) or self.budget < 1:
            raise InvalidAllocationInput(f"budget must be an int >= 1, got {self.budget!r}")


class Quality(StrEnum):
    OPTIMAL = "optimal"              # proven: fewest shipments, then shortest distance, then tie-break
    MIN_SHIPMENTS = "min_shipments"  # proven fewest shipments; distance is the best found before the budget ran out
    HEURISTIC = "heuristic"          # greedy; no optimality guarantee (see min_shipments_lower_bound)


@dataclass(frozen=True, slots=True)
class Shipment:
    node_id: str
    km: int
    lines: tuple[tuple[str, int], ...]   # (sku, qty), sorted by sku; every qty > 0


@dataclass(frozen=True, slots=True)
class SearchStats:
    strategy: str             # "exact_branch_and_bound" | "greedy_set_cover" | "greedy_nearest"
    candidate_nodes: int      # nodes with sellable stock for at least one line
    pruned_nodes: int         # candidates removed by K-dominance
    search_steps: int         # branch-and-bound steps used
    budget_exhausted: bool


@dataclass(frozen=True, slots=True)
class Plan:
    shipments: tuple[Shipment, ...]      # sorted by (km, node_id)
    total_km: int
    quality: Quality
    min_shipments_lower_bound: int       # proven: no plan uses fewer shipments than this
    stats: SearchStats

    @property
    def shipment_count(self) -> int:
        return len(self.shipments)

    @property
    def node_ids(self) -> tuple[str, ...]:
        return tuple(s.node_id for s in self.shipments)

    def picks(self) -> tuple[tuple[str, str, int], ...]:
        """(sku, node_id, qty) sorted by (sku, node_id): the order in which stock rows must be locked."""
        return tuple(sorted((sku, s.node_id, qty) for s in self.shipments for sku, qty in s.lines))


@dataclass(frozen=True, slots=True)
class Unfillable:
    """Total sellable stock across all nodes is below the requested quantity for at least one line."""
    shortfalls: tuple[tuple[str, int], ...]   # (sku, missing units), sorted by sku


# ---------------------------------------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------------------------------------

def allocate(
    lines: Mapping[str, int],
    stock: Iterable[StockLevel],
    distances: Mapping[str, int],
    limits: SearchLimits = SearchLimits(),
) -> Plan | Unfillable:
    """Optimised allocation: fewest shipments, then shortest total distance (see module docstring)."""
    problem = _Problem.build(lines, stock, distances)
    if shortfalls := problem.shortfalls():
        return Unfillable(shortfalls)

    survivors = _prune_dominated(problem.candidates, limits.max_shipments)
    search = _BranchAndBound(survivors, problem.demand, limits.budget)

    lower_bound = 1
    for k in range(1, min(limits.max_shipments, len(survivors)) + 1):
        best = search.best_set_of_size(k)
        if best is not None:
            # Every smaller k was searched completely, so k shipments is proven minimal.
            quality = Quality.MIN_SHIPMENTS if search.exhausted else Quality.OPTIMAL
            chosen = [survivors[i] for i in best]
            stats = search.stats("exact_branch_and_bound", problem, survivors)
            return _plan_nearest_first(problem, chosen, quality, lower_bound=k, stats=stats)
        if search.exhausted:
            lower_bound = k   # level k was not finished, but every smaller k is proven infeasible
            break
    else:
        # No set of <= K survivors works, hence (by the pruning argument) no set of <= K nodes at all.
        lower_bound = limits.max_shipments + 1

    chosen = _greedy_set_cover(problem)
    stats = search.stats("greedy_set_cover", problem, survivors)
    return _plan_nearest_first(problem, chosen, Quality.HEURISTIC, lower_bound=lower_bound, stats=stats)


def allocate_greedy(
    lines: Mapping[str, int],
    stock: Iterable[StockLevel],
    distances: Mapping[str, int],
) -> Plan | Unfillable:
    """Baseline that mirrors the retailer's current behaviour: each line from its nearest node.

    For each line: the nearest node that can supply the whole line; if none can, split nearest-first.
    Lines are planned independently, which is exactly why this baseline splits shipments.
    """
    problem = _Problem.build(lines, stock, distances)
    if shortfalls := problem.shortfalls():
        return Unfillable(shortfalls)

    allocation: dict[int, list[int]] = {}
    for i, qty in enumerate(problem.demand):
        whole = next((j for j, c in enumerate(problem.candidates) if c.sellable[i] >= qty), None)
        sources = [whole] if whole is not None else range(len(problem.candidates))
        remaining = qty
        for j in sources:
            take = min(remaining, problem.candidates[j].sellable[i])
            if take:
                allocation.setdefault(j, [0] * len(problem.demand))[i] += take
                remaining -= take
            if remaining == 0:
                break
    stats = SearchStats("greedy_nearest", len(problem.candidates), 0, 0, False)
    return _assemble(problem, allocation, Quality.HEURISTIC, lower_bound=1, stats=stats)


# ---------------------------------------------------------------------------------------------------------
# Explanation ("why this node?")
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class NodeVerdict:
    node_id: str
    km: int
    supplies: tuple[tuple[str, int], ...]     # (sku, units it can contribute to THIS order), sellable only
    verdict: str                               # "chosen" | "not_chosen"
    best_plan_with_node: tuple[int, int]       # (shipments, total km) of the best plan that uses this node
    reason: str


@dataclass(frozen=True, slots=True)
class Explanation:
    plan: Plan
    candidates: tuple[NodeVerdict, ...]        # chosen nodes first, then the nearest other candidates


def explain(
    lines: Mapping[str, int],
    stock: Iterable[StockLevel],
    distances: Mapping[str, int],
    limits: SearchLimits = SearchLimits(),
    max_alternatives: int = 8,
) -> Explanation | Unfillable:
    """Why the allocator chose its nodes, and what each nearby alternative would have cost.

    For a candidate node n, the best plan that MUST use n is exactly: n (contributing everything it can) plus the
    best plan for the remaining demand from the other nodes. (A plan containing n is feasible iff the other nodes
    cover what n cannot; n's own shipment and km are fixed, so minimising the rest minimises the whole.) So each
    verdict compares a real, optimal alternative with the chosen plan — not a heuristic guess.
    """
    stock = list(stock)
    result = allocate(lines, stock, distances, limits)
    if isinstance(result, Unfillable):
        return result
    plan = result
    problem = _Problem.build(lines, stock, distances)
    chosen = set(plan.node_ids)
    others = [c for c in problem.candidates if c.node_id not in chosen][:max_alternatives]
    ordered = [c for c in problem.candidates if c.node_id in chosen] + others

    verdicts = []
    for c in ordered:
        supplies = tuple((sku, cap) for sku, cap in zip(problem.skus, c.capped) if cap)
        residual = {sku: q - cap for sku, q, cap in zip(problem.skus, problem.demand, c.capped) if q - cap > 0}
        if residual:
            rest = allocate(residual, [s for s in stock if s.node_id != c.node_id], distances, limits)
            # Cannot be Unfillable: the whole order is fillable and c covers the difference.
            with_node = (1 + rest.shipment_count, c.km + rest.total_km)
        else:
            with_node = (1, c.km)
        verdicts.append(NodeVerdict(c.node_id, c.km, supplies, "chosen" if c.node_id in chosen else "not_chosen",
                                    with_node, _reason(c, supplies, with_node, plan, chosen)))
    return Explanation(plan, tuple(verdicts))


def _reason(c: _Candidate, supplies, with_node: tuple[int, int], plan: Plan, chosen: set[str]) -> str:
    what = ", ".join(f"{q} x {sku}" for sku, q in supplies)
    if c.node_id in chosen:
        return (f"chosen: supplies {what}; the plan needs {plan.shipment_count} shipment(s), "
                f"{plan.total_km} km, which is the minimum ({plan.quality.value})")
    shipments, km = with_node
    if shipments > plan.shipment_count:
        return (f"not chosen: it can supply {what}, but any plan using it needs {shipments} shipments "
                f"instead of {plan.shipment_count}")
    if km > plan.total_km:
        return f"not chosen: the best plan using it also needs {shipments} shipment(s) but {km - plan.total_km} km more"
    return "not chosen: an equally good plan exists; the deterministic tie-break (nearer nodes, then node id) preferred the chosen one"


# ---------------------------------------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _Candidate:
    node_id: str
    km: int
    sellable: tuple[int, ...]   # per line, in the problem's sku order
    capped: tuple[int, ...]     # min(sellable, qty) per line

    @property
    def order_key(self) -> tuple[int, str]:
        return (self.km, self.node_id)


@dataclass(frozen=True, slots=True)
class _Problem:
    skus: tuple[str, ...]              # sorted
    demand: tuple[int, ...]            # qty per sku, same order
    candidates: tuple[_Candidate, ...]  # sorted by (km, node_id)

    @classmethod
    def build(cls, lines: Mapping[str, int], stock: Iterable[StockLevel],
              distances: Mapping[str, int]) -> _Problem:
        if not lines:
            raise InvalidAllocationInput("order has no lines")
        for sku, qty in lines.items():
            if not isinstance(sku, str) or not sku:
                raise InvalidAllocationInput(f"sku must be a non-empty string, got {sku!r}")
            if not _is_int(qty) or qty < 1:
                raise InvalidAllocationInput(f"quantity for {sku} must be an int >= 1, got {qty!r}")

        skus = tuple(sorted(lines))
        position = {sku: i for i, sku in enumerate(skus)}
        sellable_by_node: dict[str, list[int]] = {}
        seen: set[tuple[str, str]] = set()
        for level in stock:
            for name in ("available", "safety_stock"):
                value = getattr(level, name)
                if not _is_int(value) or value < 0:
                    raise InvalidAllocationInput(
                        f"{name} for ({level.sku}, {level.node_id}) must be an int >= 0, got {value!r}")
            key = (level.sku, level.node_id)
            if key in seen:
                raise InvalidAllocationInput(f"duplicate stock entry for {key}")
            seen.add(key)
            if level.sku in position and level.sellable > 0:
                sellable_by_node.setdefault(level.node_id, [0] * len(skus))[position[level.sku]] = level.sellable

        candidates = []
        for node_id, sellable in sellable_by_node.items():
            if node_id not in distances:
                raise InvalidAllocationInput(f"no distance for node {node_id!r}, which holds requested stock")
            km = distances[node_id]
            if not _is_int(km) or km < 0:
                raise InvalidAllocationInput(f"distance for {node_id!r} must be an int >= 0, got {km!r}")
            capped = tuple(min(s, lines[sku]) for s, sku in zip(sellable, skus))
            candidates.append(_Candidate(node_id, km, tuple(sellable), capped))
        candidates.sort(key=lambda c: c.order_key)
        return cls(skus, tuple(lines[s] for s in skus), tuple(candidates))

    def shortfalls(self) -> tuple[tuple[str, int], ...]:
        missing = []
        for i, sku in enumerate(self.skus):
            total = sum(c.sellable[i] for c in self.candidates)
            if total < self.demand[i]:
                missing.append((sku, self.demand[i] - total))
        return tuple(missing)


def _prune_dominated(candidates: tuple[_Candidate, ...], k: int) -> tuple[_Candidate, ...]:
    """Drop every candidate that has at least k earlier (nearer) surviving candidates dominating it."""
    survivors: list[_Candidate] = []
    for b in candidates:               # sorted by (km, node_id): every possible dominator comes earlier
        dominators = 0
        for a in survivors:
            if all(x >= y for x, y in zip(a.capped, b.capped)):
                dominators += 1
                if dominators >= k:
                    break
        if dominators < k:
            survivors.append(b)
    return tuple(survivors)


class _BranchAndBound:
    """Finds the best k-subset of candidates (sorted by km) that fills the demand, under a step budget."""

    def __init__(self, candidates: tuple[_Candidate, ...], demand: tuple[int, ...], budget: int) -> None:
        self.candidates = candidates
        self.demand = demand
        self.budget = budget
        self.steps = 0
        self.exhausted = False
        n, lines = len(candidates), len(demand)
        # prefix_km[j] = km of the first j candidates; the cheapest r candidates from index i are i..i+r-1.
        self.prefix_km = [0] * (n + 1)
        for j, c in enumerate(candidates):
            self.prefix_km[j + 1] = self.prefix_km[j] + c.km
        # suffix_max[j][i] = best single-node coverage of line i among candidates j..n-1.
        # suffix_total[j]   = best single-node coverage of the whole order (sum over lines) among j..n-1.
        self.suffix_max = [[0] * lines for _ in range(n + 1)]
        self.suffix_total = [0] * (n + 1)
        for j in range(n - 1, -1, -1):
            self.suffix_max[j] = [max(a, b) for a, b in zip(self.suffix_max[j + 1], candidates[j].capped)]
            self.suffix_total[j] = max(self.suffix_total[j + 1], sum(candidates[j].capped))

    def best_set_of_size(self, k: int) -> tuple[int, ...] | None:
        self._best_km = math.inf
        self._best: tuple[int, ...] | None = None
        self._chosen: list[int] = []
        self._deficit = list(self.demand)
        self._dfs(0, 0, k)
        return self._best

    def _dfs(self, start: int, partial_km: int, k: int) -> None:
        r = k - len(self._chosen)
        if r == 0:
            if all(d <= 0 for d in self._deficit):
                # The distance bound guarantees partial_km < best_km here, and positions are visited in
                # lexicographic order, so an equal-km set found later would lose the tie-break anyway.
                self._best_km, self._best = partial_km, tuple(self._chosen)
            return
        n = len(self.candidates)
        for idx in range(start, n - r + 1):
            if self.steps >= self.budget:
                self.exhausted = True
                return
            # Distance bound. Later idx only make the cheapest completion more expensive, so stop the loop.
            if partial_km + self.prefix_km[idx + r] - self.prefix_km[idx] >= self._best_km:
                return
            # Coverage bounds. Both suffix maxima only shrink as idx grows, so failing either stops the loop.
            #   per line: r nodes cannot supply more than r * (best remaining coverage of that line);
            #   in total: r nodes cannot supply more missing units than r * (best remaining node's total).
            #   Many-line carts, where each node holds only a few lines, are pruned mainly by the second.
            best_cover = self.suffix_max[idx]
            if any(d > 0 and r * best_cover[i] < d for i, d in enumerate(self._deficit)):
                return
            if sum(d for d in self._deficit if d > 0) > r * self.suffix_total[idx]:
                return
            self.steps += 1
            node = self.candidates[idx]
            self._chosen.append(idx)
            for i, c in enumerate(node.capped):
                self._deficit[i] -= c
            self._dfs(idx + 1, partial_km + node.km, k)
            for i, c in enumerate(node.capped):
                self._deficit[i] += c
            self._chosen.pop()
            if self.exhausted:
                return

    def stats(self, strategy: str, problem: _Problem, survivors: tuple[_Candidate, ...]) -> SearchStats:
        return SearchStats(strategy, len(problem.candidates), len(problem.candidates) - len(survivors),
                           self.steps, self.exhausted)


def _greedy_set_cover(problem: _Problem) -> list[_Candidate]:
    """Repeatedly take the node covering the most still-missing units (ties: nearer, then node_id)."""
    deficit = list(problem.demand)
    chosen: list[_Candidate] = []
    remaining = list(problem.candidates)
    while any(d > 0 for d in deficit):
        def gain(c: _Candidate) -> int:
            return sum(min(d, s) for d, s in zip(deficit, c.sellable) if d > 0)
        best = min(remaining, key=lambda c: (-gain(c), c.km, c.node_id))
        if gain(best) == 0:
            raise AssertionError("greedy set cover stalled although total stock is sufficient")
        chosen.append(best)
        remaining.remove(best)
        deficit = [d - min(d, s) if d > 0 else d for d, s in zip(deficit, best.sellable)]
    return sorted(chosen, key=lambda c: c.order_key)


def _plan_nearest_first(problem: _Problem, chosen: list[_Candidate], quality: Quality,
                        lower_bound: int, stats: SearchStats) -> Plan:
    """Fill each line from the chosen nodes, nearest first."""
    index = {c.node_id: j for j, c in enumerate(problem.candidates)}
    ordered = sorted(chosen, key=lambda c: c.order_key)
    allocation: dict[int, list[int]] = {}
    for i, qty in enumerate(problem.demand):
        remaining = qty
        for c in ordered:
            take = min(remaining, c.sellable[i])
            if take:
                allocation.setdefault(index[c.node_id], [0] * len(problem.demand))[i] += take
                remaining -= take
            if remaining == 0:
                break
        if remaining:
            raise AssertionError(f"chosen nodes cannot fill {problem.skus[i]}")
    return _assemble(problem, allocation, quality, lower_bound, stats)


def _assemble(problem: _Problem, allocation: dict[int, list[int]], quality: Quality,
              lower_bound: int, stats: SearchStats) -> Plan:
    shipments = []
    for j in sorted(allocation):                     # candidate order = (km, node_id)
        c = problem.candidates[j]
        lines = tuple((sku, q) for sku, q in zip(problem.skus, allocation[j]) if q > 0)
        if lines:                                    # a node that ends up supplying nothing is not a shipment
            shipments.append(Shipment(c.node_id, c.km, lines))
    return Plan(tuple(shipments), sum(s.km for s in shipments), quality, lower_bound, stats)
