"""混音师交接包：材料选定、完整性校验、ZIP + 清单、乐观并发退回。

发布流程（两阶段，打包不持有数据库事务）
----------------------------------------
1. ``create_selection`` 在一个短事务里：
   * 校验每段都有 **locked 实录 + 属于当前 take 的 WAV**，缺什么逐段列出；
   * 计算“材料指纹”（解说清单 / 所用实录 / WAV）；
   * 固化一份选定快照（含每个 WAV 的哈希与 CAS 相对路径）。
2. 路由关闭事务后调用 ``build_package_zip`` 打包；期间其它请求用独立
   连接正常补标对白 / 提交实录（WAL，短事务），不会被打包阻塞。
3. ``finalize_package`` 再开短事务重算指纹：与选定时不一致或当前不再
   完整 -> 包标记 ``rejected`` 并退回本次发布（409 ``selection_changed``），
   旧的 ``ready`` ZIP 原封不动，混音师仍可下载“上次成功发布的包”。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
import time
import zipfile
from typing import Any, Callable, Optional

from .db import segment_to_dict
from .services import DomainError, get_film_or_404, list_segments

STATUS_SELECTED = "selected"
STATUS_READY = "ready"
STATUS_REJECTED = "rejected"

STATUS_ZH = {
    STATUS_SELECTED: "已选定材料·待发布",
    STATUS_READY: "已成功发布",
    STATUS_REJECTED: "已退回（选定后材料发生变化）",
}

MISSING_LOCK = "locked_recording"
MISSING_WAV = "recording_wav"
MISSING_WAV_FILE = "wav_file_missing"

MISSING_ZH = {
    MISSING_LOCK: "已锁定的实录（当前不是 locked）",
    MISSING_WAV: "本次实录的 PCM WAV",
    MISSING_WAV_FILE: "WAV 文件在存储中缺失",
    "narration_segments": "解说段（全片没有任何解说段）",
}

# 测试 / 排障钩子：build_package_zip 组装 ZIP 期间调用，
# 用来在“打包进行中”注入另一个事务的写入。生产环境为 None。
BUILD_HOOK: Optional[Callable[[dict[str, Any]], None]] = None


# ---------------------------------------------------------------------------
# 材料指纹
# ---------------------------------------------------------------------------

def _segment_material(seg: sqlite3.Row) -> dict[str, Any]:
    keys = set(seg.keys())
    return {
        "segment_id": seg["id"],
        "order_index": seg["order_index"],
        "window_start": seg["window_start"],
        "window_end": seg["window_end"],
        "duration": seg["duration"],
        "scheduled_start": seg["scheduled_start"],
        "scheduled_end": seg["scheduled_end"],
        "record_status": seg["record_status"],
        "recorded_start": seg["recorded_start"],
        "recorded_end": seg["recorded_end"],
        "wav_sha256": seg["wav_sha256"] if "wav_sha256" in keys else None,
        "wav_duration_sec": seg["wav_duration_sec"] if "wav_duration_sec" in keys else None,
        "wav_size_bytes": seg["wav_size_bytes"] if "wav_size_bytes" in keys else None,
    }


def compute_fingerprint(conn: sqlite3.Connection, film_id: int) -> str:
    """对“解说清单 + 所用实录 + WAV”的规范化内容取 SHA-256。"""
    film = get_film_or_404(conn, film_id)
    material = {
        "film_duration": film["duration"],
        "segments": [_segment_material(s) for s in list_segments(conn, film_id)],
    }
    blob = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# 交接完整性：每段都要有 locked 实录 + 本次实录 WAV
# ---------------------------------------------------------------------------

def evaluate_handoff(conn: sqlite3.Connection, film_id: int, media: Any) -> dict[str, Any]:
    film = get_film_or_404(conn, film_id)
    rows = list_segments(conn, film_id)

    missing: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []

    if not rows:
        missing.append(
            {
                "segment_id": None,
                "order_index": None,
                "missing": ["narration_segments"],
                "missing_zh": [MISSING_ZH["narration_segments"]],
                "needs_locked_recording": True,
                "needs_wav": True,
            }
        )

    for seg in rows:
        d = segment_to_dict(seg)
        lacks: list[str] = []

        is_locked = seg["record_status"] == "locked" and seg["recorded_start"] is not None
        if not is_locked:
            lacks.append(MISSING_LOCK)

        wav_sha = seg["wav_sha256"]
        wav_ok = bool(wav_sha)
        if wav_ok and media is not None:
            try:
                p = media.wav_abs_path(seg["wav_relpath"])
                if not p.is_file():
                    wav_ok = False
                    lacks.append(MISSING_WAV_FILE)
            except (ValueError, TypeError):
                wav_ok = False
        if not wav_sha:
            lacks.append(MISSING_WAV)
        elif not wav_ok and MISSING_WAV_FILE not in lacks:
            lacks.append(MISSING_WAV)

        has_usable_wav = bool(wav_sha) and wav_ok

        if lacks:
            missing.append(
                {
                    "segment_id": seg["id"],
                    "order_index": seg["order_index"],
                    "missing": lacks,
                    "missing_zh": [MISSING_ZH.get(x, x) for x in lacks],
                    "needs_locked_recording": MISSING_LOCK in lacks,
                    "needs_wav": MISSING_WAV in lacks or MISSING_WAV_FILE in lacks,
                    "status": d["status"],
                    "status_zh": d["status_zh"],
                    "record_status": d["record_status"],
                    "has_wav": d["has_wav"],
                }
            )

        if is_locked and has_usable_wav:
            start, end = seg["recorded_start"], seg["recorded_end"]
            filename = f"{seg['order_index']:02d}_seg{seg['id']}_{start}-{end}.wav"
            items.append(
                {
                    "segment_id": seg["id"],
                    "order_index": seg["order_index"],
                    "start_sec": start,
                    "end_sec": end,
                    "duration_sec": (end - start) if start is not None and end is not None else seg["duration"],
                    "window_start": seg["window_start"],
                    "window_end": seg["window_end"],
                    "duration_def": seg["duration"],
                    "scheduled_start": seg["scheduled_start"],
                    "scheduled_end": seg["scheduled_end"],
                    "filename": filename,
                    "wav_relpath": seg["wav_relpath"],
                    "wav_sha256": wav_sha,
                    "wav_size_bytes": seg["wav_size_bytes"],
                    "original_filename": seg["wav_filename"],
                }
            )

    return {
        "complete": not missing,
        "missing": missing,
        "items": items,
        "fingerprint": compute_fingerprint(conn, film_id),
        "film": {"id": film["id"], "title": film["title"], "duration": film["duration"]},
    }


def _incomplete_error(evaluation: dict[str, Any]) -> DomainError:
    parts = []
    for m in evaluation["missing"]:
        if m["order_index"] is None:
            parts.append("全片没有解说段")
        else:
            parts.append(
                f"第 {m['order_index']} 段(id={m['segment_id']}) 缺少 "
                + "、".join(m["missing_zh"])
            )
    return DomainError(
        409,
        "handoff_incomplete",
        "交接包材料不完整，不能发布：" + "；".join(parts),
        {
            "complete": False,
            "ready": False,
            "missing": evaluation["missing"],
            # 常见命名别名，方便不同调用方/脚本取值
            "missing_segments": evaluation["missing"],
            "incomplete_segments": evaluation["missing"],
            "missing_segment_count": len(
                [m for m in evaluation["missing"] if m["segment_id"] is not None]
            ),
        },
    )


# ---------------------------------------------------------------------------
# 选定材料（两阶段发布的第一阶段）
# ---------------------------------------------------------------------------

def create_selection(
    conn: sqlite3.Connection,
    film_id: int,
    media: Any,
    *,
    note: Optional[str] = None,
    trigger: str = "selection",
) -> dict[str, Any]:
    evaluation = evaluate_handoff(conn, film_id, media)
    if not evaluation["complete"]:
        raise _incomplete_error(evaluation)

    row_no = conn.execute(
        "SELECT COALESCE(MAX(package_no), 0) + 1 AS n FROM handoff_packages WHERE film_id = ?",
        (film_id,),
    ).fetchone()
    package_no = int(row_no["n"])

    selection = {
        "selected_at_fingerprint": evaluation["fingerprint"],
        "film": evaluation["film"],
        "items": evaluation["items"],
    }
    cur = conn.execute(
        """
        INSERT INTO handoff_packages
            (film_id, package_no, status, trigger_reason, note, fingerprint, selection_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            film_id,
            package_no,
            STATUS_SELECTED,
            trigger,
            note,
            evaluation["fingerprint"],
            json.dumps(selection, ensure_ascii=False),
        ),
    )
    pkg = get_package_row_or_404(conn, cur.lastrowid)
    return package_view(conn, pkg)


def get_package_row_or_404(conn: sqlite3.Connection, package_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM handoff_packages WHERE id = ?", (package_id,)).fetchone()
    if row is None:
        raise DomainError(404, "handoff_package_not_found", f"找不到交接包 id={package_id}")
    return row


def latest_ready_row(conn: sqlite3.Connection, film_id: int) -> Optional[sqlite3.Row]:
    get_film_or_404(conn, film_id)
    return conn.execute(
        "SELECT * FROM handoff_packages WHERE film_id = ? AND status = ? ORDER BY id DESC LIMIT 1",
        (film_id, STATUS_READY),
    ).fetchone()


# ---------------------------------------------------------------------------
# 变化对比（选定快照 vs 当前材料）
# ---------------------------------------------------------------------------

def describe_changes(conn: sqlite3.Connection, selection: dict[str, Any]) -> list[dict[str, Any]]:
    current = {m["segment_id"]: m for m in (
        _segment_material(s) for s in list_segments(conn, selection["film"]["id"])
    )}
    changes: list[dict[str, Any]] = []

    selected_ids = [it["segment_id"] for it in selection["items"]]
    current_ids = [sid for sid in current]

    if selected_ids != current_ids:
        changes.append(
            {
                "scope": "narration_list",
                "change": "segments_added_removed_or_reordered",
                "selected_segment_ids": selected_ids,
                "current_segment_ids": current_ids,
            }
        )

    for it in selection["items"]:
        sid = it["segment_id"]
        cur = current.get(sid)
        if cur is None:
            changes.append(
                {"scope": "segment", "segment_id": sid, "order_index": it["order_index"],
                 "changes": ["segment_deleted"]}
            )
            continue

        seg_changes: list[str] = []
        if cur["order_index"] != it["order_index"]:
            seg_changes.append("order_index")
        if (cur["window_start"], cur["window_end"], cur["duration"]) != (
            it.get("window_start"), it.get("window_end"), it.get("duration_def"),
        ):
            seg_changes.append("segment_definition")
        if (cur["scheduled_start"], cur["scheduled_end"]) != (
            it.get("scheduled_start"), it.get("scheduled_end"),
        ):
            seg_changes.append("schedule")
        if (cur["recorded_start"], cur["recorded_end"], cur["record_status"]) != (
            it["start_sec"], it["end_sec"], "locked"
        ):
            seg_changes.append("recording")
        if cur["wav_sha256"] != it["wav_sha256"]:
            seg_changes.append("wav")
        if seg_changes:
            changes.append(
                {
                    "scope": "segment",
                    "segment_id": sid,
                    "order_index": cur["order_index"],
                    "changes": seg_changes,
                    "selected": {
                        "start_sec": it["start_sec"],
                        "end_sec": it["end_sec"],
                        "scheduled_start": it.get("scheduled_start"),
                        "scheduled_end": it.get("scheduled_end"),
                        "record_status": "locked",
                        "wav_sha256": it["wav_sha256"],
                    },
                    "current": {
                        "record_status": cur["record_status"],
                        "start_sec": cur["recorded_start"],
                        "end_sec": cur["recorded_end"],
                        "scheduled_start": cur["scheduled_start"],
                        "scheduled_end": cur["scheduled_end"],
                        "wav_sha256": cur["wav_sha256"],
                    },
                }
            )
    return changes


# ---------------------------------------------------------------------------
# ZIP + 清单
# ---------------------------------------------------------------------------

def _manifest_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for it in items:
        rows.append(
            {
                "order_index": it["order_index"],
                "segment_id": it["segment_id"],
                "filename": it["filename"],
                # 片中起止秒（半开整秒区间 [start_sec, end_sec)）
                "start_sec": it["start_sec"],
                "end_sec": it["end_sec"],
                "start": it["start_sec"],
                "end": it["end_sec"],
                "duration_sec": it["duration_sec"],
                "sha256": it["wav_sha256"],
            }
        )
    return rows


def _write_manifest_csv(rows: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    fieldnames = [
        "order_index", "segment_id", "filename",
        "start_sec", "end_sec", "start", "end",
        "duration_sec", "sha256",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k) for k in fieldnames})
    # utf-8-sig 让 Excel 直接打开不乱码。
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def _write_manifest_txt(film: dict[str, Any], rows: list[dict[str, Any]], package_no: int) -> bytes:
    lines = [
        "# 解说原音交接清单（按剧情顺序排列）",
        f"# 片名：{film['title']}（film_id={film['id']}，片长 {film['duration']}s）",
        f"# 交接包序号：{package_no}",
        "# 时间为片中秒数，区间半开 [start, end)",
        "",
        "序号\t段ID\t文件名\t片中开始(秒)\t片中结束(秒)\t时长(秒)",
    ]
    for r in rows:
        lines.append(
            f"{r['order_index']}\t{r['segment_id']}\t{r['filename']}\t"
            f"{r['start_sec']}\t{r['end_sec']}\t{r['duration_sec']}"
        )
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def build_package_zip(
    package: dict[str, Any],
    selection: dict[str, Any],
    media: Any,
) -> tuple[Any, dict[str, Any]]:
    """把选定快照中的不可变 WAV 打成 ZIP，并生成清单。

    不接收数据库连接、不开启事务 —— 打包快慢都不会阻塞其它请求写库。
    返回 (临时 zip 路径, manifest dict)。
    """
    film = selection["film"]
    items = selection["items"]
    rows = _manifest_rows(items)
    package_no = package["package_no"]

    manifest = {
        "film_id": film["id"],
        "film_title": film["title"],
        "film_duration_sec": film["duration"],
        "package_id": package["id"],
        "package_no": package_no,
        "time_base": "seconds_in_film_half_open_[start_sec,end_sec)",
        "order": "plot_order_by_order_index",
        "segment_count": len(rows),
        # 同一份清单给三种键名，方便不同调用方
        "segments": rows,
        "items": rows,
        "manifest": rows,
        "files": [{"filename": r["filename"], "sha256": r["sha256"]} for r in rows],
    }

    tmp_path = media.package_tmp_path(package["id"])
    # 可选的“慢打包”旋钮，仅用于真实进程下观察/验证打包期间并发写入不被阻塞。
    delay = float(os.environ.get("AD_HANDOFF_BUILD_DELAY_SEC", "0") or "0")
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
        if delay > 0:
            time.sleep(delay)
        for it in items:
            wav_path = media.wav_abs_path(it["wav_relpath"])
            zf.write(wav_path, arcname=it["filename"])

        # 打包进行中钩子（测试并发场景用）
        if BUILD_HOOK is not None:
            BUILD_HOOK(
                {
                    "package_id": package["id"],
                    "film_id": film["id"],
                    "segment_count": len(items),
                    "tmp_path": str(tmp_path),
                }
            )

        zf.writestr("manifest.csv", _write_manifest_csv(rows))
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("MANIFEST.txt", _write_manifest_txt(film, rows, package_no))

    return tmp_path, manifest


# ---------------------------------------------------------------------------
# 第二阶段：校验指纹并转正 / 退回
# ---------------------------------------------------------------------------

def finalize_package(
    conn: sqlite3.Connection,
    package_id: int,
    media: Any,
    tmp_path: Any,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    row = get_package_row_or_404(conn, package_id)
    pkg = package_view(conn, row)

    if row["status"] == STATUS_READY:
        media.discard_tmp(tmp_path)
        return {"conflict": None, "package": pkg, "already_ready": True}

    selection = json.loads(row["selection_json"])

    if row["status"] == STATUS_REJECTED:
        media.discard_tmp(tmp_path)
        raise DomainError(
            409,
            "handoff_package_rejected",
            "该次发布已因材料变化被退回；请重新选定材料并发布新的交接包",
            {"package_id": package_id},
        )

    evaluation = evaluate_handoff(conn, row["film_id"], media)
    current_fp = evaluation["fingerprint"]

    if current_fp != row["fingerprint"] or not evaluation["complete"]:
        changes = describe_changes(conn, selection)
        error = {
            "code": "selection_changed",
            "stale": True,
            "conflict": True,
            "message": (
                "选定材料后解说清单、所用实录或 WAV 已发生变化，本次发布退回；"
                "混音师仍可下载上一次成功发布的交接包"
            ),
            "package_id": package_id,
            "selected_fingerprint": row["fingerprint"],
            "current_fingerprint": current_fp,
            "changes": changes,
            # 命名别名
            "conflicts": changes,
            "missing": evaluation["missing"],
        }
        conn.execute(
            "UPDATE handoff_packages SET status = ?, error_json = ?, finalized_at = datetime('now') WHERE id = ?",
            (STATUS_REJECTED, json.dumps(error, ensure_ascii=False), package_id),
        )
        media.discard_tmp(tmp_path)
        new_row = get_package_row_or_404(conn, package_id)
        return {"conflict": error, "package": package_view(conn, new_row)}

    relpath, digest, size = media.commit_package(tmp_path, row["film_id"], row["package_no"])
    conn.execute(
        """
        UPDATE handoff_packages
           SET status = ?, manifest_json = ?, zip_relpath = ?, zip_sha256 = ?,
               zip_size_bytes = ?, error_json = NULL, finalized_at = datetime('now')
         WHERE id = ?
        """,
        (
            STATUS_READY,
            json.dumps(manifest, ensure_ascii=False),
            relpath,
            digest,
            size,
            package_id,
        ),
    )
    new_row = get_package_row_or_404(conn, package_id)
    return {"conflict": None, "package": package_view(conn, new_row)}


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------

def package_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    selection = json.loads(row["selection_json"]) if row["selection_json"] else {}
    manifest = json.loads(row["manifest_json"]) if row["manifest_json"] else None
    error = json.loads(row["error_json"]) if row["error_json"] else None
    ready = row["status"] == STATUS_READY
    return {
        "id": row["id"],
        "package_id": row["id"],
        "film_id": row["film_id"],
        "package_no": row["package_no"],
        "version": row["package_no"],
        "status": row["status"],
        "status_zh": STATUS_ZH.get(row["status"], row["status"]),
        "note": row["note"],
        "fingerprint": row["fingerprint"],
        "selected_fingerprint": row["fingerprint"],
        "created_at": row["created_at"],
        "finalized_at": row["finalized_at"],
        "segment_count": len(selection.get("items", [])),
        "items": selection.get("items", []),
        "manifest": manifest,
        "error": error,
        "changes": (error or {}).get("changes") if error else None,
        "missing": (error or {}).get("missing") if error else None,
        "zip_size_bytes": row["zip_size_bytes"],
        "zip_sha256": row["zip_sha256"],
        "download_url": f"/handoff-packages/{row['id']}/download" if ready else None,
        "zip_download_url": f"/handoff-packages/{row['id']}/download" if ready else None,
        "film_download_url": f"/films/{row['film_id']}/handoff/download" if ready else None,
        "mixer_download_url": f"/films/{row['film_id']}/handoff/download" if ready else None,
    }


def list_package_views(conn: sqlite3.Connection, film_id: int) -> list[dict[str, Any]]:
    get_film_or_404(conn, film_id)
    rows = conn.execute(
        "SELECT * FROM handoff_packages WHERE film_id = ? ORDER BY id DESC",
        (film_id,),
    ).fetchall()
    return [package_view(conn, r) for r in rows]


def handoff_overview(conn: sqlite3.Connection, film_id: int, media: Any) -> dict[str, Any]:
    evaluation = evaluate_handoff(conn, film_id, media)
    latest = latest_ready_row(conn, film_id)
    latest_view = package_view(conn, latest) if latest is not None else None
    return {
        "film_id": film_id,
        "ready_to_publish": evaluation["complete"],
        "complete": evaluation["complete"],
        "missing": evaluation["missing"],
        "fingerprint": evaluation["fingerprint"],
        "segment_count": len(evaluation["items"]) if evaluation["complete"] else None,
        "latest_ready_package": latest_view,
        "mixer_download_url": f"/films/{film_id}/handoff/download" if latest is not None else None,
        "publish_url": f"/films/{film_id}/handoff-packages",
        "select_url": f"/films/{film_id}/handoff/selections",
    }
