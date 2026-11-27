"""口述影像补录排期服务 —— FastAPI 入口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：
    http://localhost:8000/docs
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any, Optional

from fastapi import APIRouter, Body, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from . import handoff, services
from .db import db_session, default_db_path, init_db, segment_to_dict
from .demo import seed_demo, seed_handoff_demo
from .media import MediaStore, resolve_media_dir
from .schemas import (
    DialogueBatch,
    FilmCreate,
    FilmUpdate,
    HandoffPublishIn,
    IntakeIn,
    RecordingIn,
    SegmentBatch,
    _to_whole_second,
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

# /docs 里展示 multipart 上传 WAV 的请求体结构（真正的 Try-it-out 文件选择器
# 在 POST /segments/{id}/recording/upload 上）。
_RECORDING_MULTIPART_SCHEMA = {
    "type": "object",
    "required": ["recorded_start", "recorded_end"],
    "properties": {
        "recorded_start": {
            "type": "integer",
            "description": "实录开始秒（也兼容 start / actual_start）",
            "example": 27,
        },
        "recorded_end": {
            "type": "integer",
            "description": "实录结束秒（也兼容 end / actual_end）",
            "example": 35,
        },
        "wav": {
            "type": "string",
            "format": "binary",
            "description": "可选。未压缩 PCM WAV；时长必须等于 recorded_end-recorded_start",
        },
    },
}

_EX_HANDOFF_NOTE = {
    "带交接备注": {"value": {"note": "第 12 集混音交接", "published_by": "编辑小王"}},
    "空对象也可以": {"value": {}},
}


# ---------------------------------------------------------------------------
# 录音提交请求解析：同一端点同时支持
#   1) application/json（v1 形态，仅区间；也接受 base64 WAV 字段）
#   2) multipart/form-data（区间字段 + 可选 WAV 文件）
#   3) application/x-www-form-urlencoded（无文件时）
# ---------------------------------------------------------------------------

_WAV_FILE_FIELDS = (
    "wav", "file", "audio", "wav_file", "recording_wav",
    "recording_file", "upload", "audio_file",
)
_WAV_B64_FIELDS = ("wav_base64", "audio_base64", "file_base64", "wav_data", "wav")


def _validate_recording_dict(data: Any) -> RecordingIn:
    try:
        return RecordingIn.model_validate(data)
    except Exception as exc:  # pydantic.ValidationError -> FastAPI 标准 422
        errors = getattr(exc, "errors", None)
        raise RequestValidationError(errors() if callable(errors) else [{"msg": str(exc)}])


def _coerce_second(value: Any) -> int:
    try:
        return int(_to_whole_second(value))
    except Exception as exc:
        raise services.DomainError(
            422, "invalid_second", f"时间必须是整秒，收到 {value!r}"
        ) from exc


def _decode_b64_wav(body: dict[str, Any]) -> Optional[bytes]:
    for key in _WAV_B64_FIELDS:
        value = body.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        raw = value.strip()
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            return base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise services.DomainError(
                422, "invalid_wav_encoding", f"WAV 的 base64 内容无法解码：{exc}"
            ) from exc
    return None


async def parse_recording_request(
    request: Request,
) -> tuple[int, int, Optional[bytes], Optional[str]]:
    """返回 (start, end, wav_bytes|None, 原始文件名|None)。"""
    content_type = request.headers.get("content-type", "").lower()
    query_fallback = {k: v for k, v in request.query_params.items()}

    if content_type.startswith("multipart/form-data") or content_type.startswith(
        "application/x-www-form-urlencoded"
    ):
        form = await request.form()
        data = {k: v for k, v in form.items() if not isinstance(v, StarletteUploadFile)}

        payload = _validate_recording_dict({**query_fallback, **data})

        upload: Optional[UploadFile] = None
        for key in _WAV_FILE_FIELDS:
            candidate = form.get(key)
            if isinstance(candidate, StarletteUploadFile):
                upload = candidate  # type: ignore[assignment]
                break
        if upload is None:  # 任意文件字段兜底
            for value in form.values():
                if isinstance(value, StarletteUploadFile):
                    upload = value  # type: ignore[assignment]
                    break

        wav_bytes: Optional[bytes] = None
        filename: Optional[str] = None
        if upload is not None:
            filename = upload.filename
            wav_bytes = await upload.read()
            # Swagger 未选文件时会提交 filename="" 的空 part，视为“未附 WAV”。
            if not wav_bytes and not filename:
                wav_bytes = None
            elif not wav_bytes:
                raise services.DomainError(422, "invalid_wav", "上传的 WAV 文件为空")
        return payload.recorded_start, payload.recorded_end, wav_bytes, filename

    # 默认按 JSON 处理（保持 v1 调用完全兼容）
    try:
        body = await request.json()
    except Exception:
        # 没有 JSON body 时，允许完全用 query 参数传 start/end
        if {"start", "end"} & set(query_fallback) or {
            "recorded_start",
            "recorded_end",
        } <= set(query_fallback):
            payload = _validate_recording_dict(query_fallback)
            return payload.recorded_start, payload.recorded_end, None, None
        raise services.DomainError(
            422,
            "invalid_request_body",
            "请求体必须是 JSON，或 multipart/form-data（区间字段 + 可选 WAV 文件）",
        )
    if not isinstance(body, dict):
        raise services.DomainError(422, "invalid_request_body", "JSON 请求体必须是对象")
    payload = _validate_recording_dict({**query_fallback, **body})
    return (
        payload.recorded_start,
        payload.recorded_end,
        _decode_b64_wav(body),
        body.get("wav_filename") if isinstance(body.get("wav_filename"), str) else None,
    )


def create_app(db_path: Optional[str] = None, media_dir: Optional[str] = None) -> FastAPI:
    db_path = db_path or default_db_path()
    init_db(db_path)
    media_root = resolve_media_dir(media_dir or os.environ.get("AD_MEDIA_DIR"), db_path)
    media = MediaStore(media_root)

    app = FastAPI(
        title="口述影像补录排期 + 解说原音交接 API",
        version="2.0.0",
        description=(
            "短片（≤10 分钟）对白补标后，判定哪些已录解说要重录，"
            "为未录 / 待补录段做最大化排期；录音师可提交带 PCM WAV 的实录，"
            "编辑可发布含各段 WAV + 清单的交接 ZIP，供混音师下载。\n\n"
            "* 时间均为**整秒**、半开区间 `[start, end)`，首尾相接允许、严格重叠才算撞；\n"
            "* 实录区间与当前排期逐秒一致才锁定；WAV 时长须与实录秒数一致；\n"
            "* 交接包要求每段都有 **locked 实录 + 本次实录 WAV**，缺哪段报哪段；\n"
            "* 选定材料后若解说清单 / 所用实录 / WAV 生变，本次发布退回（409），"
            "上一次成功发布的 ZIP 仍可下载；\n"
            "* 推荐从 `POST /demo/handoff-seed` 一键生成可下载的完整交接演示。"
        ),
    )
    app.state.db_path = db_path
    app.state.media = media
    app.state.media_dir = str(media_root)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ---- 统一领域错误 ----
    @app.exception_handler(services.DomainError)
    async def domain_error_handler(_: Request, exc: services.DomainError) -> JSONResponse:
        error = {"code": exc.code, "message": exc.message, **exc.extra}
        # extra 同时展开到响应顶层，方便脚本直接取 missing / changes 等字段；
        # detail 内保留与 v1 一致的标准结构。
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": error, **exc.extra},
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
            "handoff_demo": "POST /demo/handoff-seed",
            "workflow": [
                "POST /films",
                "POST /films/{id}/intake",
                "POST /segments/{segment_id}/recording  (JSON 或 multipart 附 PCM WAV)",
                "PUT /films/{id}/dialogues",
                "POST /films/{id}/handoff-packages",
                "GET /films/{id}/handoff/download  (混音师下载上次成功发布的 ZIP)",
                "GET /films/{id}/schedule",
                "GET /films/{id}/rerecord-queue",
            ],
        }

    @router.get("/health", tags=["meta"], summary="健康检查（含 SQLite + 媒体目录）")
    def health(request: Request) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            conn.execute("SELECT 1").fetchone()
        media: MediaStore = request.app.state.media
        return {
            "status": "ok",
            "database": "sqlite",
            "db_path": app.state.db_path,
            "media_dir": str(media.root),
            "wav_dir_writable": os.access(media.wav_dir, os.W_OK),
            "package_dir_writable": os.access(media.package_dir, os.W_OK),
        }

    # ------------------------------------------------------------------ 演示
    @router.post("/demo/seed", tags=["demo"], summary="一键生成“对白补标”演示场景（锁定段带示例 WAV）")
    def demo_seed(request: Request) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return seed_demo(conn, media=request.app.state.media)

    @router.post(
        "/demo/handoff-seed",
        tags=["demo"],
        summary="一键生成“全部锁定 + WAV 齐全 + 已发布一个交接包”的混音演示场景",
    )
    def demo_handoff_seed(request: Request, publish: bool = True) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return seed_handoff_demo(conn, request.app.state.media, publish=publish)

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
    _RECORDING_REQUEST_BODY = {
        "required": True,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/RecordingIn"},
                "examples": _EX_RECORDING,
            },
            "multipart/form-data": {"schema": _RECORDING_MULTIPART_SCHEMA},
        },
    }

    @router.post(
        "/segments/{segment_id}/recording",
        tags=["recording"],
        summary="提交实录（可附 PCM WAV）；区间与当前排期一致才锁定，失败保留原实录和文件",
        openapi_extra={"requestBody": _RECORDING_REQUEST_BODY},
    )
    @router.post(
        "/segments/{segment_id}/lock",
        tags=["recording"],
        include_in_schema=False,
        summary="recording 的别名",
        openapi_extra={"requestBody": _RECORDING_REQUEST_BODY},
    )
    async def submit_recording_route(segment_id: int, request: Request) -> dict[str, Any]:
        start, end, wav_bytes, wav_name = await parse_recording_request(request)
        with db_session(app.state.db_path) as conn:
            return services.submit_recording(
                conn,
                segment_id,
                start,
                end,
                wav_bytes=wav_bytes,
                wav_filename=wav_name,
                media=request.app.state.media,
            )

    @router.post(
        "/segments/{segment_id}/recording/upload",
        tags=["recording"],
        summary="用 multipart 上传实录区间 + PCM WAV（/docs 文件选择器入口）",
    )
    async def upload_recording_route(
        segment_id: int,
        request: Request,
        recorded_start: int = Form(..., description="实录开始秒"),
        recorded_end: int = Form(..., description="实录结束秒"),
        wav: Optional[UploadFile] = File(
            default=None, description="未压缩 PCM WAV；时长须等于 end-start"
        ),
    ) -> dict[str, Any]:
        wav_bytes = await wav.read() if wav is not None else None
        if wav is not None and not wav_bytes and not wav.filename:
            wav_bytes = None
        with db_session(app.state.db_path) as conn:
            return services.submit_recording(
                conn,
                segment_id,
                recorded_start,
                recorded_end,
                wav_bytes=wav_bytes,
                wav_filename=getattr(wav, "filename", None),
                media=request.app.state.media,
            )

    @router.get(
        "/segments/{segment_id}/recording/wav",
        tags=["recording", "mixer"],
        summary="下载该段“当前实录”的 WAV 原音（混音师单段入口）",
        responses={200: {"content": {"audio/wav": {}}, "description": "PCM WAV 文件"}},
    )
    @router.get(
        "/segments/{segment_id}/wav",
        tags=["recording", "mixer"],
        include_in_schema=False,
    )
    @router.get(
        "/recordings/{segment_id}/wav",
        tags=["recording", "mixer"],
        include_in_schema=False,
    )
    def download_segment_wav(segment_id: int, request: Request) -> FileResponse:
        with db_session(app.state.db_path) as conn:
            _, path, download_name = services.get_current_wav_file(
                conn, segment_id, request.app.state.media
            )
        return FileResponse(
            path,
            media_type="audio/wav",
            filename=download_name,
            headers={"Cache-Control": "no-store"},
        )

    def _query_interval_or_current(
        conn: Any, segment_id: int, request: Request
    ) -> tuple[int, int]:
        """raw 上传时：优先 query 中的区间，否则用当前排期区间。"""
        seg = services.get_segment_or_404(conn, segment_id)
        q = request.query_params

        def _one(*keys: str) -> Optional[int]:
            for k in keys:
                if k in q:
                    return _coerce_second(q[k])
            return None

        start = _one("recorded_start", "start", "actual_start")
        end = _one("recorded_end", "end", "actual_end")
        if start is None:
            start = seg["scheduled_start"]
        if end is None:
            end = seg["scheduled_end"]
        if start is None or end is None:
            raise services.DomainError(
                409,
                "segment_not_scheduled",
                "该段当前没有有效排期；raw 上传 WAV 时请通过 ?start=&end= 指定与排期一致的实录区间",
                {"segment_id": segment_id},
            )
        return int(start), int(end)

    @router.put(
        "/segments/{segment_id}/recording/wav",
        tags=["recording"],
        summary="以 raw request body 上传 PCM WAV（区间取 query 或当前排期）并锁定",
        include_in_schema=False,
    )
    @router.post(
        "/segments/{segment_id}/recording/wav",
        tags=["recording"],
        include_in_schema=False,
    )
    @router.post("/segments/{segment_id}/wav", tags=["recording"], include_in_schema=False)
    async def upload_raw_wav(segment_id: int, request: Request) -> dict[str, Any]:
        data = await request.body()
        filename = request.query_params.get("filename")
        with db_session(app.state.db_path) as conn:
            start, end = _query_interval_or_current(conn, segment_id, request)
            return services.submit_recording(
                conn,
                segment_id,
                start,
                end,
                wav_bytes=data or None,
                wav_filename=filename,
                media=request.app.state.media,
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

    # ==================================================================
    # 交接包 / 混音师下载
    # ==================================================================

    def _conflict_response(error: dict[str, Any]) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": error, **error},
        )

    def _package_envelope(view: dict[str, Any]) -> dict[str, Any]:
        # 顶层保留常用字段，同时提供 {"package": {...}} 嵌套形态
        return {**view, "package": view}

    def _build_and_finalize(package_id: int) -> Any:
        """选定快照 -> 无事务打包 -> 短事务乐观校验并转正/退回。"""
        # 阶段 1：读出选定快照（短事务，立即关闭，不把事务带到打包期间）
        with db_session(app.state.db_path) as conn:
            row = handoff.get_package_row_or_404(conn, package_id)
            if row["status"] == handoff.STATUS_REJECTED:
                raise services.DomainError(
                    409,
                    "handoff_package_rejected",
                    "该次发布已因材料变化被退回；请重新选定材料并发布新的交接包",
                    {"package_id": package_id},
                )
            if row["status"] == handoff.STATUS_READY:
                return _package_envelope(handoff.package_view(conn, row))
            package_brief = {"id": row["id"], "package_no": row["package_no"]}
            selection = json.loads(row["selection_json"])

        # 阶段 2：打包 ZIP（不持有任何 DB 连接/事务，其它写入可正常提交）
        tmp_path, manifest = handoff.build_package_zip(
            package_brief, selection, app.state.media
        )

        # 阶段 3：重开短事务做指纹校验
        with db_session(app.state.db_path) as conn:
            result = handoff.finalize_package(
                conn, package_id, app.state.media, tmp_path, manifest
            )
            if result["conflict"] is not None:
                # 退出 with 时正常 commit rejected 状态，然后返回 409
                error = result["conflict"]
                error["package"] = result["package"]
            else:
                return _package_envelope(result["package"])

        return _conflict_response(error)

    @router.get(
        "/films/{film_id}/handoff",
        tags=["handoff", "mixer"],
        summary="交接总览：可否发布、缺哪些段、上次成功发布的包与混音下载地址",
    )
    def handoff_overview(film_id: int, request: Request) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            return handoff.handoff_overview(conn, film_id, request.app.state.media)

    @router.post(
        "/films/{film_id}/handoff/selections",
        tags=["handoff"],
        status_code=201,
        summary="选定材料（发布第一步）：逐段校验 locked 实录 + 本次 WAV，固化指纹快照",
    )
    @router.post(
        "/films/{film_id}/handoff/select",
        tags=["handoff"],
        include_in_schema=False,
        status_code=201,
    )
    def create_selection_route(
        film_id: int,
        request: Request,
        payload: Optional[HandoffPublishIn] = Body(default=None),
    ) -> dict[str, Any]:
        note = payload.normalized_note() if payload is not None else None
        with db_session(app.state.db_path) as conn:
            view = handoff.create_selection(
                conn, film_id, request.app.state.media, note=note
            )
        view["next_step"] = {
            "method": "POST",
            "url": f"/handoff-packages/{view['id']}/publish",
            "description": "打包 ZIP 并做材料指纹复核；若选定后材料生变会返回 409 selection_changed",
        }
        return view

    @router.post(
        "/films/{film_id}/handoff-package",
        tags=["handoff"],
        include_in_schema=False,
    )
    @router.post(
        "/films/{film_id}/handoff-packages",
        tags=["handoff"],
        summary="一步发布交接包：选定 -> 打包 ZIP+清单 -> 指纹复核；不完整逐段报错",
        openapi_extra={
            "requestBody": {
                "required": False,
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HandoffPublishIn"}, "examples": _EX_HANDOFF_NOTE}},
            }
        },
    )
    @router.post(
        "/films/{film_id}/handoff",
        tags=["handoff"],
        include_in_schema=False,
    )
    @router.post(
        "/films/{film_id}/handoff/publish",
        tags=["handoff"],
        include_in_schema=False,
    )
    def publish_handoff_now(
        film_id: int,
        request: Request,
        payload: Optional[HandoffPublishIn] = Body(default=None),
    ) -> Any:
        note = payload.normalized_note() if payload is not None else None
        with db_session(app.state.db_path) as conn:
            view = handoff.create_selection(
                conn, film_id, request.app.state.media, note=note, trigger="one_shot"
            )
            package_id = view["id"]
        return _build_and_finalize(package_id)

    @router.post(
        "/handoff-packages",
        tags=["handoff"],
        summary="在包集合上直接发布（body 需含 film_id）",
        include_in_schema=False,
    )
    def create_handoff_package_collection(
        request: Request,
        payload: HandoffPublishIn = Body(...),
    ) -> Any:
        if payload.film_id is None:
            raise services.DomainError(
                422,
                "film_id_required",
                "请在请求体中提供 film_id，或改用 POST /films/{film_id}/handoff-packages",
            )
        with db_session(app.state.db_path) as conn:
            view = handoff.create_selection(
                conn,
                payload.film_id,
                request.app.state.media,
                note=payload.normalized_note(),
                trigger="one_shot_collection",
            )
            package_id = view["id"]
        return _build_and_finalize(package_id)

    @router.get(
        "/films/{film_id}/handoff-packages",
        tags=["handoff"],
        summary="该片的发布尝试列表（selected / ready / rejected）",
    )
    def list_handoff_packages(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            packages = handoff.list_package_views(conn, film_id)
        return {"film_id": film_id, "count": len(packages), "packages": packages}

    @router.get(
        "/films/{film_id}/handoff/latest",
        tags=["handoff", "mixer"],
        summary="最近一次成功发布的交接包元数据（没有则 latest=null）",
    )
    def latest_handoff(film_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            row = handoff.latest_ready_row(conn, film_id)
            latest = handoff.package_view(conn, row) if row is not None else None
        return {"film_id": film_id, "latest": latest}

    @router.get(
        "/films/{film_id}/handoff-package/download",
        tags=["handoff", "mixer"],
        include_in_schema=False,
    )
    @router.get(
        "/films/{film_id}/handoff/download",
        tags=["handoff", "mixer"],
        summary="★ 混音师入口：下载上次成功发布的交接 ZIP（发布失败也不受影响）",
        responses={200: {"content": {"application/zip": {}}, "description": "交接 ZIP"}},
    )
    @router.get(
        "/films/{film_id}/handoff/latest/download",
        tags=["handoff", "mixer"],
        include_in_schema=False,
    )
    @router.get(
        "/films/{film_id}/handoff.zip",
        tags=["mixer"],
        include_in_schema=False,
    )
    @router.get(
        "/mixer/films/{film_id}/handoff.zip",
        tags=["mixer"],
        summary="混音师固定下载地址（.zip 形态别名）",
    )
    def download_latest_handoff(film_id: int, request: Request) -> FileResponse:
        with db_session(app.state.db_path) as conn:
            row = handoff.latest_ready_row(conn, film_id)
            if row is None:
                raise services.DomainError(
                    404,
                    "no_published_handoff",
                    "该片还没有成功发布的交接包；请先由编辑发布（POST /films/{id}/handoff-packages）",
                    {
                        "film_id": film_id,
                        "publish_url": f"/films/{film_id}/handoff-packages",
                    },
                )
            zip_relpath = row["zip_relpath"]
            package_no = row["package_no"]
            package_id = row["id"]
            path = request.app.state.media.package_abs_path(zip_relpath)
        if not path.is_file():
            raise services.DomainError(
                410,
                "handoff_zip_file_missing",
                "数据库记录了成功发布，但 ZIP 文件在存储中丢失",
                {"package_id": package_id},
            )
        return FileResponse(
            path,
            media_type="application/zip",
            filename=f"handoff_film{film_id}_package{package_no}.zip",
            headers={"Cache-Control": "no-store"},
        )

    @router.post(
        "/handoff-packages/{package_id}/publish",
        tags=["handoff"],
        summary="发布指定的已选定包：打包 + 指纹复核（材料生变则 409 退回）",
    )
    @router.post(
        "/handoff-packages/{package_id}/finalize",
        tags=["handoff"],
        include_in_schema=False,
    )
    def publish_selected_package(package_id: int) -> Any:
        return _build_and_finalize(package_id)

    @router.get(
        "/handoff-packages/{package_id}",
        tags=["handoff"],
        summary="交接包详情（状态 / 清单 / 退回原因与变化项）",
    )
    def get_handoff_package(package_id: int) -> dict[str, Any]:
        with db_session(app.state.db_path) as conn:
            row = handoff.get_package_row_or_404(conn, package_id)
            return handoff.package_view(conn, row)

    @router.get(
        "/handoff-packages/{package_id}/download",
        tags=["handoff", "mixer"],
        summary="按包 ID 下载某次成功发布的交接 ZIP（不可变）",
        responses={200: {"content": {"application/zip": {}}, "description": "交接 ZIP"}},
    )
    @router.get(
        "/handoff/packages/{package_id}/download",
        tags=["handoff", "mixer"],
        include_in_schema=False,
    )
    def download_handoff_package(package_id: int, request: Request) -> FileResponse:
        with db_session(app.state.db_path) as conn:
            row = handoff.get_package_row_or_404(conn, package_id)
            if row["status"] != handoff.STATUS_READY or not row["zip_relpath"]:
                raise services.DomainError(
                    409,
                    "handoff_package_not_published",
                    f"交接包当前状态为 {row['status']}，尚不能下载；只有 ready 包可下载",
                    {"package_id": package_id, "status": row["status"]},
                )
            film_id = row["film_id"]
            package_no = row["package_no"]
            zip_relpath = row["zip_relpath"]
            path = request.app.state.media.package_abs_path(zip_relpath)
        if not path.is_file():
            raise services.DomainError(
                410,
                "handoff_zip_file_missing",
                "ZIP 文件在存储中丢失",
                {"package_id": package_id},
            )
        return FileResponse(
            path,
            media_type="application/zip",
            filename=f"handoff_film{film_id}_package{package_no}.zip",
            headers={"Cache-Control": "no-store"},
        )

    # 根路径与 /api、/api/v1 前缀都挂同一套路由（后两者不在 /docs 重复展示）
    app.include_router(router)
    app.include_router(router, prefix="/api", include_in_schema=False)
    app.include_router(router, prefix="/api/v1", include_in_schema=False)

    return app


# uvicorn app.main:app 找到的默认应用（DB 路径取环境变量 AD_DB_PATH）
app = create_app(os.environ.get("AD_DB_PATH"))
