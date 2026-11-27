"""业务工作流：短片 / 对白 / 解说 / 录音锁定 / 原子重排期。

所有函数只使用同一个 SQLite 连接，不在内部 commit；
由 API 依赖在请求成功后统一 commit、抛错时 rollback，
因此“对白、录音状态和排期”要么一起生效，要么一起回滚。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from .db import dialogue_to_dict, segment_to_dict
from .scheduler import ScheduleCandidate, schedule_segments
from .wavutil import WavValidationError, read_pcm_wav


MAX_SEGMENTS = 20
MAX_FILM_DURATION = 600


class DomainError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# 通用读取
# ---------------------------------------------------------------------------

def get_film_or_404(conn: sqlite3.Connection, film_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM films WHERE id = ?", (film_id,)).fetchone()
    if row is None:
        raise DomainError(404, "film_not_found", f"找不到短片 id={film_id}")
    return row


def get_segment_or_404(conn: sqlite3.Connection, segment_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM segments WHERE id = ?", (segment_id,)).fetchone()
    if row is None:
        raise DomainError(404, "segment_not_found", f"找不到解说段 id={segment_id}")
    return row


def list_dialogues(conn: sqlite3.Connection, film_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM dialogues WHERE film_id = ? ORDER BY ord, start_sec, id",
            (film_id,),
        ).fetchall()
    )


def list_segments(conn: sqlite3.Connection, film_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM segments WHERE film_id = ? ORDER BY order_index, id",
            (film_id,),
        ).fetchall()
    )


def touch_film(conn: sqlite3.Connection, film_id: int) -> None:
    conn.execute("UPDATE films SET updated_at = datetime('now') WHERE id = ?", (film_id,))


# ---------------------------------------------------------------------------
# 短片
# ---------------------------------------------------------------------------

def create_film(conn: sqlite3.Connection, duration: int, title: Optional[str]) -> dict[str, Any]:
    cur = conn.execute(
        "INSERT INTO films (title, duration) VALUES (?, ?)",
        (title or "未命名短片", duration),
    )
    film_id = cur.lastrowid
    row = get_film_or_404(conn, film_id)
    return film_to_dict(conn, row)


def update_film_title(conn: sqlite3.Connection, film_id: int, title: str) -> dict[str, Any]:
    get_film_or_404(conn, film_id)
    conn.execute("UPDATE films SET title = ?, updated_at = datetime('now') WHERE id = ?", (title, film_id))
    return film_detail(conn, film_id)


def list_films(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM films ORDER BY id DESC").fetchall()
    return [_film_summary(conn, r) for r in rows]


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def _validate_dialogue(film: sqlite3.Row, start: int, end: int) -> None:
    if start < 0 or end <= start or end > film["duration"]:
        raise DomainError(
            422,
            "invalid_dialogue_interval",
            f"对白时段非法：要求 0 <= start < end <= 片长({film['duration']})，"
            f"收到 [{start}, {end})",
            {"start": start, "end": end, "duration": film["duration"]},
        )


def _validate_window(film: sqlite3.Row, ws: int, we: int, duration: int) -> None:
    if ws < 0 or we <= ws or we > film["duration"]:
        raise DomainError(
            422,
            "invalid_segment_window",
            f"可播窗口非法：要求 0 <= window_start < window_end <= 片长"
            f"({film['duration']})，收到 [{ws}, {we})",
            {"window_start": ws, "window_end": we, "duration": film["duration"]},
        )
    if duration < 1:
        raise DomainError(422, "invalid_duration", "解说时长必须 >= 1 整秒")


def _normalize_orders(items: list[Any], existing_orders: set[int]) -> list[int]:
    """返回每段对应的 order_index；全显式或全省略。"""
    provided = [it.order_index for it in items]
    if any(o is not None for o in provided) and not all(o is not None for o in provided):
        raise DomainError(
            422,
            "ambiguous_order",
            "order_index 必须全部提供，或全部省略后按数组顺序编号",
        )
    if all(o is not None for o in provided):
        orders = [int(o) for o in provided]  # type: ignore[arg-type]
        if any(o < 1 for o in orders):
            raise DomainError(422, "invalid_order", "order_index 必须从 1 开始")
        if len(set(orders)) != len(orders):
            raise DomainError(422, "duplicate_order", "同一短片内 order_index 不能重复")
        clash = sorted(set(orders) & existing_orders)
        if clash:
            raise DomainError(
                409,
                "order_exists",
                f"这些 order_index 已存在：{clash}；整表替换请用 PUT，追加请省略编号",
                {"orders": clash},
            )
        return orders

    next_order = (max(existing_orders) + 1) if existing_orders else 1
    return list(range(next_order, next_order + len(items)))


# ---------------------------------------------------------------------------
# 对白录入 / 更新（更新即触发碰撞判定 + 原子重排）
# ---------------------------------------------------------------------------

def replace_dialogues(conn: sqlite3.Connection, film_id: int, dialogues: list[Any]) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    for d in dialogues:
        _validate_dialogue(film, d.start, d.end)

    conn.execute("DELETE FROM dialogues WHERE film_id = ?", (film_id,))
    for ord_idx, d in enumerate(dialogues):
        conn.execute(
            "INSERT INTO dialogues (film_id, ord, start_sec, end_sec, speaker, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (film_id, ord_idx, d.start, d.end, d.speaker, d.text),
        )

    result = reevaluate_and_schedule(conn, film_id, trigger="dialogues_replaced")
    detail = film_detail(conn, film_id)
    detail["schedule_run"] = result
    return detail


def append_dialogues(conn: sqlite3.Connection, film_id: int, dialogues: list[Any]) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    for d in dialogues:
        _validate_dialogue(film, d.start, d.end)

    base = conn.execute(
        "SELECT COALESCE(MAX(ord), -1) AS m FROM dialogues WHERE film_id = ?", (film_id,)
    ).fetchone()["m"]
    for k, d in enumerate(dialogues):
        conn.execute(
            "INSERT INTO dialogues (film_id, ord, start_sec, end_sec, speaker, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (film_id, base + 1 + k, d.start, d.end, d.speaker, d.text),
        )

    result = reevaluate_and_schedule(conn, film_id, trigger="dialogues_appended")
    detail = film_detail(conn, film_id)
    detail["schedule_run"] = result
    return detail


# ---------------------------------------------------------------------------
# 解说录入
# ---------------------------------------------------------------------------

def replace_segments(conn: sqlite3.Connection, film_id: int, items: list[Any]) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    if len(items) > MAX_SEGMENTS:
        raise DomainError(422, "too_many_segments", f"解说段最多 {MAX_SEGMENTS} 段，收到 {len(items)} 段")
    for it in items:
        _validate_window(film, it.window_start, it.window_end, it.duration)

    conn.execute("DELETE FROM segments WHERE film_id = ?", (film_id,))
    orders = _normalize_orders(items, set())
    for order_idx, it in zip(orders, items):
        conn.execute(
            "INSERT INTO segments (film_id, order_index, window_start, window_end, duration) "
            "VALUES (?, ?, ?, ?, ?)",
            (film_id, order_idx, it.window_start, it.window_end, it.duration),
        )

    result = run_scheduling(conn, film_id, trigger="segments_replaced")
    detail = film_detail(conn, film_id)
    detail["schedule_run"] = result
    return detail


def append_segments(conn: sqlite3.Connection, film_id: int, items: list[Any]) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    existing = list_segments(conn, film_id)
    if len(existing) + len(items) > MAX_SEGMENTS:
        raise DomainError(
            422,
            "too_many_segments",
            f"解说段最多 {MAX_SEGMENTS} 段：已有 {len(existing)}，"
            f"本次 {len(items)}，合计 {len(existing) + len(items)}",
        )
    for it in items:
        _validate_window(film, it.window_start, it.window_end, it.duration)

    existing_orders = {r["order_index"] for r in existing}
    orders = _normalize_orders(items, existing_orders)
    for order_idx, it in zip(orders, items):
        conn.execute(
            "INSERT INTO segments (film_id, order_index, window_start, window_end, duration) "
            "VALUES (?, ?, ?, ?, ?)",
            (film_id, order_idx, it.window_start, it.window_end, it.duration),
        )

    result = run_scheduling(conn, film_id, trigger="segments_appended")
    detail = film_detail(conn, film_id)
    detail["schedule_run"] = result
    return detail


def intake(conn: sqlite3.Connection, film_id: int, dialogues: list[Any], segments: list[Any]) -> dict[str, Any]:
    """一次性提交对白表 + 解说段（初始录入）。"""
    film = get_film_or_404(conn, film_id)
    if len(segments) > MAX_SEGMENTS:
        raise DomainError(422, "too_many_segments", f"解说段最多 {MAX_SEGMENTS} 段，收到 {len(segments)} 段")
    for d in dialogues:
        _validate_dialogue(film, d.start, d.end)
    for it in segments:
        _validate_window(film, it.window_start, it.window_end, it.duration)

    conn.execute("DELETE FROM dialogues WHERE film_id = ?", (film_id,))
    conn.execute("DELETE FROM segments WHERE film_id = ?", (film_id,))

    for ord_idx, d in enumerate(dialogues):
        conn.execute(
            "INSERT INTO dialogues (film_id, ord, start_sec, end_sec, speaker, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (film_id, ord_idx, d.start, d.end, d.speaker, d.text),
        )

    orders = _normalize_orders(segments, set())
    for order_idx, it in zip(orders, segments):
        conn.execute(
            "INSERT INTO segments (film_id, order_index, window_start, window_end, duration) "
            "VALUES (?, ?, ?, ?, ?)",
            (film_id, order_idx, it.window_start, it.window_end, it.duration),
        )

    result = run_scheduling(conn, film_id, trigger="intake")
    detail = film_detail(conn, film_id)
    detail["schedule_run"] = result
    return detail


# ---------------------------------------------------------------------------
# 对白补标后的碰撞判定
# ---------------------------------------------------------------------------

def _overlaps_any(start: int, end: int, intervals: list[tuple[int, int]]) -> bool:
    return any(max(start, ds) < min(end, de) for ds, de in intervals)


def reevaluate_locked_against_dialogues(conn: sqlite3.Connection, film_id: int) -> list[int]:
    """已录锁定段：不撞新对白 -> 原位保留；撞到 -> 待补录并保留原时段。

    返回新标记为待补录的 segment id 列表。
    """
    dialogue_rows = list_dialogues(conn, film_id)
    intervals = [(r["start_sec"], r["end_sec"]) for r in dialogue_rows]

    collided_ids: list[int] = []
    for seg in list_segments(conn, film_id):
        if seg["record_status"] != "locked":
            continue
        start = seg["recorded_start"]
        end = seg["recorded_end"]
        if start is None or end is None:  # 防御：锁定段必有实录
            start, end = seg["scheduled_start"], seg["scheduled_end"]
        if start is None or end is None:
            continue
        if _overlaps_any(start, end, intervals):
            # 保留原时段（若已有 original 则不覆盖最早的原始时段）
            conn.execute(
                """
                UPDATE segments
                   SET record_status = 'pending_rerecord',
                       original_start = COALESCE(original_start, scheduled_start),
                       original_end   = COALESCE(original_end, scheduled_end),
                       updated_at = datetime('now')
                 WHERE id = ?
                """,
                (seg["id"],),
            )
            collided_ids.append(seg["id"])
    return collided_ids


def reevaluate_and_schedule(conn: sqlite3.Connection, film_id: int, trigger: str) -> dict[str, Any]:
    collided = reevaluate_locked_against_dialogues(conn, film_id)
    run = run_scheduling(conn, film_id, trigger=trigger)
    run["newly_pending_rerecord_ids"] = collided
    return run


# ---------------------------------------------------------------------------
# 排期
# ---------------------------------------------------------------------------

def run_scheduling(conn: sqlite3.Connection, film_id: int, trigger: str = "manual") -> dict[str, Any]:
    get_film_or_404(conn, film_id)
    dialogue_rows = list_dialogues(conn, film_id)
    dialogue_intervals = [(r["start_sec"], r["end_sec"]) for r in dialogue_rows]
    seg_rows = list_segments(conn, film_id)

    candidates: list[ScheduleCandidate] = []
    for seg in seg_rows:
        status = seg["record_status"]
        if status == "locked" and seg["scheduled_start"] is not None:
            candidates.append(
                ScheduleCandidate(
                    key=seg["id"],
                    order_index=seg["order_index"],
                    duration=seg["duration"],
                    window_start=seg["window_start"],
                    window_end=seg["window_end"],
                    fixed_start=seg["scheduled_start"],
                    fixed_end=seg["scheduled_end"],
                )
            )
            continue

        # 可排段：待补录优先以保留的原时段起点为“原定起点”，
        # 否则用当前排期起点。
        preferred: Optional[int] = None
        if status == "pending_rerecord":
            preferred = seg["original_start"]
        if preferred is None:
            preferred = seg["scheduled_start"]

        candidates.append(
            ScheduleCandidate(
                key=seg["id"],
                order_index=seg["order_index"],
                duration=seg["duration"],
                window_start=seg["window_start"],
                window_end=seg["window_end"],
                preferred_start=preferred,
            )
        )

    outcome = schedule_segments(candidates, dialogue_intervals)

    # 持久化新排期
    reason_map = dict(outcome.unscheduled)
    for seg in seg_rows:
        sid = seg["id"]
        if seg["record_status"] == "locked" and seg["scheduled_start"] is not None:
            conn.execute("UPDATE segments SET unschedule_reason = NULL WHERE id = ?", (sid,))
            continue
        if sid in outcome.placements:
            s, e = outcome.placements[sid]
            conn.execute(
                "UPDATE segments SET scheduled_start = ?, scheduled_end = ?, "
                "unschedule_reason = NULL, updated_at = datetime('now') WHERE id = ?",
                (s, e, sid),
            )
        else:
            conn.execute(
                "UPDATE segments SET scheduled_start = NULL, scheduled_end = NULL, "
                "unschedule_reason = ?, updated_at = datetime('now') WHERE id = ?",
                (reason_map.get(sid, "unscheduled"), sid),
            )

    touch_film(conn, film_id)

    result = {
        "trigger": trigger,
        "candidate_count": outcome.candidate_count,
        "scheduled_count": outcome.scheduled_count,
        "unscheduled_count": outcome.unscheduled_count,
        "preserved_original_starts": outcome.preserved_count,
        "placements": [
            {"segment_id": k, "start": s, "end": e}
            for k, (s, e) in sorted(outcome.placements.items(), key=lambda kv: kv[0])
        ],
        "unscheduled": [
            {"segment_id": k, "reason": reason} for k, reason in outcome.unscheduled
        ],
        "timeline": [
            {
                "segment_id": p.key,
                "order_index": p.order_index,
                "start": p.start,
                "end": p.end,
                "fixed_locked": p.fixed,
                "preserved_original_start": p.preserved,
            }
            for p in outcome.items
        ],
    }

    conn.execute(
        "INSERT INTO schedule_runs "
        "(film_id, trigger_reason, candidate_count, scheduled_count, unscheduled_count, "
        "preserved_count, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            film_id,
            trigger,
            outcome.candidate_count,
            outcome.scheduled_count,
            outcome.unscheduled_count,
            outcome.preserved_count,
            json.dumps(result, ensure_ascii=False),
        ),
    )
    return result


# ---------------------------------------------------------------------------
# 实录与锁定
# ---------------------------------------------------------------------------

def submit_recording(
    conn: sqlite3.Connection,
    segment_id: int,
    start: int,
    end: int,
    *,
    wav_bytes: Optional[bytes] = None,
    wav_filename: Optional[str] = None,
    media: Any = None,
) -> dict[str, Any]:
    """提交一次实录。

    锁定口径与 v1 完全一致：``[start, end)`` 必须与当前排期逐秒相等。

    WAV 规则（全部校验通过后才写库 / 替换文件指针，因此任何校验失败都会
    保留原实录区间、锁定状态与原 WAV）：

    * 附了文件就必须是 PCM WAV，且时长等于 ``end - start``；
    * 每次成功提交都是一次新的 take：``recording_revision + 1``；
    * 本次没附新 WAV 时，当前 take 的 wav_* 指针一律置空，
      **绝不沿用上一 take 的文件**（即使新旧区间逐秒相同）。
    """
    seg = get_segment_or_404(conn, segment_id)

    if seg["scheduled_start"] is None or seg["scheduled_end"] is None:
        raise DomainError(
            409,
            "segment_not_scheduled",
            "该段当前没有有效排期（未排期），无法核对并锁定实录时段",
            {"segment_id": segment_id},
        )

    expected_start, expected_end = seg["scheduled_start"], seg["scheduled_end"]
    if (start, end) != (expected_start, expected_end):
        raise DomainError(
            409,
            "interval_mismatch",
            "实录时段与当前排期不一致，不能锁定；请按当前排期重录后再提交",
            {
                "segment_id": segment_id,
                "expected": {"start": expected_start, "end": expected_end},
                "actual": {"start": start, "end": end},
            },
        )

    # ---- 先完整校验 WAV（此时尚未做任何 UPDATE，旧实录/旧文件原样保留）----
    wav_relpath: Optional[str] = None
    wav_sha: Optional[str] = None
    wav_duration: Optional[float] = None
    wav_size: Optional[int] = None
    safe_name: Optional[str] = None

    if wav_bytes is not None:
        try:
            info = read_pcm_wav(wav_bytes)
        except WavValidationError as exc:
            raise DomainError(422, exc.code, exc.message, exc.extra) from exc

        expected_wav_seconds = end - start
        if not info.duration_matches(expected_wav_seconds):
            raise DomainError(
                422,
                "wav_duration_mismatch",
                f"WAV 时长 {info.duration_sec:.3f}s 与实录时长 "
                f"{expected_wav_seconds}s（[{start},{end})）不一致",
                {
                    "segment_id": segment_id,
                    "expected_duration_seconds": expected_wav_seconds,
                    "actual_duration_seconds": round(info.duration_sec, 3),
                    "tolerance_seconds": 0.1,
                },
            )

        if media is None:  # 防御：正常路由一定会注入 MediaStore
            raise DomainError(500, "media_store_unavailable", "文件存储未配置")
        wav_relpath, wav_sha, wav_size = media.store_wav(wav_bytes)
        wav_duration = info.duration_sec
        raw_name = (wav_filename or "").strip()
        if raw_name:
            # 只保留文件名部分，防止客户端传路径。
            safe_name = raw_name.replace("\\", "/").split("/")[-1][:200] or None

    # 完全一致 -> 锁定。若此前是待补录，说明补录合格，清掉保留的原时段。
    # 注意：未附新 WAV 时 wav_* 显式写 NULL，不保留旧 take 的文件指针。
    conn.execute(
        """
        UPDATE segments
           SET record_status = 'locked',
               recorded_start = ?, recorded_end = ?,
               original_start = NULL, original_end = NULL,
               recording_revision = recording_revision + 1,
               wav_relpath = ?, wav_sha256 = ?, wav_duration_sec = ?,
               wav_size_bytes = ?, wav_filename = ?,
               wav_updated_at = CASE WHEN ? IS NULL THEN NULL
                                     ELSE datetime('now') END,
               updated_at = datetime('now')
         WHERE id = ?
        """,
        (
            start,
            end,
            wav_relpath,
            wav_sha,
            wav_duration,
            wav_size,
            safe_name,
            wav_sha,  # 仅用于判断 wav_updated_at
            segment_id,
        ),
    )
    row = get_segment_or_404(conn, segment_id)
    return {"locked": True, "wav_attached": wav_sha is not None, "segment": segment_to_dict(row)}


def get_current_wav_file(conn: sqlite3.Connection, segment_id: int, media: Any) -> tuple[sqlite3.Row, Any, str]:
    """返回 (segment 行, WAV 绝对路径, 下载文件名)；不存在时抛对应 DomainError。"""
    seg = get_segment_or_404(conn, segment_id)
    keys = set(seg.keys())
    rel = seg["wav_relpath"] if "wav_relpath" in keys else None
    if not rel or not seg["wav_sha256"]:
        raise DomainError(
            404,
            "wav_not_attached",
            "该段当前实录没有 WAV：可能提交时未附文件，或下一次提交未带新 WAV 后旧文件关联已解除",
            {"segment_id": segment_id},
        )
    path = media.wav_abs_path(rel)
    if not path.is_file():
        raise DomainError(
            410,
            "wav_file_missing",
            "该段实录的 WAV 元数据存在，但存储中的文件已丢失",
            {"segment_id": segment_id, "wav_sha256": seg["wav_sha256"]},
        )
    download_name = f"seg{segment_id}_{seg['recorded_start']}-{seg['recorded_end']}.wav"
    return seg, path, download_name


# ---------------------------------------------------------------------------
# 组装响应
# ---------------------------------------------------------------------------

def _stats(segments: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "segment_count": len(segments),
        "scheduled_count": sum(1 for s in segments if s["is_scheduled"]),
        "unscheduled_count": sum(1 for s in segments if not s["is_scheduled"]),
        "locked_count": sum(1 for s in segments if s["locked"]),
        "pending_rerecord_count": sum(1 for s in segments if s["needs_rerecord"]),
        "rerecord_scheduled_count": sum(
            1 for s in segments if s["needs_rerecord"] and s["is_scheduled"]
        ),
        "rerecord_unscheduled_count": sum(
            1 for s in segments if s["needs_rerecord"] and not s["is_scheduled"]
        ),
    }


def _film_summary(conn: sqlite3.Connection, film: sqlite3.Row) -> dict[str, Any]:
    segs = [segment_to_dict(r) for r in list_segments(conn, film["id"])]
    return {
        "id": film["id"],
        "title": film["title"],
        "duration": film["duration"],
        "created_at": film["created_at"],
        "updated_at": film["updated_at"],
        "stats": _stats(segs),
    }


def film_to_dict(conn: sqlite3.Connection, film: sqlite3.Row) -> dict[str, Any]:
    return _film_summary(conn, film)


def film_detail(conn: sqlite3.Connection, film_id: int) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    dialogues = [dialogue_to_dict(r) for r in list_dialogues(conn, film_id)]
    segments = [segment_to_dict(r) for r in list_segments(conn, film_id)]
    detail = {
        "id": film["id"],
        "title": film["title"],
        "duration": film["duration"],
        "created_at": film["created_at"],
        "updated_at": film["updated_at"],
        "dialogues": dialogues,
        "segments": segments,
        "stats": _stats(segments),
    }
    # 交接就绪摘要（懒导入避免与 handoff -> services 的导入形成环）。
    # 不做磁盘文件检查，只依据 DB 指针给出可发布性与最近成功包。
    from . import handoff as _handoff

    evaluation = _handoff.evaluate_handoff(conn, film_id, None)
    latest = _handoff.latest_ready_row(conn, film_id)
    detail["handoff"] = {
        "ready_to_publish": evaluation["complete"],
        "missing": evaluation["missing"],
        "publish_url": f"/films/{film_id}/handoff-packages",
        "mixer_download_url": (
            f"/films/{film_id}/handoff/download" if latest is not None else None
        ),
        "latest_package": (
            {"id": latest["id"], "package_no": latest["package_no"]}
            if latest is not None
            else None
        ),
    }
    return detail


def schedule_view(conn: sqlite3.Connection, film_id: int) -> dict[str, Any]:
    detail = film_detail(conn, film_id)
    segments = detail["segments"]

    scheduled = [
        {
            "segment_id": s["id"],
            "order_index": s["order_index"],
            "start": s["scheduled_start"],
            "end": s["scheduled_end"],
            "duration": s["duration"],
            "status": s["status"],
            "status_zh": s["status_zh"],
            "needs_rerecord": s["needs_rerecord"],
            "locked": s["locked"],
            "original_start": s["original_start"],
            "original_end": s["original_end"],
        }
        for s in segments
        if s["is_scheduled"]
    ]
    unscheduled = [
        {
            "segment_id": s["id"],
            "order_index": s["order_index"],
            "status": s["status"],
            "status_zh": s["status_zh"],
            "needs_rerecord": s["needs_rerecord"],
            "reason": s["unschedule_reason"],
        }
        for s in segments
        if not s["is_scheduled"]
    ]
    rerecord_queue = [
        {
            "segment_id": s["id"],
            "order_index": s["order_index"],
            "current_schedule": (
                {"start": s["scheduled_start"], "end": s["scheduled_end"]}
                if s["is_scheduled"]
                else None
            ),
            "original_interval": (
                {"start": s["original_start"], "end": s["original_end"]}
                if s["original_start"] is not None
                else None
            ),
            "recorded_interval": (
                {"start": s["recorded_start"], "end": s["recorded_end"]}
                if s["recorded_start"] is not None
                else None
            ),
            "is_scheduled": s["is_scheduled"],
            "status_zh": s["status_zh"],
        }
        for s in segments
        if s["needs_rerecord"]
    ]

    last_run_row = conn.execute(
        "SELECT * FROM schedule_runs WHERE film_id = ? ORDER BY id DESC LIMIT 1",
        (film_id,),
    ).fetchone()
    last_run = None
    if last_run_row is not None:
        last_run = {
            "id": last_run_row["id"],
            "trigger": last_run_row["trigger_reason"],
            "candidate_count": last_run_row["candidate_count"],
            "scheduled_count": last_run_row["scheduled_count"],
            "unscheduled_count": last_run_row["unscheduled_count"],
            "preserved_original_starts": last_run_row["preserved_count"],
            "created_at": last_run_row["created_at"],
        }

    return {
        "film_id": film_id,
        "duration": detail["duration"],
        "dialogues": detail["dialogues"],
        "scheduled": scheduled,
        "unscheduled": unscheduled,
        "rerecord_queue": rerecord_queue,
        "stats": detail["stats"],
        "last_run": last_run,
    }
