"""/docs 一键演示场景。

* ``seed_demo``：对白补标 -> 已录段撞对白 -> 待补录 + 重排（初始锁定带示例 WAV）。
* ``seed_handoff_demo``：全部段落已按排期锁定、每段都附时长匹配的 PCM WAV，
  并成功发布一个交接 ZIP —— 混音师入口立刻可下载。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from . import handoff, services
from .schemas import DialogueIn, SegmentIn
from .wavutil import generate_tone_wav


def seed_demo(conn: sqlite3.Connection, media: Any = None) -> dict[str, Any]:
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

    # 锁定前两段的实录（实录时段与现排期完全一致），并附时长一致的示例 PCM WAV
    locked: list[dict[str, Any]] = []
    for i, seg in enumerate(before["segments"][:2]):
        wav_bytes = None
        if media is not None:
            wav_bytes = generate_tone_wav(
                seg["scheduled_end"] - seg["scheduled_start"],
                frequency=330.0 + i * 110.0,
            )
        res = services.submit_recording(
            conn,
            seg["id"],
            seg["scheduled_start"],
            seg["scheduled_end"],
            wav_bytes=wav_bytes,
            wav_filename=f"demo_seg{seg['order_index']}.wav" if wav_bytes else None,
            media=media,
        )
        locked.append(
            {
                "segment_id": seg["id"],
                "interval": [seg["scheduled_start"], seg["scheduled_end"]],
                "wav_attached": res["wav_attached"],
                "wav_download_url": res["segment"]["wav_download_url"],
            }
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
            "下载段1当前实录 WAV": f"GET /segments/{locked[0]['segment_id']}/recording/wav",
            "再次重排": f"POST /films/{film_id}/schedule/run",
            "提交补录实录（须与新排期完全一致才能锁定，可在 /recording/upload 附 WAV）": "POST /segments/{segment_id}/recording",
            "交接演示（全部带 WAV 并已发布）": "POST /demo/handoff-seed",
        },
        "locked_before_dialogue_update": locked,
        "state_after_initial_schedule_and_lock": after_lock,
        "state_after_supplementary_dialogue_update": after_update,
        "walkthrough": [
            "1) 初始排期：段1 [0,6)、段2 [20,28)、段3 [40,50)、段4 [70,78)；段5 因窗口长度不足未排。",
            "2) 段1、段2 用与排期一致的实录锁定，并各附一个时长一致的演示 WAV。",
            "3) PUT /films/{id}/dialogues 补标 [22,27) 对白。",
            "4) 段1 [0,6) 不撞新对白 -> 保持 locked 原位；段2 [20,28) 与 [22,27) 严格重叠 -> pending_rerecord，original_* 保留 [20,28)，旧实录 WAV 也仍可下载。",
            "5) 同一事务内为未录段与待补录段重排：段2 移到 [27,35)（与对白首尾相接，允许），段3 [40,50)、段4 [70,78) 保住原定起点。",
            "6) 对段2 用新排期 [27,35) POST /segments/{id}/recording 并附新 WAV 即可重新锁定；不附新 WAV 时旧 WAV 关联会解除（不能沿用旧文件）。",
        ],
    }


def seed_handoff_demo(conn: sqlite3.Connection, media: Any, *, publish: bool = True) -> dict[str, Any]:
    """造一部 4 段全部可锁定、WAV 齐全的片子，并可选直接发布成功包。"""
    film = services.create_film(
        conn, duration=60, title="交接演示短片：4 段解说全部锁定且 WAV 齐全（60 秒）"
    )
    film_id = film["id"]

    dialogues = [
        DialogueIn(start=50, end=53, speaker="主角", text="片尾对白（不影响解说段）"),
    ]
    segments = [
        SegmentIn(order_index=1, window_start=0, window_end=20, duration=5),
        SegmentIn(order_index=2, window_start=8, window_end=30, duration=6),
        SegmentIn(order_index=3, window_start=20, window_end=45, duration=4),
        SegmentIn(order_index=4, window_start=38, window_end=49, duration=5),
    ]
    intake_view = services.intake(conn, film_id, dialogues, segments)

    takes: list[dict[str, Any]] = []
    for i, seg in enumerate(intake_view["segments"]):
        start, end = seg["scheduled_start"], seg["scheduled_end"]
        wav_bytes = generate_tone_wav(end - start, frequency=300.0 + i * 120.0)
        res = services.submit_recording(
            conn,
            seg["id"],
            start,
            end,
            wav_bytes=wav_bytes,
            wav_filename=f"narr_take_seg{seg['order_index']}.wav",
            media=media,
        )
        takes.append(
            {
                "order_index": seg["order_index"],
                "segment_id": seg["id"],
                "interval": [start, end],
                "wav_duration_seconds": end - start,
                "wav_download_url": res["segment"]["wav_download_url"],
            }
        )

    package_view: Optional[dict[str, Any]] = None
    if publish:
        created = handoff.create_selection(
            conn, film_id, media, note="demo: 首次交接发布", trigger="demo_seed"
        )
        row = handoff.get_package_row_or_404(conn, created["id"])
        selection = json.loads(row["selection_json"])
        tmp_path, manifest = handoff.build_package_zip(
            {"id": row["id"], "package_no": row["package_no"]}, selection, media
        )
        result = handoff.finalize_package(conn, row["id"], media, tmp_path, manifest)
        package_view = result["package"]

    overview = handoff.handoff_overview(conn, film_id, media)

    return {
        "message": (
            "交接演示已创建：4 段解说均已按排期锁定并附带时长匹配的 PCM WAV，"
            + ("且已成功发布 1 个交接 ZIP，混音师可直接下载。" if publish else "尚未发布。")
        ),
        "film_id": film_id,
        "takes": takes,
        "package": package_view,
        "overview": overview,
        "mixer_entry": {
            "stable_download": f"GET /films/{film_id}/handoff/download",
            "dotzip_alias": f"GET /films/{film_id}/handoff.zip",
            "overview": f"GET /films/{film_id}/handoff",
            "package_download": (
                f"GET /handoff-packages/{package_view['id']}/download" if package_view else None
            ),
        },
        "docs_walkthrough": [
            "1) 直接调 GET /films/{film_id}/handoff/download 下载 ZIP（混音师固定入口）。",
            "2) 解压可见 01_seg*.wav ... 与 manifest.csv / manifest.json / MANIFEST.txt，清单按剧情顺序给出文件名和片中起止秒。",
            "3) 缺料报告：新建一部片并录入解说，不锁定 / 不传 WAV，直接 POST /films/{id}/handoff-packages，会收到 409 handoff_incomplete，missing 逐段列出缺 locked_recording 还是 recording_wav。",
            "4) 乐观退回：POST /films/{id}/handoff/selections 拿到 package_id；随后重新提交某段实录但不带 WAV（或补标撞锁定段的对白）；再 POST /handoff-packages/{package_id}/publish -> 409 selection_changed，changes 指出是 recording/wav 变化。",
            "5) 退回后再调 GET /films/{film_id}/handoff/download，拿到的仍是上一次成功发布的 ZIP。",
            "6) 录音师上传 WAV：POST /segments/{segment_id}/recording/upload（/docs 有文件选择器），或对 /segments/{id}/recording 发 multipart，字段 start/end + wav 文件。",
        ],
    }
