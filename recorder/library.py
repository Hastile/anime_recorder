"""OBS 출력 폴더의 녹화 파일. 호출자는 Recorder의 녹화 전환 잠금을 공유한다."""
from __future__ import annotations

import math
import os
import re
import secrets
import subprocess
import time
from functools import lru_cache
from pathlib import Path, PureWindowsPath

VIDEO_EXT = {".mkv", ".mp4", ".mov", ".flv", ".ts", ".m4v", ".webm"}
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]) *(?:\.|$)", re.I)


class RecorderError(RuntimeError):
    pass


class RecordingBusy(RecorderError):
    """OBS가 아직 파일을 닫는 중이거나 녹화 상태가 불명확함."""


def safe_filename(title: str, limit: int = 120) -> str:
    name = _BAD_CHARS.sub("_", title).strip()[:limit].rstrip(". ") or "녹화"
    return "_" + name if _RESERVED.match(name) else name


@lru_cache(maxsize=512)
def _duration(path: Path, modified: int, size: int) -> float | None:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        value = float(proc.stdout)
        return value if math.isfinite(value) and value >= 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _parts(value: str, *, folder=False):
    parts = value.replace("\\", "/").split("/")
    if PureWindowsPath(value).anchor or any(
        not p or p.rstrip(" .") != p or p in (".", "..") or
        (not folder and (_BAD_CHARS.search(p) or _RESERVED.match(p))) for p in parts
    ):
        raise ValueError("녹화 폴더 안의 상대 경로만 허용됩니다")
    return [safe_filename(p) for p in parts] if folder else parts


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or resolved != path or path.is_symlink():
        raise PermissionError("녹화 폴더 외부 또는 링크 경로입니다")
    return resolved


class Library:
    def __init__(self, recorder):
        self.rec = recorder
        self.tickets = {}

    def root(self) -> Path:
        directory = self.rec.cfg.recording.recordings_dir or self.rec.obs.record_directory()
        if not directory or not Path(directory).is_dir():
            raise RecorderError("OBS 녹화 폴더를 확인하세요")
        return Path(directory).resolve()

    def writable(self):
        st = self.rec.obs.status()
        if self.rec.starting or self.rec.active_id or not st.connected or st.recording:
            raise RecordingBusy("녹화 중이거나 OBS 상태를 확인할 수 없어 파일 변경을 잠갔습니다")

    @staticmethod
    def source(root, value):
        path = _inside(root, root.joinpath(*_parts(value)))
        if path.suffix.lower() not in VIDEO_EXT or not path.is_file():
            raise KeyError(value)
        return path

    def list(self):
        root = self.root()
        sessions = {Path(s.output_path): s for s in self.rec.sessions.list(None) if s.output_path}
        files = []
        for directory, dirs, names in os.walk(root):
            base = Path(directory)
            dirs[:] = [d for d in dirs if (base / d).resolve() == base / d and not (base / d).is_symlink()]
            for name in names:
                path = base / name
                if path.suffix.lower() not in VIDEO_EXT:
                    continue
                try:
                    _inside(root, path)
                    if not path.is_file():
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                session = sessions.get(path)
                files.append(dict(path=path.relative_to(root).as_posix(), size=stat.st_size,
                                  modified=stat.st_mtime, source=session.source if session else None,
                                  duration=session.duration if session else None))
        return sorted(files, key=lambda f: f["modified"], reverse=True)

    def duration(self, value):
        path = self.source(self.root(), value)
        stat = path.stat()
        return _duration(path, stat.st_mtime_ns, stat.st_size)

    def _sync(self, src, dst, title=None):
        for session in self.rec.sessions.list(None):
            if session.output_path and Path(session.output_path) == src:
                session.output_path = str(dst) if dst else None
                if title:
                    session.title = title
                self.rec.sessions.save(session)

    def move(self, value, title=None, folder=None):
        with self.rec._lock:
            self.writable()
            root = self.root()
            src = self.source(root, value)
            if title is not None and not title.strip():
                raise ValueError("이름을 입력하세요")
            base = safe_filename(title) if title else src.stem
            target = src.parent
            if folder is not None:
                target = root
                for part in _parts(folder, folder=True) if folder else []:
                    target = _inside(root, target / part)
                    target.mkdir(exist_ok=True)
            dst = _inside(root, target / (base + src.suffix))
            n = 2
            while dst != src and dst.exists():
                dst = _inside(root, target / f"{base} ({n}){src.suffix}")
                n += 1
            if src != dst:
                src.rename(dst)
            self._sync(src, dst, title)
            return dst.relative_to(root).as_posix()

    def delete(self, value, ticket=None):
        with self.rec._lock:
            self.writable()
            root = self.root()
            path = self.source(root, value)
            stat = path.stat()
            key = (path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            now = time.monotonic()
            self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
            if ticket is None:
                if len(self.tickets) >= 64:
                    self.tickets.pop(next(iter(self.tickets)))
                code = secrets.token_urlsafe(24)
                self.tickets[code] = (now + 45, key)
                return {"ticket": code, "path": value}
            if self.tickets.pop(ticket, (0, None))[1] != key:
                raise RecorderError("삭제 확인이 만료되었거나 파일이 바뀌었습니다")
            path.unlink()
            self._sync(path, None)
            return {"deleted": True}
