"""区间重叠分组：并查集求区间相交图的连通分量。

规则（与任务描述一一对应）：
- 意见都挂在“底稿字符区间” [start, end) 上（半开区间，按 Python 字符下标）。
- 两条区间只要共享至少一个字符就算相交：``a.start < b.end and b.start < a.end``。
  端点相接（如 [0,2) 与 [2,4)）不算相交。
- 相交的意见归为一组；与组内任意一条相交、经由第三条意见相连的，
  通过并查集的连通分量一并归入同一组（传递闭包）。
- 成员数 >= 2 的连通分量才是“争议组”；大小为 1 的分量是“无冲突意见”。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence


@dataclass(frozen=True)
class Interval:
    suggestion_id: str
    author: str
    start: int
    end: int

    def overlaps(self, other: "Interval") -> bool:
        """半开区间是否共享字符。"""
        return self.start < other.end and other.start < self.end


class DSU:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))
        self.size = [1] * n

    def find(self, x: int) -> int:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != x:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.size[ra] < self.size[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        self.size[ra] += self.size[rb]


@dataclass
class Component:
    """一个连通分量（一组意见）。"""

    members: list[dict[str, Any]]  # 意见行（dict），按 (start, id) 排序
    edges: list[tuple[str, str]]  # 直接相交的意见 id 对（仅用于展示）

    @property
    def member_ids(self) -> list[str]:
        return [m["id"] for m in self.members]

    @property
    def signature(self) -> str:
        """成员集合的稳定指纹（排序后拼接）。"""
        return ",".join(sorted(self.member_ids))


def _as_interval(row: dict[str, Any]) -> Interval:
    return Interval(
        suggestion_id=row["id"],
        author=row["author"],
        start=int(row["start"]),
        end=int(row["end"]),
    )


def compute_components(suggestions: Sequence[dict[str, Any]]) -> list[Component]:
    """对一组 active 意见计算连通分量。

    返回顺序按分量内最小起点排序（起点相同按最小 id），便于稳定展示。
    """
    intervals = [_as_interval(s) for s in suggestions]
    n = len(intervals)
    dsu = DSU(n)
    edges: list[tuple[int, int]] = []
    overlap_pairs: set[tuple[str, str]] = set()

    for i in range(n):
        for j in range(i + 1, n):
            if intervals[i].overlaps(intervals[j]):
                dsu.union(i, j)
                edges.append((i, j))
                overlap_pairs.add(
                    tuple(sorted((intervals[i].suggestion_id, intervals[j].suggestion_id)))  # type: ignore[arg-type]
                )

    buckets: dict[int, list[int]] = {}
    for i in range(n):
        buckets.setdefault(dsu.find(i), []).append(i)

    components: list[Component] = []
    for indices in buckets.values():
        members = [dict(suggestions[i]) for i in indices]
        members.sort(key=lambda m: (int(m["start"]), int(m["end"]), m["id"]))
        member_id_set = {m["id"] for m in members}
        comp_edges = [
            [a, b]
            for a, b in sorted(overlap_pairs)
            if a in member_id_set and b in member_id_set
        ]
        components.append(Component(members=members, edges=comp_edges))  # type: ignore[arg-type]

    components.sort(
        key=lambda c: (
            min(int(m["start"]) for m in c.members),
            min(m["id"] for m in c.members),
        )
    )
    return components


def conflict_groups(suggestions: Sequence[dict[str, Any]]) -> list[Component]:
    """仅返回成员数 >= 2 的争议组。"""
    return [c for c in compute_components(suggestions) if len(c.members) >= 2]


def are_disjoint(rows: Iterable[dict[str, Any]]) -> bool:
    """给定意见行两两区间是否互不相交。"""
    ivs = [_as_interval(r) for r in rows]
    for i in range(len(ivs)):
        for j in range(i + 1, len(ivs)):
            if ivs[i].overlaps(ivs[j]):
                return False
    return True


def apply_replacements(base_text: str, chosen: Sequence[dict[str, Any]]) -> str:
    """把若干互不相交的区间替换合进底稿。

    所有偏移都相对原始底稿；按起点降序逐段替换，保证前面的偏移不被
    后续替换的长度变化影响。调用方应保证 chosen 两两不相交。
    """
    ordered = sorted(chosen, key=lambda r: (int(r["start"]), int(r["end"])), reverse=True)
    text = base_text
    for row in ordered:
        start, end = int(row["start"]), int(row["end"])
        text = text[:start] + str(row["replacement"]) + text[end:]
    return text
