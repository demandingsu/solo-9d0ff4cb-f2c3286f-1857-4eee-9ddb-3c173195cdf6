"""交接 WAV / 交接包 / 乐观退回 / 并发不阻塞 的端到端测试。"""

from __future__ import annotations

import base64
import csv
import io
import json
import sqlite3
import zipfile

import pytest

from app import handoff, services
from app.db import db_session, init_db
from app.schemas import DialogueIn
from app.wavutil import generate_tone_wav


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def make_film(client, duration=60):
    r = client.post("/films", json={"title": "交接测试片", "duration": duration})
    assert r.status_code == 201, r.text
    return r.json()["id"]


THREE_SEGMENTS = {
    "segments": [
        {"order_index": 1, "window_start": 0, "window_end": 20, "duration": 5},
        {"order_index": 2, "window_start": 8, "window_end": 30, "duration": 6},
        {"order_index": 3, "window_start": 20, "window_end": 45, "duration": 4},
    ]
}


def schedule_three(client, fid):
    r = client.put(f"/films/{fid}/segments", json=THREE_SEGMENTS)
    assert r.status_code == 200, r.text
    segs = client.get(f"/films/{fid}/segments").json()["segments"]
    assert [(s["start"], s["end"]) for s in segs] == [(0, 5), (8, 14), (20, 24)]
    return segs


def upload_recording(client, sid, start, end, wav=None, *, field="wav", data_fields=None):
    data = dict(data_fields or {})
    data.setdefault("start", str(start))
    data.setdefault("end", str(end))
    files = None
    if wav is not None:
        files = {field: ("take.wav", wav, "audio/wav")}
    return client.post(f"/segments/{sid}/recording", data=data, files=files)


def lock_all_with_wav(client, fid, segs, *, frequencies=(300, 440, 560)):
    wavs = {}
    for seg, freq in zip(segs, frequencies):
        wav = generate_tone_wav(seg["end"] - seg["start"], frequency=freq)
        r = upload_recording(client, seg["id"], seg["start"], seg["end"], wav)
        assert r.status_code == 200, r.text
        assert r.json()["segment"]["locked"] is True
        wavs[seg["id"]] = wav
    return wavs


def ready_film(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    wavs = lock_all_with_wav(client, fid, segs)
    return fid, segs, wavs


# ---------------------------------------------------------------------------
# 1) multipart 上传 PCM WAV + 下载
# ---------------------------------------------------------------------------

def test_multipart_wav_locks_and_downloads(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    s1 = segs[0]
    wav = generate_tone_wav(5, frequency=330)

    r = upload_recording(client, s1["id"], 0, 5, wav)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["wav_attached"] is True
    seg = body["segment"]
    assert seg["recording_revision"] == 1
    assert seg["has_wav"] is True
    assert seg["wav"]["duration_seconds"] == pytest.approx(5.0)
    assert seg["wav_download_url"] == f"/segments/{s1['id']}/recording/wav"

    dl = client.get(seg["wav_download_url"])
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("audio/wav") or "wav" in dl.headers["content-type"]
    assert dl.content == wav
    assert ".wav" in dl.headers["content-disposition"]

    # /upload 显式表单端点同样可用
    s2 = segs[1]
    r2 = client.post(
        f"/segments/{s2['id']}/recording/upload",
        data={"recorded_start": 8, "recorded_end": 14},
        files={"wav": ("a.wav", generate_tone_wav(6, frequency=440), "audio/wav")},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["segment"]["has_wav"] is True

    # 其它常见文件字段名也接受
    s3 = segs[2]
    r3 = upload_recording(
        client, s3["id"], 20, 24, generate_tone_wav(4), field="audio_file"
    )
    assert r3.status_code == 200, r3.text


def test_json_base64_wav_is_accepted(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    wav = generate_tone_wav(5)
    payload = {
        "recorded_start": 0,
        "recorded_end": 5,
        "wav_base64": base64.b64encode(wav).decode(),
    }
    r = client.post(f"/segments/{segs[0]['id']}/recording", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["segment"]["has_wav"] is True
    assert client.get(f"/segments/{segs[0]['id']}/recording/wav").content == wav


# ---------------------------------------------------------------------------
# 2) 校验失败保留原实录和文件
# ---------------------------------------------------------------------------

def test_failed_validation_preserves_old_recording_and_wav(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    sid = segs[0]["id"]
    good_wav = generate_tone_wav(5, frequency=330)
    assert upload_recording(client, sid, 0, 5, good_wav).status_code == 200

    # WAV 时长不符（9s 对 5s）-> 422 wav_duration_mismatch
    bad_duration = upload_recording(client, sid, 0, 5, generate_tone_wav(9))
    assert bad_duration.status_code == 422
    assert bad_duration.json()["detail"]["code"] == "wav_duration_mismatch"
    assert bad_duration.json()["detail"]["actual_duration_seconds"] == 9.0

    # 垃圾字节 -> 422 invalid_wav
    bad_format = upload_recording(client, sid, 0, 5, b"this is not a wav file" * 4)
    assert bad_format.status_code == 422
    assert bad_format.json()["detail"]["code"] in {"invalid_wav", "unsupported_wav_format"}

    # 区间不一致 -> 409 interval_mismatch（即使带了合法 WAV）
    bad_interval = upload_recording(client, sid, 1, 6, generate_tone_wav(5))
    assert bad_interval.status_code == 409
    assert bad_interval.json()["detail"]["code"] == "interval_mismatch"

    # 原实录 / revision / WAV 全部保持第一次成功提交的样子
    seg = client.get(f"/segments/{sid}").json()
    assert seg["locked"] is True
    assert (seg["recorded_start"], seg["recorded_end"]) == (0, 5)
    assert seg["recording_revision"] == 1
    assert seg["wav"]["sha256"] is not None
    dl = client.get(f"/segments/{sid}/recording/wav")
    assert dl.status_code == 200
    assert dl.content == good_wav


def test_collision_keeps_old_wav_but_relock_without_wav_dereferences(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    sid = segs[0]["id"]
    wav = generate_tone_wav(5)
    upload_recording(client, sid, 0, 5, wav)

    # 补标对白撞上锁定段 -> pending_rerecord，但旧实录 WAV 保留可下载
    r = client.post(f"/films/{fid}/dialogues", json={"start": 2, "end": 4})
    assert r.status_code == 200, r.text
    seg = client.get(f"/segments/{sid}").json()
    assert seg["needs_rerecord"] is True
    assert client.get(f"/segments/{sid}/recording/wav").content == wav

    # 按新排期重新提交，但不附新 WAV -> 新 take 不沿用旧文件
    new_start, new_end = seg["start"], seg["end"]
    relock = client.post(
        f"/segments/{sid}/recording", json={"start": new_start, "end": new_end}
    )
    assert relock.status_code == 200, relock.text
    body = relock.json()["segment"]
    assert body["locked"] is True
    assert body["has_wav"] is False
    assert body["recording_revision"] == 2
    gone = client.get(f"/segments/{sid}/recording/wav")
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "wav_not_attached"


# ---------------------------------------------------------------------------
# 3) R4：同一时段再次提交但没带 WAV，也不能沿用旧文件
# ---------------------------------------------------------------------------

def test_same_interval_resubmit_without_wav_drops_old_file(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    sid = segs[0]["id"]
    wav = generate_tone_wav(5)
    upload_recording(client, sid, 0, 5, wav)
    assert client.get(f"/segments/{sid}/recording/wav").status_code == 200

    # JSON 再次提交完全相同的区间、不带 WAV
    r = client.post(f"/segments/{sid}/recording", json={"start": 0, "end": 5})
    assert r.status_code == 200, r.text
    seg = r.json()["segment"]
    assert seg["locked"] is True
    assert seg["recording_revision"] == 2
    assert seg["wav"] is None
    assert client.get(f"/segments/{sid}/recording/wav").status_code == 404

    # multipart 不带文件字段也一样
    r2 = upload_recording(client, sid, 0, 5, None)
    assert r2.status_code == 200
    assert r2.json()["segment"]["recording_revision"] == 3
    assert r2.json()["segment"]["has_wav"] is False


# ---------------------------------------------------------------------------
# 4) 交接完整性：缺哪段报哪段
# ---------------------------------------------------------------------------

def test_handoff_incomplete_reports_each_segment(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)

    # 段1：locked + WAV（完整）
    upload_recording(client, segs[0]["id"], 0, 5, generate_tone_wav(5))
    # 段2：只锁定，没有 WAV
    r = client.post(f"/segments/{segs[1]['id']}/recording", json={"start": 8, "end": 14})
    assert r.status_code == 200
    # 段3：完全没录（scheduled）

    resp = client.post(f"/films/{fid}/handoff-packages", json={})
    assert resp.status_code == 409
    err = resp.json()["detail"]
    assert err["code"] == "handoff_incomplete"
    missing = err["missing"]
    assert [m["order_index"] for m in missing] == [2, 3]

    m2 = next(m for m in missing if m["order_index"] == 2)
    assert m2["segment_id"] == segs[1]["id"]
    assert m2["missing"] == ["recording_wav"]
    assert m2["needs_wav"] is True

    m3 = next(m for m in missing if m["order_index"] == 3)
    assert "locked_recording" in m3["missing"]
    assert "recording_wav" in m3["missing"]

    # 错误信息里点到了具体段
    assert "第 2 段" in err["message"] and "第 3 段" in err["message"]

    # 总览接口同样给出 missing
    ov = client.get(f"/films/{fid}/handoff").json()
    assert ov["ready_to_publish"] is False
    assert [m["order_index"] for m in ov["missing"]] == [2, 3]


def test_empty_film_handoff_rejected(client):
    fid = make_film(client)
    r = client.post(f"/films/{fid}/handoff-packages")
    assert r.status_code == 409
    codes = r.json()["detail"]["missing"][0]["missing"]
    assert "narration_segments" in codes


# ---------------------------------------------------------------------------
# 5) 成功发布：ZIP 内 WAV + 清单（文件名 + 片中起止秒，按剧情顺序）
# ---------------------------------------------------------------------------

def test_publish_zip_contains_wavs_and_manifest(client):
    fid, segs, wavs = ready_film(client)

    resp = client.post(f"/films/{fid}/handoff-packages", json={"note": "v1"})
    assert resp.status_code == 200, resp.text
    pkg = resp.json()
    assert pkg["status"] == "ready"
    assert pkg["package_no"] == 1
    assert pkg["package"]["id"] == pkg["id"]
    assert pkg["download_url"].endswith("/download")
    assert pkg["zip_download_url"] == pkg["download_url"]
    assert pkg["film_download_url"] == f"/films/{fid}/handoff/download"
    expected_names = [it["filename"] for it in pkg["items"]]
    assert len(expected_names) == 3

    dl = client.get(pkg["download_url"])
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/zip")

    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    names = zf.namelist()
    for name in expected_names:
        assert name in names
    for seg in segs:
        item = next(it for it in pkg["items"] if it["segment_id"] == seg["id"])
        assert zf.read(item["filename"]) == wavs[seg["id"]]

    # manifest.json
    mj = json.loads(zf.read("manifest.json").decode("utf-8"))
    rows = mj["segments"]
    assert [r["order_index"] for r in rows] == [1, 2, 3]
    assert [(r["start_sec"], r["end_sec"]) for r in rows] == [(0, 5), (8, 14), (20, 24)]
    for r in rows:
        assert r["filename"] in names
        assert r["start"] == r["start_sec"] and r["end"] == r["end_sec"]

    # manifest.csv
    csv_text = zf.read("manifest.csv").decode("utf-8-sig")
    reader = list(csv.DictReader(io.StringIO(csv_text)))
    assert [int(r["order_index"]) for r in reader] == [1, 2, 3]
    assert [r["filename"] for r in reader] == [r0["filename"] for r0 in rows]
    assert reader[0]["start_sec"] == "0" and reader[0]["end_sec"] == "5"
    assert reader[2]["start_sec"] == "20" and reader[2]["end_sec"] == "24"

    # MANIFEST.txt 中文清单
    txt = zf.read("MANIFEST.txt").decode("utf-8")
    assert "交接清单" in txt
    for r in rows:
        assert r["filename"] in txt

    # 稳定的混音师入口与按包下载内容一致
    stable = client.get(f"/films/{fid}/handoff/download")
    assert stable.status_code == 200
    assert stable.content == dl.content
    assert client.get(f"/films/{fid}/handoff.zip").content == dl.content
    assert client.get(f"/mixer/films/{fid}/handoff.zip").content == dl.content

    latest = client.get(f"/films/{fid}/handoff/latest").json()["latest"]
    assert latest["id"] == pkg["id"]
    assert client.get(f"/films/{fid}/handoff-packages").json()["count"] == 1


def test_selection_two_phase_flow(client):
    fid, segs, wavs = ready_film(client)

    sel = client.post(f"/films/{fid}/handoff/selections", json={})
    assert sel.status_code == 201, sel.text
    sid = sel.json()["id"]
    assert sel.json()["status"] == "selected"
    assert sel.json()["next_step"]["url"] == f"/handoff-packages/{sid}/publish"

    pub = client.post(f"/handoff-packages/{sid}/publish")
    assert pub.status_code == 200, pub.text
    assert pub.json()["status"] == "ready"

    # 重复发布同一个已 ready 的包：幂等返回成功
    again = client.post(f"/handoff-packages/{sid}/publish")
    assert again.status_code == 200
    assert again.json()["id"] == sid


# ---------------------------------------------------------------------------
# 6) 乐观锁：选定后生变 -> 退回；上次成功包仍可下载
# ---------------------------------------------------------------------------

def test_stale_wav_change_rejects_and_keeps_last_ready(client):
    fid, segs, wavs = ready_film(client)
    pkg1 = client.post(f"/films/{fid}/handoff-packages").json()
    zip1 = client.get(f"/films/{fid}/handoff/download").content

    sel = client.post(f"/films/{fid}/handoff/selections").json()
    sid = segs[0]["id"]

    # 同区间但换了 WAV 内容
    new_wav = generate_tone_wav(5, frequency=999)
    r = upload_recording(client, sid, 0, 5, new_wav)
    assert r.status_code == 200

    conflict = client.post(f"/handoff-packages/{sel['id']}/publish")
    assert conflict.status_code == 409
    err = conflict.json()["detail"]
    assert err["code"] == "selection_changed"
    changed_sids = [c.get("segment_id") for c in err["changes"] if c.get("scope") == "segment"]
    assert sid in changed_sids
    seg_change = next(c for c in err["changes"] if c.get("segment_id") == sid)
    assert "wav" in seg_change["changes"]

    detail = client.get(f"/handoff-packages/{sel['id']}").json()
    assert detail["status"] == "rejected"
    assert detail["error"]["code"] == "selection_changed"

    # 混音师拿到的仍是上次成功的包
    assert client.get(f"/films/{fid}/handoff/download").content == zip1
    latest = client.get(f"/films/{fid}/handoff/latest").json()["latest"]
    assert latest["id"] == pkg1["id"]


def test_stale_dialogue_collision_rejects(client):
    fid, segs, wavs = ready_film(client)
    client.post(f"/films/{fid}/handoff-packages").json()
    zip_before = client.get(f"/films/{fid}/handoff/download").content

    sel = client.post(f"/films/{fid}/handoff/selections").json()

    # 补标对白撞上 seg1 [0,5) -> locked 变 pending_rerecord
    r = client.post(f"/films/{fid}/dialogues", json={"start": 1, "end": 3})
    assert r.status_code == 200

    conflict = client.post(f"/handoff-packages/{sel['id']}/publish")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "selection_changed"
    assert conflict.json()["detail"]["missing"]  # 当前已不完整

    # 对白写入确实生效了
    dlgs = client.get(f"/films/{fid}/dialogues").json()["dialogues"]
    assert any((d["start"], d["end"]) == (1, 3) for d in dlgs)

    # 旧包仍可下载
    assert client.get(f"/films/{fid}/handoff/download").content == zip_before


def test_stale_recording_resubmit_without_wav_rejects(client):
    fid, segs, wavs = ready_film(client)
    client.post(f"/films/{fid}/handoff-packages")
    sel = client.post(f"/films/{fid}/handoff/selections").json()

    # 同一时段重新提交但不带 WAV -> 材料变化（wav 哈希置空）
    sid = segs[1]["id"]
    r = client.post(f"/segments/{sid}/recording", json={"start": 8, "end": 14})
    assert r.status_code == 200

    conflict = client.post(f"/handoff-packages/{sel['id']}/publish")
    assert conflict.status_code == 409
    codes = {c for ch in conflict.json()["detail"]["changes"] for c in ch.get("changes", [])}
    assert "wav" in codes or "recording" in codes


# ---------------------------------------------------------------------------
# 7) 打包期间写入仍能生效（用 BUILD_HOOK 在打包中注入独立事务写入）
# ---------------------------------------------------------------------------

def test_writes_during_build_take_effect(client, monkeypatch):
    db_path = client.app.state.db_path

    # 7a) 打包期间追加一条不撞任何实录的对白：写入成功，材料指纹不变 -> 发布成功
    fid, segs, _ = ready_film(client)

    def add_harmless_dialogue(ctx):
        with db_session(db_path) as conn:
            services.append_dialogues(conn, fid, [DialogueIn(start=55, end=57)])

    monkeypatch.setattr(handoff, "BUILD_HOOK", add_harmless_dialogue)
    ok = client.post(f"/films/{fid}/handoff-packages")
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "ready"
    assert len(client.get(f"/films/{fid}/dialogues").json()["dialogues"]) == 1

    # 7b) 打包期间补标撞段1的对白：写入生效，但指纹变化 -> 本次发布退回
    fid_b, _, _ = ready_film(client)

    def add_colliding_dialogue(ctx):
        with db_session(db_path) as conn:
            services.append_dialogues(conn, fid_b, [DialogueIn(start=0, end=2)])

    monkeypatch.setattr(handoff, "BUILD_HOOK", add_colliding_dialogue)
    conflict = client.post(f"/films/{fid_b}/handoff-packages")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "selection_changed"
    intervals = [(d["start"], d["end"]) for d in client.get(f"/films/{fid_b}/dialogues").json()["dialogues"]]
    assert (0, 2) in intervals  # 打包期间的写入确实提交了

    # 7c) 打包期间重新提交实录（不带 WAV）：写入生效，发布退回
    fid_c, segs_c, _ = ready_film(client)

    def resubmit_recording(ctx):
        with db_session(db_path) as conn:
            services.submit_recording(
                conn, segs_c[2]["id"], 20, 24, media=client.app.state.media
            )

    monkeypatch.setattr(handoff, "BUILD_HOOK", resubmit_recording)
    conflict2 = client.post(f"/films/{fid_c}/handoff-packages")
    assert conflict2.status_code == 409
    assert conflict2.json()["detail"]["code"] == "selection_changed"
    seg3 = client.get(f"/segments/{segs_c[2]['id']}").json()
    assert seg3["recording_revision"] == 2
    assert seg3["has_wav"] is False


# ---------------------------------------------------------------------------
# 8) 混音师入口 404 + demo
# ---------------------------------------------------------------------------

def test_mixer_entry_404_before_any_publish(client):
    fid = make_film(client)
    r = client.get(f"/films/{fid}/handoff/download")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "no_published_handoff"


def test_demo_handoff_seed_is_downloadable(client):
    r = client.post("/demo/handoff-seed")
    assert r.status_code == 200, r.text
    data = r.json()
    fid = data["film_id"]
    assert data["package"]["status"] == "ready"
    assert len(data["takes"]) == 4

    dl = client.get(f"/films/{fid}/handoff/download")
    assert dl.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(dl.content))
    wav_names = [n for n in zf.namelist() if n.endswith(".wav")]
    assert len(wav_names) == 4
    assert "manifest.json" in zf.namelist()

    # 经典 demo 仍正常，且锁定段带 WAV 可下载
    classic = client.post("/demo/seed").json()
    assert classic["film_id"]
    first_wav_url = classic["locked_before_dialogue_update"][0]["wav_download_url"]
    assert client.get(first_wav_url).status_code == 200


def test_api_v1_prefix_handoff(client):
    fid, _, _ = ready_film(client)
    r = client.post(f"/api/v1/films/{fid}/handoff-packages")
    assert r.status_code == 200, r.text
    assert client.get(f"/api/v1/films/{fid}/handoff/download").status_code == 200


def test_top_level_collection_and_singular_alias(client):
    fid, _, _ = ready_film(client)
    r = client.post("/handoff-packages", json={"film_id": fid})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready"

    r2 = client.post(f"/films/{fid}/handoff-package")
    assert r2.status_code == 200, r2.text
    assert client.get(f"/films/{fid}/handoff-package/download").status_code == 200

    # 缺 film_id -> 422/400 类错误
    assert client.post("/handoff-packages", json={}).status_code == 422


def test_extensible_pcm_wav_is_accepted(client):
    import struct

    from app.wavutil import read_pcm_wav

    def extensible_wav(seconds, rate=8000):
        channels, bits = 1, 16
        sa = bits // 8
        data = b"\0\0" * (rate * seconds)
        fmt = struct.pack(
            "<HHLLHH", 0xFFFE, channels, rate, rate * channels * sa, channels * sa, bits
        )
        fmt += struct.pack("<H", 22)
        fmt += struct.pack("<H", bits)
        fmt += struct.pack("<I", 0x4)
        fmt += struct.pack("<IHH", 1, 0, 0x10) + bytes.fromhex("800000aa00389b71")
        assert len(fmt) == 40
        out = b"RIFF" + struct.pack("<I", 4 + 8 + 40 + 8 + len(data)) + b"WAVE"
        out += b"fmt " + struct.pack("<I", 40) + fmt
        out += b"data" + struct.pack("<I", len(data)) + data
        return out

    xwav = extensible_wav(5)
    info = read_pcm_wav(xwav)
    assert info.comptype == "NONE"
    assert info.duration_sec == 5.0

    # 能通过真实端点校验并锁定
    fid = make_film(client)
    segs = schedule_three(client, fid)
    r = upload_recording(client, segs[0]["id"], 0, 5, xwav)
    assert r.status_code == 200, r.text
    assert r.json()["segment"]["has_wav"] is True


def test_query_params_interval_fallback(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    sid = segs[0]["id"]
    wav = generate_tone_wav(5)
    # 区间放 query，文件走 multipart（无表单区间字段）
    r = client.post(
        f"/segments/{sid}/recording?start=0&end=5",
        files={"wav": ("t.wav", wav, "audio/wav")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["segment"]["locked"] is True


def test_raw_body_wav_upload_locks_using_current_schedule(client):
    fid = make_film(client)
    segs = schedule_three(client, fid)
    sid = segs[1]["id"]
    wav = generate_tone_wav(6)

    # 不带 query 区间 -> 用当前排期 [8,14)，raw body 即 WAV 字节
    r = client.put(
        f"/segments/{sid}/recording/wav",
        content=wav,
        headers={"content-type": "audio/wav"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["segment"]["locked"] is True
    assert r.json()["segment"]["has_wav"] is True
    assert client.get(f"/segments/{sid}/recording/wav").content == wav

    # POST /segments/{id}/wav 形态也可以，并可用 query 显式给区间
    sid3 = segs[2]["id"]
    r2 = client.post(
        f"/segments/{sid3}/wav?start=20&end=24",
        content=generate_tone_wav(4),
        headers={"content-type": "application/octet-stream"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["segment"]["locked"] is True


# ---------------------------------------------------------------------------
# 9) v1 旧库迁移
# ---------------------------------------------------------------------------

def test_v1_database_migration_adds_wav_and_package_tables(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE films (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL DEFAULT 'x',
            duration INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            film_id INTEGER NOT NULL,
            order_index INTEGER NOT NULL,
            window_start INTEGER NOT NULL,
            window_end INTEGER NOT NULL,
            duration INTEGER NOT NULL,
            scheduled_start INTEGER, scheduled_end INTEGER,
            original_start INTEGER, original_end INTEGER,
            recorded_start INTEGER, recorded_end INTEGER,
            record_status TEXT NOT NULL DEFAULT 'unrecorded',
            unschedule_reason TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute("INSERT INTO films (title, duration) VALUES ('old', 30)")
    conn.execute(
        "INSERT INTO segments (film_id, order_index, window_start, window_end, duration) "
        "VALUES (1, 1, 0, 10, 3)"
    )
    conn.commit()
    conn.close()

    init_db(str(db))
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(segments)")}
    assert {"wav_sha256", "recording_revision", "wav_relpath"} <= cols
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "handoff_packages" in tables
    conn.close()

    # 迁移后的库能被应用正常使用
    from app.main import create_app
    from fastapi.testclient import TestClient

    app = create_app(str(db), str(tmp_path / "media"))
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200
        assert c.get("/films/1").status_code == 200
