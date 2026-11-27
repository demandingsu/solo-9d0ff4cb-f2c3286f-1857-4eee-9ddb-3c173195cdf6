"""口述影像补录排期服务 —— FastAPI 入口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：
    http://localhost:8000/docs
"""

from __future__ import annotations

import os
from typing import Any, Optional

from fastapi import APIRouter, Body, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import services
from .db import db_session, default_db_path, init_db, segment_to_dict
from .demo import seed_demo
from .schemas import (
    DialogueBatch,
    FilmCreate,
    FilmUpdate,
    IntakeIn,
    RecordingIn,
    SegmentBatch,
)


# ---------------------------------------------------------------------------
# OpenAPI 请求示例（/docs 可直接 “Try it out”）
# ---------------------------------------------------------------------------

_EX_FILM = {
    "默认": {
        "summary": "120 秒短片",
        "value": {"title": "示例短片", "duration": 120},
    }
}

_EX_INTAKE = {
    "完整初始录入": {
        "summary": "2 段对白 + 4 段解说",
        "value": {
            "dialogues": [
                {"start": 10, "end": 16, "speaker": "旁白", "text": "片头旁白"},
                {"start": 60, "end": 68, "speaker": "主角", "text": "关键对白"},
            ],
            "segments": [
                {"order_index": 1, "window_start": 0, "window_end": 30, "duration": 6},
                {"order_index": 2, "window_start": 20, "window_end": 50, "duration": 8},
                {"order_index": 3, "window_start": 40, "window_end": 90, "duration": 10},
                {"order_index": 4, "window_start": 70, "window_end": 115, "duration": 8},
            ],
        },
    }
}

_EX_DIALOGUES_PUT = {
    "补标一条撞解说的对白": {
        "summary": "整表替换：新增 [22,27)，撞上原段2 [20,28)",
        "value": {
            "dialogues": [
                {"start": 10, "end": 16, "speaker": "旁白", "text": "初始对白 A"},
                {"start": 22, "end": 27, "speaker": "配角", "text": "补标对白 C"},
                {"start": 60, "end": 68, "speaker": "主角", "text": "初始对白 B"},
            ]
        },
    },
    "裸数组也可以": {
        "summary": "直接提交数组",
        "value": [
            {"start": 10, "end": 16},
            {"start": 22, "end": 27},
            {"start": 60, "end": 68},
        ],
    },
}

_EX_DIALOGUE_POST = {
    "追加一条补标对白": {
        "summary": "POST 单个对象 = 追加（同样触发碰撞判定与重排）",
        "value": {"start": 22, "end": 27, "speaker": "配角", "text": "补标对白 C"},
    },
    "批量追加": {
        "summary": "POST {'dialogues': [...]} = 批量追加",
        "value": {"dialogues": [{"start": 80, "end": 84}]},
    },
}

_EX_SEGMENTS = {
    "整表提交 3 段": {
        "value": {
            "segments": [
                {"order_index": 1, "window_start": 0, "window_end": 30, "duration": 6},
                {"order_index": 2, "window_start": 20, "window_end": 50, "duration": 8},
                {"order_index": 3, "window_start": 40, "window_end": 90, "duration": 10},
            ]
        }
    }
}

_EX_RECORDING = {
    "与当前排期完全一致（可锁定）": {
        "summary": "例如当前排期为 [27,35)",
        "value": {"recorded_start": 27, "recorded_end": 35},
    },
    "用 start/end 字段也行": {
        "value": {"start": 27, "end": 35},
    },
}


def create_app(db_path: Optional[str] = None) -> FastAPI:
    db_path = db_path or default_db_path()
    init_db(db_path)

    app = FastAPI(
        title="口述影像补录排期 API",
        version="1.0.0",
        description=(
            "短片（≤10 分钟）对白补标后，判定哪些已录解说要重录，"
            "并为未录 / 待补录段做最大化排期。\n\n"
            "* 时间均为**整秒**、半开区间 `[start, end)`，首尾相接允许、严格重叠才算撞；\n"
            "* 排期目标：先最大化排进段数，数量相同时保住最多原定起点；\n"
            "* 对白更新、录音状态变更、重排期在**同一 SQLite 事务**内生效；\n"
            "* 推荐从 `POST /demo/seed` 一键造场景，再到 `GET /films/{id}` 观察。"
        ),
    )
    app.state.db_path = db_path

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- 统一领域错误 ----
    @app.exception_handler(services.DomainError)
    async def domain_error_handler(_: Request, exc: services.DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": exc.code, "message": exc.message, **exc.extra}},
        )

    router = APIRouter()

    # ------------------------------------------------------------------ 基础
    @router.get("/", tags=["meta"], summary="服务信息")
    def root() -> dict[str, Any]:
        return {
            "service": "ad-rerecord-scheduler",
            "docs": "/docs",
            "health": "/health",
            "demo": "POST /demo/seed",
            "workflow": [
                "POST /films",
                "POST /films/{id}/intake",
                "POST /segments/{segment_id}/recording",
                "PUT /films/{id}/dialogues",
                "GET /films/{id}/schedule",
                "GET /films/{id}/rerecord-queue",
            ],
        }

    @router.get("/health", tags=["meta"], summary="健康检查（含 SQLite）")
    def health() -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok", "database": "sqlite", "db_path": app.state.db_path}

    # ------------------------------------------------------------------ 演示
    @router.post("/demo/seed", tags=["demo"], summary="一键生成“对白补标”演示场景")
    def demo_seed() -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return seed_demo(conn)

    # ------------------------------------------------------------------ 短片
    @router.post("/films", tags=["films"], summary="录入短片（时长 ≤ 600 秒）", status_code=201)
    def create_film(payload: FilmCreate = Body(..., openapi_examples=_EX_FILM)) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.create_film(conn, payload.duration, payload.title)

    @router.get("/films", tags=["films"], summary="短片列表（含统计）")
    def list_films() -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return {"films": services.list_films(conn)}

    @router.get("/films/{film_id}", tags=["films"], summary="短片全量状态：对白 + 各段时段/状态")
    def get_film(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.film_detail(conn, film_id)

    @router.patch("/films/{film_id}", tags=["films"], summary="修改短片标题")
    def patch_film(film_id: int, payload: FilmUpdate) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            if payload.title is None:
                return services.film_detail(conn, film_id)
            return services.update_film_title(conn, film_id, payload.title)

    # ----------------------------------------------------- 一次性录入 + 排期
    @router.post(
        "/films/{film_id}/intake",
        tags=["intake"],
        summary="一次性提交对白时段 + 最多 20 段解说，并立即排期",
    )
    def intake(
        film_id: int,
        payload: IntakeIn = Body(..., openapi_examples=_EX_INTAKE),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.intake(conn, film_id, payload.dialogues, payload.segments)

    # ------------------------------------------------------------------ 对白
    @router.get("/films/{film_id}/dialogues", tags=["dialogues"], summary="对白表")
    def get_dialogues(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            film = services.get_film_or_404(conn, film_id)
            return {
                "film_id": film_id,
                "duration": film["duration"],
                "dialogues": [
                    {
                        "id": r["id"],
                        "order_index": r["ord"],
                        "start": r["start_sec"],
                        "end": r["end_sec"],
                        "speaker": r["speaker"],
                        "text": r["text"],
                    }
                    for r in services.list_dialogues(conn, film_id)
                ],
            }

    @router.put(
        "/films/{film_id}/dialogues",
        tags=["dialogues"],
        summary="更新（整表替换）对白表：碰撞判定 + 录音状态 + 重排期同一事务生效",
    )
    def put_dialogues(
        film_id: int,
        payload: DialogueBatch = Body(..., openapi_examples=_EX_DIALOGUES_PUT),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.replace_dialogues(conn, film_id, payload.dialogues)

    @router.post(
        "/films/{film_id}/dialogues",
        tags=["dialogues"],
        summary="追加补标对白（单个对象 / 批量均可），同样原子触发判定与重排",
    )
    def post_dialogues(
        film_id: int,
        payload: DialogueBatch = Body(..., openapi_examples=_EX_DIALOGUE_POST),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.append_dialogues(conn, film_id, payload.dialogues)

    # ------------------------------------------------------------------ 解说
    @router.get("/films/{film_id}/segments", tags=["segments"], summary="解说段列表（含时段与状态）")
    def get_segments(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            services.get_film_or_404(conn, film_id)
            rows = services.list_segments(conn, film_id)
            return {"film_id": film_id, "segments": [segment_to_dict(r) for r in rows]}

    @router.put(
        "/films/{film_id}/segments",
        tags=["segments"],
        summary="整表替换解说段（≤20）并重新排期",
    )
    def put_segments(
        film_id: int,
        payload: SegmentBatch = Body(..., openapi_examples=_EX_SEGMENTS),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.replace_segments(conn, film_id, payload.segments)

    @router.post(
        "/films/{film_id}/segments",
        tags=["segments"],
        summary="追加解说段（总数 ≤20）并重新排期",
    )
    def post_segments(
        film_id: int,
        payload: SegmentBatch = Body(...),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.append_segments(conn, film_id, payload.segments)

    @router.get("/segments/{segment_id}", tags=["segments"], summary="单段详情")
    def get_segment(segment_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return segment_to_dict(services.get_segment_or_404(conn, segment_id))

    # -------------------------------------------------------------- 录音锁定
    @router.post(
        "/segments/{segment_id}/recording",
        tags=["recording"],
        summary="提交实录时段；与当前排期完全一致才锁定，否则 409 且状态不变",
    )
    def submit_recording(
        segment_id: int,
        payload: RecordingIn = Body(..., openapi_examples=_EX_RECORDING),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.submit_recording(
                conn, segment_id, payload.recorded_start, payload.recorded_end
            )

    # 语义别名：有些调用方习惯 /lock
    @router.post(
        "/segments/{segment_id}/lock",
        tags=["recording"],
        include_in_schema=False,
        summary="recording 的别名",
    )
    def lock_alias(
        segment_id: int,
        payload: RecordingIn = Body(...),
    ) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.submit_recording(
                conn, segment_id, payload.recorded_start, payload.recorded_end
            )

    # ------------------------------------------------------------------ 排期
    @router.get("/films/{film_id}/schedule", tags=["schedule"], summary="排期视图：已排/未排/补录队列")
    def get_schedule(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return services.schedule_view(conn, film_id)

    @router.post(
        "/films/{film_id}/schedule/run",
        tags=["schedule"],
        summary="手动重新排期（幂等；最大化段数，再保原定起点）",
    )
    def run_schedule(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            run = services.run_scheduling(conn, film_id, trigger="manual")
            view = services.schedule_view(conn, film_id)
            view["schedule_run"] = run
            return view

    @router.post("/films/{film_id}/reschedule", tags=["schedule"], include_in_schema=False)
    def reschedule_alias(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            run = services.run_scheduling(conn, film_id, trigger="manual_alias")
            view = services.schedule_view(conn, film_id)
            view["schedule_run"] = run
            return view

    @router.get(
        "/films/{film_id}/rerecord-queue",
        tags=["schedule"],
        summary="补录队列：编辑最关心的“哪些解说得重录”",
    )
    def rerecord_queue(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            view = services.schedule_view(conn, film_id)
            return {
                "film_id": film_id,
                "count": len(view["rerecord_queue"]),
                "rerecord_queue": view["rerecord_queue"],
            }

    # 根路径与 /api、/api/v1 前缀都挂同一套路由（后两者不在 /docs 重复展示）
    app.include_router(router)
    app.include_router(router, prefix="/api", include_in_schema=False)
    app.include_router(router, prefix="/api/v1", include_in_schema=False)

    return app


# uvicorn app.main:app 找到的默认应用（DB 路径取环境变量 AD_DB_PATH）
app = create_app(os.environ.get("AD_DB_PATH"))
