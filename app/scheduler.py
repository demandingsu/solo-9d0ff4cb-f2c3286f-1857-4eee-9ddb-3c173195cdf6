"""排期核心算法（纯 Python，不依赖 FastAPI / SQLite）。

时间约定
--------
* 全部使用整秒，区间为半开区间 ``[start, end)``；
* 两段 ``[a, b)`` 与 ``[b, c)`` 首尾相接，视为不相撞（允许）；
* 真正的重叠条件是 ``max(start) < min(end)``。

约束
----
1. 解说段按剧情顺序排列；被锁定的已录段是“固定段”，位置不动，
   同时作为顺序与时间上的双重边界；
2. 每个可排段必须完整落在自己的可播窗口内；
3. 可排段之间不重叠，并且避开所有对白区间；
4. 目标（按字典序）：
   a. 排进尽量多的“可排段”（未录 + 待补录）；
   b. 数量相同的方案中，保住最多的“原定起点”
      （待补录段取保留的原时段起点，未录段取当前排期起点）；
   c. 仍相同则取“起点之和最小”（整体尽量靠前），保证结果确定。

规模很小（段数 <= 20，片长 <= 600 秒）。实现使用前向动态规划：
``dp_i[e]`` 表示处理完前 i 段、最后一段在 e 时刻结束时的最优分数
``(排进段数, 保住起点数, -起点和)``；放置新段时只需查询 ``t <= s``
的前缀最优，因此总复杂度为 O(n·T)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Interval:
    """半开整秒区间 [start, end)。"""

    start: int
    end: int

    def overlaps(self, other_start: int, other_end: int) -> bool:
        """严格重叠才算相撞；端点相接（self.end == other_start）不算。"""
        return max(self.start, other_start) < min(self.end, other_end)


@dataclass
class ScheduleCandidate:
    """参与排期的一段解说。

    * ``fixed_start is not None`` 表示已锁定的已录段：位置固定，不可跳过；
    * 否则为可排段，``preferred_start`` 是它的“原定起点”（可为空）。
    """

    key: Any
    order_index: int
    duration: int
    window_start: int
    window_end: int
    fixed_start: Optional[int] = None
    fixed_end: Optional[int] = None
    preferred_start: Optional[int] = None


@dataclass(frozen=True)
class PlacedItem:
    key: Any
    order_index: int
    start: int
    end: int
    fixed: bool
    preserved: bool = False


@dataclass
class ScheduleOutcome:
    #: 所有已落下的段（含固定段），按剧情顺序
    items: list[PlacedItem] = field(default_factory=list)
    #: 仅“可排段”的新排期 key -> (start, end)
    placements: dict[Any, tuple[int, int]] = field(default_factory=dict)
    #: 未排进的可排段 [(key, reason)]
    unscheduled: list[tuple[Any, str]] = field(default_factory=list)
    candidate_count: int = 0
    scheduled_count: int = 0
    preserved_count: int = 0

    @property
    def unscheduled_count(self) -> int:
        return len(self.unscheduled)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

#: DP 分数：(数量, 保住数, -起点和)，按普通元组大小做字典序最大化即可。
Score = tuple[int, int, int]

_NEG_INF: Score = (-10**9, -10**9, -10**12)


def merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠/相接区间，得到有序、互不相交的阻挡区间。"""
    if not intervals:
        return []
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[list[int]] = []
    for s, e in ordered:
        if not merged or s > merged[-1][1]:
            merged.append([s, e])
        else:
            # 相接 (s == prev_end) 也合并；对“避开对白”没有影响。
            merged[-1][1] = max(merged[-1][1], e)
    return [(s, e) for s, e in merged]


def feasible_starts_for(
    cand: ScheduleCandidate, blocked: list[tuple[int, int]]
) -> list[int]:
    """返回该段在窗口内、且完整避开所有阻挡区间的全部整数起点。"""
    latest_start = cand.window_end - cand.duration
    if cand.window_start > latest_start:
        return []
    starts: list[int] = []
    for s in range(cand.window_start, latest_start + 1):
        e = s + cand.duration
        # 与每个阻挡区间都不严格重叠：e <= bs 或 s >= be
        if all(e <= bs or s >= be for bs, be in blocked):
            starts.append(s)
    return starts


def _prefix_best(scores: list[Score]) -> tuple[list[Score], list[int]]:
    """对 scores[t] 求 t 以内（含）的前缀最优；相等时取较小的 t。"""
    h = len(scores) - 1
    best_score: list[Score] = [_NEG_INF] * (h + 1)
    best_t: list[int] = [-1] * (h + 1)
    cur_score = _NEG_INF
    cur_t = -1
    for t in range(h + 1):
        if scores[t] > cur_score:
            cur_score = scores[t]
            cur_t = t
        best_score[t] = cur_score
        best_t[t] = cur_t
    return best_score, best_t


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def schedule_segments(
    candidates: list[ScheduleCandidate],
    dialogue_intervals: list[tuple[int, int]],
) -> ScheduleOutcome:
    """按文件头描述的目标函数求最优排期。

    ``candidates`` 会按剧情顺序（order_index 升序）排序。
    """
    candidates = sorted(candidates, key=lambda c: c.order_index)
    n = len(candidates)
    blocked = merge_intervals(dialogue_intervals)

    horizon = max((c.window_end for c in candidates), default=0)
    horizon = max(horizon, 0)
    size = horizon + 1

    feasible: list[tuple[int, ...]] = []
    for cand in candidates:
        if cand.fixed_start is not None:
            feasible.append(())
        else:
            feasible.append(tuple(feasible_starts_for(cand, blocked)))

    # prev[e]：处理完上一段后，末段在 e 时刻结束的最优分数。
    # 尚未处理任何段时，只有 e=0 的空方案。
    prev: list[Score] = [_NEG_INF] * size
    prev[0] = (0, 0, 0)

    # pointers[i][e] = (action, start_or_None, predecessor_end)
    # action: "skip" | "place" | "fixed"
    pointers: list[dict[int, tuple[str, Optional[int], int]]] = []

    for i, cand in enumerate(candidates):
        cur: list[Score] = [_NEG_INF] * size
        ptr: dict[int, tuple[str, Optional[int], int]] = {}

        prefix_score, prefix_t = _prefix_best(prev)

        if cand.fixed_start is not None and cand.fixed_end is not None:
            # 固定段不可跳过：唯一的结束位置 fe，前驱必须满足 t <= fs。
            fs, fe = cand.fixed_start, cand.fixed_end
            if 0 <= fe <= horizon and fs <= horizon and prefix_score[fs] != _NEG_INF:
                cur[fe] = prefix_score[fs]
                ptr[fe] = ("fixed", fs, prefix_t[fs])
        else:
            # 选择 1：跳过本段，状态原样保留
            for e in range(size):
                if prev[e] != _NEG_INF:
                    cur[e] = prev[e]
                    ptr[e] = ("skip", None, e)

            # 选择 2：把本段放在每个可行起点 s
            dur = cand.duration
            pref = cand.preferred_start
            for s in feasible[i]:
                e = s + dur
                if e > horizon or s > horizon:
                    continue
                base_score = prefix_score[s]
                if base_score == _NEG_INF:
                    continue
                add_preserve = 1 if (pref is not None and s == pref) else 0
                cand_score: Score = (
                    base_score[0] + 1,
                    base_score[1] + add_preserve,
                    base_score[2] - s,
                )
                # 同一 e 对应唯一 s；cur[e] 里主要是 skip 传播来的方案
                if cand_score > cur[e]:
                    cur[e] = cand_score
                    ptr[e] = ("place", s, prefix_t[s])

        pointers.append(ptr)
        prev = cur

    # 选全局最优的结束状态；相等分数取较小 e（更紧凑、确定性）
    best_e = -1
    best_score = _NEG_INF
    for e, score in enumerate(prev):
        if score > best_score:
            best_score = score
            best_e = e

    outcome = ScheduleOutcome(
        candidate_count=sum(1 for c in candidates if c.fixed_start is None)
    )

    if best_e < 0:
        # 只有“固定段彼此冲突”这种不可能情况才会发生（正常数据不会）。
        raise RuntimeError("排期状态冲突：固定已录段无法按剧情顺序排列")

    outcome.scheduled_count = best_score[0]
    outcome.preserved_count = best_score[1]

    # ---------------- 重建方案 ----------------
    e = best_e
    for i in range(n - 1, -1, -1):
        action, s, prev_e = pointers[i][e]
        cand = candidates[i]
        if action == "place" and s is not None:
            end = s + cand.duration
            outcome.placements[cand.key] = (s, end)
            outcome.items.append(
                PlacedItem(
                    key=cand.key,
                    order_index=cand.order_index,
                    start=s,
                    end=end,
                    fixed=False,
                    preserved=(
                        cand.preferred_start is not None and s == cand.preferred_start
                    ),
                )
            )
            e = prev_e
        elif action == "fixed" and s is not None:
            end = cand.fixed_end if cand.fixed_end is not None else s + cand.duration
            outcome.items.append(
                PlacedItem(
                    key=cand.key,
                    order_index=cand.order_index,
                    start=s,
                    end=end,
                    fixed=True,
                )
            )
            e = prev_e
        else:  # skip
            e = prev_e

    placed_keys = set(outcome.placements.keys())
    for idx, cand in enumerate(candidates):
        if cand.fixed_start is not None or cand.key in placed_keys:
            continue
        if cand.window_end - cand.window_start < cand.duration:
            reason = "window_too_short"
        elif not feasible[idx]:
            reason = "no_free_slot_before_dialogue"
        else:
            reason = "skipped_to_fit_more_segments"
        outcome.unscheduled.append((cand.key, reason))

    outcome.items.sort(key=lambda p: p.order_index)
    return outcome
