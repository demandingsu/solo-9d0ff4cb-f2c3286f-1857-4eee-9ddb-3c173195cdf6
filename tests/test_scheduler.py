"""调度算法单元测试 + 小规模穷举 oracle 对照。"""

from __future__ import annotations

import itertools
import random

import pytest

from app.scheduler import (
    ScheduleCandidate,
    feasible_starts_for,
    merge_intervals,
    schedule_segments,
)


def C(key, order, dur, ws, we, pref=None, fixed=None, fixed_end=None):
    return ScheduleCandidate(
        key=key,
        order_index=order,
        duration=dur,
        window_start=ws,
        window_end=we,
        preferred_start=pref,
        fixed_start=fixed,
        fixed_end=fixed_end,
    )


def test_merge_intervals():
    assert merge_intervals([(10, 20), (0, 5), (3, 8)]) == [(0, 8), (10, 20)]
    # 相接也合并
    assert merge_intervals([(0, 5), (5, 9)]) == [(0, 9)]


def test_feasible_starts_dialogue_touch_allowed():
    cand = C(1, 1, 5, 0, 30)
    # 对白 [5,15)：[0,5) 首尾相接允许；起点 1..4 撞；[15,20) 相接允许
    starts = feasible_starts_for(cand, [(5, 15)])
    assert 0 in starts
    assert 1 not in starts
    assert 4 not in starts
    assert 5 not in starts  # [5,10) 落在对白内
    assert 15 in starts
    assert starts[-1] == 25  # s+5 <= 30


def test_basic_window_and_order():
    out = schedule_segments(
        [C("a", 1, 4, 2, 20), C("b", 2, 3, 0, 30)],
        dialogue_intervals=[],
    )
    pa, pb = out.placements["a"], out.placements["b"]
    assert pa == (2, 6)       # 窗口内最早
    assert pb[0] >= pa[1]     # 顺序且不重叠
    assert pb == (6, 9)       # 首尾可相接


def test_segments_can_touch():
    out = schedule_segments(
        [C(1, 1, 5, 0, 5), C(2, 2, 5, 5, 10)],
        [],
    )
    assert out.scheduled_count == 2
    assert out.placements[1] == (0, 5)
    assert out.placements[2] == (5, 10)


def test_maximize_count_tradeoff_skips_early_blocker():
    # 段1 无论放哪都会堵死段2、段3；跳过段1 可排 2、3 两段
    cands = [
        C(1, 1, 50, 0, 60),
        C(2, 2, 30, 0, 40),
        C(3, 3, 30, 30, 70),
    ]
    out = schedule_segments(cands, [])
    assert out.scheduled_count == 2
    assert 1 not in out.placements
    assert out.placements[2] == (0, 30)
    assert out.placements[3] == (30, 60)
    uns = dict(out.unscheduled)
    assert uns[1] == "skipped_to_fit_more_segments"


def test_preserve_preferred_start_single():
    out = schedule_segments([C(1, 1, 5, 0, 20, pref=15)], [])
    assert out.placements[1] == (15, 20)
    assert out.preserved_count == 1
    # 无原起点时退化为最早起点
    out2 = schedule_segments([C(1, 1, 5, 0, 20)], [])
    assert out2.placements[1] == (0, 5)
    assert out2.preserved_count == 0


def test_preserve_more_original_starts_beats_earliest():
    # 字典序最早方案是 (0,4)，0 个保住；(6,10) 可保住两个原定起点
    cands = [
        C(1, 1, 4, 0, 14, pref=6),
        C(2, 2, 4, 4, 18, pref=10),
    ]
    out = schedule_segments(cands, [])
    assert out.scheduled_count == 2
    assert out.placements[1] == (6, 10)
    assert out.placements[2] == (10, 14)
    assert out.preserved_count == 2


def test_fixed_locked_segment_bounds_order():
    # 固定的段2 在 [50,60)：段1 必须在 50 前结束，段3 必须 60 后开始
    cands = [
        C(1, 1, 10, 45, 60),                 # 起点 45..50，都会越过 50 -> 只能跳过
        C(2, 2, 10, 0, 100, fixed=50, fixed_end=60),
        C(3, 3, 5, 55, 70),                  # 最早合法起点 60
    ]
    out = schedule_segments(cands, [])
    assert 1 not in out.placements
    assert out.placements[3] == (60, 65)
    fixed_items = [p for p in out.items if p.fixed]
    assert [(p.start, p.end) for p in fixed_items] == [(50, 60)]


def test_dialogue_blocks_every_start():
    out = schedule_segments(
        [C(1, 1, 10, 0, 20)],
        [(0, 10), (10, 20)],
    )
    assert out.scheduled_count == 0
    assert dict(out.unscheduled)[1] == "no_free_slot_before_dialogue"


def test_window_too_short_reason():
    out = schedule_segments([C(1, 1, 10, 100, 104)], [])
    assert out.scheduled_count == 0
    assert dict(out.unscheduled)[1] == "window_too_short"


def test_result_is_globally_valid():
    cands = [
        C(1, 1, 4, 0, 30, pref=22),
        C(2, 2, 6, 5, 40, pref=5),
        C(3, 3, 3, 20, 60),
        C(4, 4, 8, 40, 80, pref=60),
    ]
    dialogues = [(10, 14), (30, 36)]
    out = schedule_segments(cands, dialogues)

    # 窗口
    for key, (s, e) in out.placements.items():
        c = next(x for x in cands if x.key == key)
        assert c.window_start <= s and e <= c.window_end
        assert e - s == c.duration
        # 避开对白
        for ds, de in dialogues:
            assert e <= ds or s >= de
    # 顺序 + 彼此错开（首尾可接）
    placed = sorted(
        ((c.order_index, out.placements[c.key]) for c in cands if c.key in out.placements),
    )
    for (oi1, (_, e1)), (oi2, (s2, _)) in zip(placed, placed[1:]):
        assert oi1 < oi2 and e1 <= s2


# ---------------------------------------------------------------------------
# 穷举 oracle：随机小实例上对照“最大数量 / 最多保住 / 字典序”
# ---------------------------------------------------------------------------

def _bruteforce(cands, dialogues):
    blocked = merge_intervals(dialogues)
    options = []
    movable = [c for c in cands if c.fixed_start is None]
    for c in movable:
        starts = feasible_starts_for(c, blocked)
        options.append([None] + starts)

    best_key = None
    for combo in itertools.product(*options):
        t = 0
        count = 0
        preserves = 0
        start_sum = 0
        ok = True
        for c, choice in zip(movable, combo):
            if choice is None:
                continue
            if choice < t:
                ok = False
                break
            end = choice + c.duration
            count += 1
            start_sum += choice
            if c.preferred_start == choice:
                preserves += 1
            t = end
        if not ok:
            continue
        # 最大化 count、preserves、-start_sum（即起点和最小）
        key = (count, preserves, -start_sum)
        if best_key is None or key > best_key:
            best_key = key
    return best_key


@pytest.mark.parametrize("seed", range(80))
def test_dp_matches_bruteforce_oracle(seed):
    rng = random.Random(seed)
    n = rng.randint(1, 5)
    T = 40
    cands = []
    for i in range(n):
        dur = rng.randint(1, 5)
        ws = rng.randint(0, T - dur)
        slack = rng.randint(0, 12)
        we = min(T, ws + dur + slack)
        pref = rng.choice([None, None, rng.randint(ws, max(ws, we - dur))])
        cands.append(C(i, i + 1, dur, ws, we, pref=pref))

    dialogues = []
    for _ in range(rng.randint(0, 2)):
        a = rng.randint(0, T - 4)
        b = a + rng.randint(1, 4)
        dialogues.append((a, b))

    out = schedule_segments(cands, dialogues)
    bf_count, bf_pres, bf_neg_sum = _bruteforce(cands, dialogues)

    assert out.scheduled_count == bf_count, (
        seed,
        [(c.window_start, c.window_end, c.duration) for c in cands],
        dialogues,
    )
    assert out.preserved_count == bf_pres

    start_sum = sum(s for s, _ in out.placements.values())
    assert -start_sum == bf_neg_sum

    # 重建出的方案必须真实可行：窗口、顺序、错开、避开对白
    blocked = merge_intervals(dialogues)
    ordered = sorted(
        (c for c in cands if c.key in out.placements), key=lambda c: c.order_index
    )
    prev_end = 0
    for c in ordered:
        s, e = out.placements[c.key]
        assert c.window_start <= s and e <= c.window_end
        assert s >= prev_end
        assert all(e <= bs or s >= be for bs, be in blocked)
        prev_end = e
