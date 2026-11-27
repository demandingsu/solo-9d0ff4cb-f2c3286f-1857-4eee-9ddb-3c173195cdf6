"""PCM WAV 校验与演示音频生成（只依赖 Python 标准库）。

业务约定
--------
* 录音师提交的音频必须是**未压缩 PCM WAV**（``wave`` 模块可解析、
  ``comptype == 'NONE'``）；
* WAV 的实际时长（``nframes / framerate``，秒，可以是小数）必须与
  实录区间长度 ``recorded_end - recorded_start``（整秒）一致，
  允许 ``DURATION_TOLERANCE_SEC`` 以内的误差（PCM 通常严格相等）。
"""

from __future__ import annotations

import io
import math
import struct
import wave
from dataclasses import dataclass
from typing import Optional

# 时长一致性容差（秒）。整秒区间 + 常规整秒帧数的 WAV 会严格相等；
# 容差只是避免极端帧率/工具舍入造成误拒。
DURATION_TOLERANCE_SEC = 0.1


class WavValidationError(Exception):
    def __init__(self, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


@dataclass(frozen=True)
class WavInfo:
    channels: int
    sample_width: int
    frame_rate: int
    n_frames: int
    duration_sec: float
    comptype: str

    def duration_matches(self, expected_seconds: int) -> bool:
        return abs(self.duration_sec - float(expected_seconds)) <= DURATION_TOLERANCE_SEC + 1e-9


def _parse_extensible_or_other_pcm(data: bytes) -> WavInfo:
    """wave 模块只认 wFormatTag=1；这里兜底识别 EXTENSIBLE(0xFFFE) PCM。

    同时也负责给出更明确的“非 PCM / 压缩格式”错误。
    """
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise WavValidationError("invalid_wav", "不是有效的 RIFF/WAVE 文件")

    pos = 12
    fmt: Optional[bytes] = None
    data_bytes = 0
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        (size,) = struct.unpack_from("<I", data, pos + 4)
        body = pos + 8
        if body + size > len(data):
            raise WavValidationError("invalid_wav", "WAV chunk 长度越界（文件可能已损坏）")
        if chunk_id == b"fmt ":
            fmt = data[body:body + size]
        elif chunk_id == b"data":
            data_bytes += size
        pos = body + size + (size & 1)  # chunk 按偶数字节对齐

    if fmt is None or len(fmt) < 16:
        raise WavValidationError("invalid_wav", "WAV 缺少 fmt chunk")

    tag, channels, rate, _avg_bps, block_align = struct.unpack_from("<HHLLH", fmt, 0)
    (bits,) = struct.unpack_from("<H", fmt, 14)

    is_pcm = tag == 0x0001
    if tag == 0xFFFE and len(fmt) >= 40:
        # EXTENSIBLE：fmt+24 处是 sub-format GUID，其 Data1==1 即 PCM，
        # 其余 12 字节应等于 KSDATAFORMAT_SUBTYPE_PCM 的固定后缀。
        sub = fmt[24:40]
        data1, data2, data3 = struct.unpack_from("<IHH", sub, 0)
        pcm_tail = sub[8:16] == bytes.fromhex("800000aa00389b71")
        is_pcm = data1 == 0x0001 and data2 == 0x0000 and data3 == 0x0010 and pcm_tail

    if not is_pcm:
        raise WavValidationError(
            "unsupported_wav_format",
            f"只接受未压缩 PCM WAV，检测到 wFormatTag={tag:#06x}（非 PCM）",
            {"format_tag": tag},
        )
    if not channels or rate <= 0 or bits <= 0:
        raise WavValidationError("invalid_wav", "WAV 声道数 / 采样率 / 位深非法")

    sampwidth = bits // 8
    frame_size = block_align or channels * sampwidth
    n_frames = data_bytes // frame_size if frame_size else 0
    return WavInfo(
        channels=channels,
        sample_width=sampwidth,
        frame_rate=rate,
        n_frames=n_frames,
        duration_sec=n_frames / float(rate),
        comptype="NONE",
    )


def read_pcm_wav(data: bytes) -> WavInfo:
    """解析并校验 PCM WAV；不合法时抛 :class:`WavValidationError`。"""
    if data is None or len(data) == 0:
        raise WavValidationError("invalid_wav", "WAV 文件为空")
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            nchannels, sampwidth, framerate, nframes, comptype, compname = wf.getparams()
            # 主动读一帧数据，确保 data chunk 没有截断（有些损坏在 read 时才暴露）。
            if nframes > 0:
                wf.readframes(min(1, nframes))
    except WavValidationError:
        raise
    except wave.Error:
        # 可能是 EXTENSIBLE PCM，交给兜底解析器给出结论
        return _parse_extensible_or_other_pcm(data)
    except (EOFError, struct.error, ValueError, OSError) as exc:
        raise WavValidationError(
            "invalid_wav",
            f"无法解析为 WAV（需要未压缩 PCM WAV）：{exc}",
        ) from exc

    if comptype != "NONE":
        raise WavValidationError(
            "unsupported_wav_format",
            f"只接受未压缩 PCM WAV，检测到压缩类型 {comptype!r}",
            {"comptype": comptype},
        )
    if framerate <= 0:
        raise WavValidationError("invalid_wav", "WAV 采样率非法")
    if sampwidth <= 0:
        raise WavValidationError("invalid_wav", "WAV 位深非法")

    return WavInfo(
        channels=nchannels,
        sample_width=sampwidth,
        frame_rate=framerate,
        n_frames=nframes,
        duration_sec=nframes / float(framerate),
        comptype=comptype,
    )


def generate_tone_wav(
    seconds: int,
    *,
    frequency: float = 440.0,
    sample_rate: int = 8000,
    amplitude: int = 12000,
) -> bytes:
    """生成一段单声道 16-bit PCM 提示音 WAV（演示 / 测试用）。

    帧数严格等于 ``sample_rate * seconds``，因此时长严格等于 ``seconds`` 秒，
    可以直接通过“时长与实录一致”的校验。
    """
    if seconds < 1:
        raise ValueError("seconds must be >= 1")
    n_frames = sample_rate * int(seconds)
    # 首尾 8ms 淡入淡出，避免爆音。
    fade = min(sample_rate // 125, n_frames // 2)
    frames = bytearray()
    for i in range(n_frames):
        gain = 1.0
        if fade:
            if i < fade:
                gain = i / fade
            elif i > n_frames - fade:
                gain = (n_frames - i) / fade
        value = int(amplitude * gain * math.sin(2.0 * math.pi * frequency * i / sample_rate))
        frames += struct.pack("<h", value)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()
