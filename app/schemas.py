"""请求 / 响应模型。

为方便演示与对接，输入模型对常见字段名做了别名兼容
（例如 duration / length / duration_seconds 都表示时长）。
输出字段保持唯一、规范，并额外给出布尔/中文状态，避免歧义。
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)


# ---------------------------------------------------------------------------
# 整秒：接受整数、整数值浮点、整数字符串；拒绝小数与布尔
# ---------------------------------------------------------------------------

def _to_whole_second(v: Any) -> int:
    if isinstance(v, bool):
        raise ValueError("时间必须是整秒，不能是布尔值")
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")) or not v.is_integer():
            raise ValueError("时间必须是整秒")
        return int(v)
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            return int(s)
        try:
            f = float(s)
        except ValueError as exc:
            raise ValueError("时间必须是整数秒") from exc
        if not f.is_integer():
            raise ValueError("时间必须是整秒（小数秒不接受）")
        return int(f)
    raise ValueError("时间必须是整秒")


Second = Annotated[int, BeforeValidator(_to_whole_second)]


class _FlexibleModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


# ---------------------------------------------------------------------------
# 短片
# ---------------------------------------------------------------------------

class FilmCreate(_FlexibleModel):
    title: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("title", "name", "film_title"),
    )
    duration: Second = Field(
        ge=1,
        le=600,
        validation_alias=AliasChoices(
            "duration", "duration_seconds", "length", "length_seconds"
        ),
        description="片长（整秒），不超过 600 秒（10 分钟）",
    )


class FilmUpdate(_FlexibleModel):
    title: Optional[str] = None


# ---------------------------------------------------------------------------
# 对白
# ---------------------------------------------------------------------------

class DialogueIn(_FlexibleModel):
    start: Second = Field(
        ge=0,
        validation_alias=AliasChoices(
            "start", "start_sec", "start_second", "start_time", "from"
        ),
    )
    end: Second = Field(
        validation_alias=AliasChoices(
            "end", "end_sec", "end_second", "end_time", "to"
        ),
    )
    speaker: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("speaker", "role", "character"),
    )
    text: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "text", "content", "label", "subtitle"
        ),
    )

    @model_validator(mode="after")
    def _check_order(self) -> "DialogueIn":
        # 与业务层一致的基本顺序校验（片长上界在业务层拿 film 后再查）
        if self.end <= self.start:
            raise ValueError("对白时段必须满足 0 <= start < end（半开整秒区间）")
        return self


class DialogueBatch(_FlexibleModel):
    """接受 {'dialogues': [...]}、裸数组、单个对白对象三种形态。"""

    dialogues: list[DialogueIn]

    @model_validator(mode="before")
    @classmethod
    def _wrap(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"dialogues": data}
        if isinstance(data, dict):
            if "dialogues" in data and isinstance(data["dialogues"], list):
                return data
            for key in ("dialogs", "items", "data"):
                if isinstance(data.get(key), list):
                    return {"dialogues": data[key]}
            # 单个对白对象
            if "start" in data or "start_sec" in data:
                return {"dialogues": [data]}
        return data


# ---------------------------------------------------------------------------
# 解说段
# ---------------------------------------------------------------------------

class SegmentIn(_FlexibleModel):
    order_index: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices(
            "order_index", "order", "index", "seq", "sequence", "no"
        ),
        description="剧情顺序（从 1 开始）；省略时按数组顺序",
    )
    window_start: Second = Field(
        ge=0,
        validation_alias=AliasChoices(
            "window_start", "win_start", "start_window", "window_start_sec", "ws"
        ),
    )
    window_end: Second = Field(
        validation_alias=AliasChoices(
            "window_end", "win_end", "end_window", "window_end_sec", "we"
        ),
    )
    duration: Second = Field(
        ge=1,
        validation_alias=AliasChoices(
            "duration", "length", "dur", "duration_seconds"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _unfold_window(cls, data: Any) -> Any:
        """支持 window=[start,end] 或 window={'start':..,'end':..}。"""
        if not isinstance(data, dict):
            return data
        d = dict(data)
        w = None
        for key in ("window", "time_window", "playable_window", "range"):
            if key in d:
                w = d.pop(key)
                break
        if w is not None and "window_start" not in d and "win_start" not in d:
            if isinstance(w, (list, tuple)) and len(w) == 2:
                d.setdefault("window_start", w[0])
                d.setdefault("window_end", w[1])
            elif isinstance(w, dict):
                d.setdefault("window_start", w.get("start", w.get("window_start")))
                d.setdefault("window_end", w.get("end", w.get("window_end")))
        return d

    @model_validator(mode="after")
    def _check(self) -> "SegmentIn":
        if self.window_end <= self.window_start:
            raise ValueError("可播窗口必须满足 window_start < window_end")
        return self


class SegmentBatch(_FlexibleModel):
    """接受 {'segments': [...]}、裸数组、单个解说对象。"""

    segments: list[SegmentIn]

    @model_validator(mode="before")
    @classmethod
    def _wrap(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"segments": data}
        if isinstance(data, dict):
            for key in ("segments", "narrations", "descriptions", "items", "ads"):
                if isinstance(data.get(key), list):
                    return {"segments": data[key]}
            if any(k in data for k in ("duration", "window_start", "window")):
                return {"segments": [data]}
        return data


# ---------------------------------------------------------------------------
# 一次性录入（对白 + 解说）
# ---------------------------------------------------------------------------

class IntakeIn(_FlexibleModel):
    dialogues: list[DialogueIn] = Field(default_factory=list)
    segments: list[SegmentIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if "dialogues" not in d:
            for k in ("dialogs",):
                if k in d:
                    d["dialogues"] = d[k]
                    break
        if "segments" not in d:
            for k in ("narrations", "descriptions", "items", "ads"):
                if isinstance(d.get(k), list):
                    d["segments"] = d[k]
                    break
        return d


# ---------------------------------------------------------------------------
# 实录 / 锁定
# ---------------------------------------------------------------------------

class RecordingIn(_FlexibleModel):
    recorded_start: Second = Field(
        validation_alias=AliasChoices(
            "recorded_start", "start", "actual_start", "recording_start"
        ),
    )
    recorded_end: Second = Field(
        validation_alias=AliasChoices(
            "recorded_end", "end", "actual_end", "recording_end"
        ),
    )

    @model_validator(mode="after")
    def _check(self) -> "RecordingIn":
        if self.recorded_end <= self.recorded_start:
            raise ValueError("实录时段必须满足 start < end")
        return self


# ---------------------------------------------------------------------------
# 交接包发布
# ---------------------------------------------------------------------------

class HandoffPublishIn(_FlexibleModel):
    """发布 / 选定交接包时的可选备注；没有请求体也可以。"""

    film_id: Optional[int] = Field(
        default=None,
        validation_alias=AliasChoices("film_id", "filmId", "film"),
    )
    note: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("note", "comment", "remark", "message"),
    )
    published_by: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("published_by", "editor", "operator"),
    )

    def normalized_note(self) -> Optional[str]:
        parts = [self.note, f"by={self.published_by}" if self.published_by else None]
        text = " | ".join(p for p in parts if p)
        return text[:500] or None
