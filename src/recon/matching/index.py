"""Candidate lookup helpers: amount buckets and deterministic bipartite clustering."""

from __future__ import annotations

import bisect
from collections import defaultdict
from decimal import Decimal
from typing import Callable, Generic, Hashable, Iterable, TypeVar

T = TypeVar("T")
K = TypeVar("K", bound=Hashable)


class AmountIndex(Generic[T]):
    """Bucket items by exact amount; with a tolerance, scan neighbouring buckets via bisect."""

    def __init__(self, items: Iterable[T], amount_of: Callable[[T], Decimal], tolerance: Decimal,
                 sort_key: Callable[[T], str]):
        self._tol = tolerance
        self._sort_key = sort_key
        self._buckets: dict[Decimal, list[T]] = defaultdict(list)
        for item in items:
            self._buckets[amount_of(item)].append(item)
        for bucket in self._buckets.values():
            bucket.sort(key=sort_key)
        self._keys = sorted(self._buckets)

    def near(self, amount: Decimal) -> list[T]:
        if self._tol == 0:
            return list(self._buckets.get(amount, ()))
        lo = bisect.bisect_left(self._keys, amount - self._tol)
        hi = bisect.bisect_right(self._keys, amount + self._tol)
        found: list[T] = []
        for key in self._keys[lo:hi]:
            found.extend(self._buckets[key])
        return sorted(found, key=self._sort_key)


def clusters(edges: dict[K, list[K]], key: Callable[[K], str]) -> list[tuple[list[K], list[K]]]:
    """Connected components of a bipartite graph given as left -> rights.

    Returns (lefts, rights) per component, each list sorted by `key`, components ordered by
    their smallest left key. Left nodes without edges are not reported.
    """
    parent: dict[str, str] = {}
    nodes: dict[str, tuple[str, K]] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for left in sorted(edges, key=key):
        rights = edges[left]
        if not rights:
            continue
        lk = "L" + key(left)
        nodes[lk] = ("L", left)
        parent.setdefault(lk, lk)
        for right in rights:
            rk = "R" + key(right)
            nodes[rk] = ("R", right)
            parent.setdefault(rk, rk)
            union(lk, rk)

    grouped: dict[str, tuple[list[K], list[K]]] = {}
    for node_key in sorted(nodes):
        side, item = nodes[node_key]
        lefts, rights = grouped.setdefault(find(node_key), ([], []))
        (lefts if side == "L" else rights).append(item)
    result = []
    for lefts, rights in grouped.values():
        lefts.sort(key=key)
        rights.sort(key=key)
        result.append((lefts, rights))
    result.sort(key=lambda lr: key(lr[0][0]))
    return result
