"""/docs 一键演示：构造“对白补标 -> 已录段撞对白 -> 待补录 + 重排”的完整场景。"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import services
from .schemas import DialogueIn, SegmentIn


def seed_demo(conn: sqlite3.Connection) -> dict[str, Any]:
    film = services.create_film(
        conn, duration=120, title="演示短片：补标对白后的补录排期（120 秒）"
    )
    film_id = film["id"]

    # 初始对白：[10,16) 与 [60,68)
    dialogues = [
        DialogueIn(start=10, end=16, speaker="旁白", text="初始对白 A"),
        DialogueIn(start=60, end=68, speaker="主角", text="初始对白 B"),
    ]
    # 按剧情排列的 5 段解说；第 5 段窗口装不下时长 -> 未排期
    segments = [
        SegmentIn(order_index=1, window_start=0, window_end=30, duration=6),
        SegmentIn(order_index=2, window_start=20, window_end=50, duration=8),
        SegmentIn(order_index=3, window_start=40, window_end=90, duration=10),
        SegmentIn(order_index=4, window_start=70, window_end=115, duration=8),
        SegmentIn(order_index=5, window_start=100, window_end=104, duration=10),
    ]
    before = services.intake(conn, film_id, dialogues, segments)

    # 锁定前两段的实录（实录时段与现排期完全一致）
    locked: list[dict[str, Any]] = []
    for seg in before["segments"][:2]:
        res = services.submit_recording(
            conn, seg["id"], seg["scheduled_start"], seg["scheduled_end"]
        )
        locked.append(
            {"segment_id": seg["id"], "interval": [seg["scheduled_start"], seg["scheduled_end"]]}
        )

    after_lock = services.film_detail(conn, film_id)

    # 补标对白：新增 [22,27)，正好撞上第 2 段已录区间 [20,28)
    updated_dialogues = [
        DialogueIn(start=10, end=16, speaker="旁白", text="初始对白 A"),
        DialogueIn(start=22, end=27, speaker="配角", text="补标对白 C（新增）"),
        DialogueIn(start=60, end=68, speaker="主角", text="初始对白 B"),
    ]
    after_update = services.replace_dialogues(conn, film_id, updated_dialogues)

    return {
        "message": "演示数据已创建：补标的 [22,27) 对白撞上第 2 段已录解说 [20,28)",
        "film_id": film_id,
        "try_in_docs": {
            "查询全量状态": f"GET /films/{film_id}",
            "查询排期视图": f"GET /films/{film_id}/schedule",
            "补录队列（哪些解说要重录）": f"GET /films/{film_id}/rerecord-queue",
            "再次重排": f"POST /films/{film_id}/schedule/run",
            "提交补录实录（须与新排期完全一致才能锁定）": f"POST /segments/{{segment_id}}/recording",
        },
        "locked_before_dialogue_update": locked,
        "state_after_initial_schedule_and_lock": after_lock,
        "state_after_supplementary_dialogue_update": after_update,
        "walkthrough": [
            "1) 初始排期：段1 [0,6)、段2 [20,28)、段3 [40,50)、段4 [70,78)；段5 因窗口长度不足未排。",
            "2) 段1、段2 用与排期一致的实录锁定。",
            "3) PUT /films/{id}/dialogues 补标 [22,27) 对白。",
            "4) 段1 [0,6) 不撞新对白 -> 保持 locked 原位；段2 [20,28) 与 [22,27) 严格重叠 -> pending_rerecord，original_* 保留 [20,28)。",
            "5) 同一事务内为未录段与待补录段重排：段2 移到 [27,35)（与对白首尾相接，允许），段3 [40,50)、段4 [70,78) 保住原定起点。",
            "6) 对段2 用新排期 [27,35) POST /segments/{id}/recording 即可重新锁定；提交其它时段会收到 409。",
        ],
    }
