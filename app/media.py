"""媒体文件存储。

目录（默认与 SQLite 同目录下的 ``media/``，Compose 中为 ``/data/media``）：

* ``wavs/<sha256>.wav`` —— 实录 WAV 以**内容哈希**保存，天然不可变、去重；
  segment 行只保存当前 take 指向的哈希。重新提交若未带新 WAV，
  segment 的指针被清空，旧哈希文件即使仍在磁盘上也不会再被当作“本次实录”。
* ``packages/handoff_f<film>_n<no>_<sha12>.zip`` —— 每次成功发布的交接包，
  文件名带哈希、只写一次，因此“上一次成功发布的包”永远可下载。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Optional


class MediaStore:
    def __init__(self, root: os.PathLike | str):
        self.root = Path(root)
        self.wav_dir = self.root / "wavs"
        self.package_dir = self.root / "packages"
        self.wav_dir.mkdir(parents=True, exist_ok=True)
        self.package_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ WAV
    @staticmethod
    def sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def wav_abs_path(self, relpath: str) -> Path:
        # relpath 由本服务生成（wavs/<sha>.wav）；resolve 后限制在 root 内，
        # 避免任何路径拼接意外。
        p = (self.root / relpath).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"非法的媒体相对路径: {relpath!r}")
        return p

    def store_wav(self, data: bytes) -> tuple[str, str, int]:
        """按内容哈希落盘（已存在则复用），返回 (相对路径, sha256, 字节数)。"""
        digest = self.sha256_bytes(data)
        rel = f"wavs/{digest}.wav"
        target = self.wav_abs_path(rel)
        if not target.exists():
            tmp = target.with_suffix(".wav.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        return rel, digest, len(data)

    # -------------------------------------------------------------- packages
    def package_tmp_path(self, package_id: int) -> Path:
        return self.package_dir / f".building_p{package_id}_{os.getpid()}.zip.tmp"

    def package_abs_path(self, relpath: str) -> Path:
        p = (self.root / relpath).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"非法的包相对路径: {relpath!r}")
        return p

    def commit_package(self, tmp_path: Path, film_id: int, package_no: int) -> tuple[str, str, int]:
        """把构建好的临时 ZIP 原子改名为不可变正式文件。"""
        data = tmp_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        rel = f"packages/handoff_f{film_id}_n{package_no}_{digest[:12]}.zip"
        target = self.package_abs_path(rel)
        if tmp_path.resolve() != target:
            os.replace(tmp_path, target)
        return rel, digest, len(data)

    def discard_tmp(self, tmp_path: Optional[Path]) -> None:
        if tmp_path is None:
            return
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except OSError:
            pass


def resolve_media_dir(explicit: Optional[str], db_path: Optional[str]) -> Path:
    """优先级：显式参数 > AD_MEDIA_DIR > 数据库文件同级 media/。"""
    if explicit:
        return Path(explicit)
    env_dir = os.environ.get("AD_MEDIA_DIR")
    if env_dir:
        return Path(env_dir)
    if db_path and db_path != ":memory:":
        return Path(db_path).resolve().parent / "media"
    return Path("data/media")
