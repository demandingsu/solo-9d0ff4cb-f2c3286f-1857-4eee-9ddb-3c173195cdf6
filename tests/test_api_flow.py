"""FastAPI + SQLite 端到端测试：完整业务闭环、原子性、状态查询。"""

from __future__ import annotations

import os
import tempfile

import pytest

# 避免 import app.main 时在仓库目录生成 data/ad_scheduler.db
os.environ.setdefault("AD_DB_PATH", os.path.join(tempfile.gettempdir(), "ad_pytest_app.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "test_ad.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c


def make_film(client, duration=120):
    r = client.post("/films", json={"title": "单测短片", "duration": duration})
    assert r.status_code == 201, r.text
    return r.json()["id"]


INTAKE_PAYLOAD = {
    "dialogues": [
        {"start": 10, "end": 16, "speaker": "旁白", "text": "A"},
        {"start": 60, "end": 68, "speaker": "主角", "text": "B"},
    ],
    "segments": [
        {"order_index": 1, "window_start": 0, "window_end": 30, "duration": 6},
        {"order_index": 2, "window_start": 20, "window_end": 50, "duration": 8},
        {"order_index": 3, "window_start": 40, "window_end": 90, "duration": 10},
        {"order_index": 4, "window_start": 70, "window_end": 115, "duration": 8},
    ],
}


def test_health_and_root(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/").status_code == 200


def test_full_dialogue_supplement_workflow(client):
    fid = make_film(client)

    # 初始录入 + 排期
    r = client.post(f"/films/{fid}/intake", json=INTAKE_PAYLOAD)
    assert r.status_code == 200, r.text
    segs = r.json()["segments"]
    assert [(s["scheduled_start"], s["scheduled_end"]) for s in segs] == [
        (0, 6),
        (20, 28),
        (40, 50),
        (70, 78),
    ]
    assert all(s["status"] == "scheduled" for s in segs)

    # 实录与排期不一致 -> 409，状态不变
    s1, s2 = segs[0], segs[1]
    bad = client.post(f"/segments/{s1['id']}/recording", json={"start": 1, "end": 7})
    assert bad.status_code == 409
    assert bad.json()["detail"]["code"] == "interval_mismatch"
    assert client.get(f"/segments/{s1['id']}").json()["status"] == "scheduled"

    # 完全一致 -> 锁定
    ok = client.post(
        f"/segments/{s1['id']}/recording",
        json={"recorded_start": 0, "recorded_end": 6},
    )
    assert ok.status_code == 200
    assert ok.json()["segment"]["status"] == "locked"
    ok2 = client.post(f"/segments/{s2['id']}/recording", json={"start": 20, "end": 28})
    assert ok2.json()["segment"]["locked"] is True

    # 补标对白 [22,27)：撞上 s2 [20,28)，不撞 s1 [0,6)
    upd = client.put(
        f"/films/{fid}/dialogues",
        json={
            "dialogues": [
                {"start": 10, "end": 16},
                {"start": 22, "end": 27, "text": "补标"},
                {"start": 60, "end": 68},
            ]
        },
    )
    assert upd.status_code == 200, upd.text
    after = {s["order_index"]: s for s in upd.json()["segments"]}

    # 段1 原位锁定保留
    assert after[1]["status"] == "locked"
    assert (after[1]["scheduled_start"], after[1]["scheduled_end"]) == (0, 6)
    # 段2 待补录 + 原时段保留 + 拿到避开新对白的新排期 [27,35)
    assert after[2]["needs_rerecord"] is True
    assert after[2]["status"] == "rerecord"
    assert (after[2]["original_start"], after[2]["original_end"]) == (20, 28)
    assert (after[2]["scheduled_start"], after[2]["scheduled_end"]) == (27, 35)
    # 段3、4 保住原定起点
    assert (after[3]["scheduled_start"], after[3]["scheduled_end"]) == (40, 50)
    assert (after[4]["scheduled_start"], after[4]["scheduled_end"]) == (70, 78)

    # 补录队列只含段2
    q = client.get(f"/films/{fid}/rerecord-queue").json()
    assert q["count"] == 1
    assert q["rerecord_queue"][0]["segment_id"] == s2["id"]
    assert q["rerecord_queue"][0]["current_schedule"] == {"start": 27, "end": 35}

    # 用旧时段补录 -> 仍然 409；用新排期 -> 锁定且清除待补录
    stale = client.post(f"/segments/{s2['id']}/recording", json={"start": 20, "end": 28})
    assert stale.status_code == 409
    relock = client.post(f"/segments/{s2['id']}/recording", json={"start": 27, "end": 35})
    assert relock.status_code == 200
    body = relock.json()["segment"]
    assert body["status"] == "locked"
    assert body["needs_rerecord"] is False
    assert body["original_start"] is None
    assert client.get(f"/films/{fid}/rerecord-queue").json()["count"] == 0


def test_post_append_single_dialogue_triggers_same_flow(client):
    fid = make_film(client)
    client.post(f"/films/{fid}/intake", json=INTAKE_PAYLOAD)
    segs = client.get(f"/films/{fid}/segments").json()["segments"]
    s2 = segs[1]
    client.post(f"/segments/{s2['id']}/recording", json={"start": 20, "end": 28})

    # POST 单个对象 = 追加补标
    r = client.post(f"/films/{fid}/dialogues", json={"start": 22, "end": 27})
    assert r.status_code == 200
    after = {s["order_index"]: s for s in r.json()["segments"]}
    assert after[2]["needs_rerecord"] is True
    assert (after[2]["original_start"], after[2]["original_end"]) == (20, 28)
    # 对白表确实是追加（原 2 条 + 新 1 条）
    assert len(r.json()["dialogues"]) == 3


def test_tie_break_preserves_original_starts_end_to_end(client):
    fid = make_film(client, duration=30)
    # 对白 [0,6) 迫使段1 从 6 开始；顺序迫使段2 从 10 开始
    payload = {
        "dialogues": [{"start": 0, "end": 6}],
        "segments": [
            {"order_index": 1, "window_start": 0, "window_end": 14, "duration": 4},
            {"order_index": 2, "window_start": 4, "window_end": 18, "duration": 4},
        ],
    }
    r = client.post(f"/films/{fid}/intake", json=payload)
    starts = [s["scheduled_start"] for s in r.json()["segments"]]
    assert starts == [6, 10]

    # 对白清空后重排：最早方案会回到 (0,4)，但为保住原定起点应留在 (6,10)
    r = client.put(f"/films/{fid}/dialogues", json={"dialogues": []})
    segs = r.json()["segments"]
    assert [s["scheduled_start"] for s in segs] == [6, 10]
    assert r.json()["schedule_run"]["preserved_original_starts"] == 2

    # 手动重排端点结果一致且幂等
    r2 = client.post(f"/films/{fid}/schedule/run")
    assert [x["start"] for x in r2.json()["schedule_run"]["placements"]] == [6, 10]


def test_maximize_count_with_unscheduled_visible(client):
    fid = make_film(client, duration=90)
    payload = {
        "segments": [
            {"order_index": 1, "window_start": 0, "window_end": 60, "duration": 50},
            {"order_index": 2, "window_start": 0, "window_end": 40, "duration": 30},
            {"order_index": 3, "window_start": 30, "window_end": 70, "duration": 30},
        ]
    }
    r = client.post(f"/films/{fid}/intake", json=payload)
    assert r.status_code == 200
    by_order = {s["order_index"]: s for s in r.json()["segments"]}
    assert by_order[1]["status"] == "unscheduled"
    assert by_order[2]["scheduled_start"] == 0
    assert by_order[3]["scheduled_start"] == 30

    sched = client.get(f"/films/{fid}/schedule").json()
    assert len(sched["scheduled"]) == 2
    assert [u["order_index"] for u in sched["unscheduled"]] == [1]


def test_atomic_rollback_on_invalid_dialogue_update(client):
    fid = make_film(client)
    client.post(f"/films/{fid}/intake", json=INTAKE_PAYLOAD)
    before = client.get(f"/films/{fid}").json()

    # end=999 超过片长 120：通过 pydantic 但被业务校验拒绝（422）
    r = client.put(
        f"/films/{fid}/dialogues",
        json={"dialogues": [{"start": 1, "end": 5}, {"start": 100, "end": 999}]},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_dialogue_interval"

    after = client.get(f"/films/{fid}").json()
    assert after["dialogues"] == before["dialogues"]
    assert [
        (s["id"], s["scheduled_start"], s["scheduled_end"], s["status"])
        for s in after["segments"]
    ] == [
        (s["id"], s["scheduled_start"], s["scheduled_end"], s["status"])
        for s in before["segments"]
    ]


def test_input_limits_and_integer_seconds(client):
    assert client.post("/films", json={"duration": 601}).status_code == 422
    assert client.post("/films", json={"duration": 0}).status_code == 422
    assert client.post("/films", json={"duration": 12.5}).status_code == 422
    assert client.post("/films", json={"duration": True}).status_code == 422

    fid = make_film(client)
    many = [
        {"order_index": i, "window_start": 0, "window_end": 10, "duration": 1}
        for i in range(1, 22)
    ]
    assert client.put(f"/films/{fid}/segments", json={"segments": many}).status_code == 422

    # 第 21 段通过追加也会被拒
    twenty = [
        {"order_index": i, "window_start": 0, "window_end": 10, "duration": 1}
        for i in range(1, 21)
    ]
    assert client.put(f"/films/{fid}/segments", json={"segments": twenty}).status_code == 200
    extra = {"window_start": 0, "window_end": 10, "duration": 1}
    assert client.post(f"/films/{fid}/segments", json=extra).status_code == 422


def test_flexible_shapes_and_api_prefix(client):
    # 裸数组对白
    fid = make_film(client)
    r = client.put(f"/films/{fid}/dialogues", json=[{"start": 1, "end": 3}])
    assert r.status_code == 200
    # 单个解说对象 + window 数组写法 + 别名字段
    r = client.post(
        f"/films/{fid}/segments",
        json={"window": [0, 20], "length": 5, "order": 1},
    )
    assert r.status_code == 200, r.text
    seg = r.json()["segments"][0]
    assert (seg["window_start"], seg["window_end"], seg["duration"]) == (0, 20, 5)

    # /api/v1 隐藏别名前缀
    assert client.get("/api/v1/films").status_code == 200
    assert client.get("/api/films").status_code == 200


def test_demo_seed_endpoint(client):
    r = client.post("/demo/seed")
    assert r.status_code == 200
    fid = r.json()["film_id"]
    detail = client.get(f"/films/{fid}").json()
    assert detail["stats"]["pending_rerecord_count"] == 1
    assert detail["stats"]["locked_count"] == 1
    schedule = client.get(f"/films/{fid}/schedule").json()
    assert schedule["rerecord_queue"][0]["original_interval"] == {"start": 20, "end": 28}


def test_pending_rerecord_that_cannot_be_rescheduled_is_both_states(client):
    fid = make_film(client, duration=30)
    client.post(
        f"/films/{fid}/segments",
        json={"segments": [{"order_index": 1, "window_start": 0, "window_end": 20, "duration": 5}]},
    )
    sid = client.get(f"/films/{fid}/segments").json()["segments"][0]["id"]
    client.post(f"/segments/{sid}/recording", json={"start": 0, "end": 5})

    # 新对白铺满整个可播窗口 -> 撞锁定段，且重排无任何可行起点
    r = client.put(f"/films/{fid}/dialogues", json={"dialogues": [{"start": 0, "end": 20}]})
    assert r.status_code == 200
    seg = r.json()["segments"][0]
    assert seg["needs_rerecord"] is True
    assert seg["is_scheduled"] is False
    assert seg["status"] == "rerecord_unscheduled"
    assert seg["schedule_status"] == "unscheduled"
    assert (seg["original_start"], seg["original_end"]) == (0, 5)
    assert seg["scheduled_start"] is None

    q = client.get(f"/films/{fid}/rerecord-queue").json()["rerecord_queue"][0]
    assert q["current_schedule"] is None
    assert q["original_interval"] == {"start": 0, "end": 5}

    # 未排期时提交实录也不能锁定
    assert client.post(f"/segments/{sid}/recording", json={"start": 0, "end": 5}).status_code == 409


def test_404_and_not_scheduled_lock(client):
    assert client.get("/films/9999").status_code == 404
    assert client.post("/segments/9999/recording", json={"start": 0, "end": 1}).status_code == 404

    fid = make_film(client, duration=10)
    r = client.put(
        f"/films/{fid}/segments",
        json={"segments": [{"window_start": 0, "window_end": 2, "duration": 5}]},
    )
    sid = r.json()["segments"][0]["id"]
    lock = client.post(f"/segments/{sid}/recording", json={"start": 0, "end": 5})
    assert lock.status_code == 409
    assert lock.json()["detail"]["code"] == "segment_not_scheduled"
