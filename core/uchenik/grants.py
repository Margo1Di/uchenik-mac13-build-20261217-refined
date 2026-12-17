"""Папка попадает в ядро только после системного диалога.

Произвольный путь из страницы или из MCP не принимается.
Диалог передаёт отдельный секрет, которого нет у страницы и у модели.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from uchenik.learn import import_directory
from uchenik.store import connect, now


def grant_path(raw_path: str) -> dict:
    path = Path(raw_path).expanduser()
    if path.is_symlink() or not path.is_dir():
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    try:
        resolved = path.resolve()
    except OSError:
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    if resolved.is_symlink() or not resolved.is_dir():
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    grant_id = str(uuid.uuid4())
    db = connect()
    try:
        db.execute(
            "INSERT INTO path_grants(id, path, created_utc) VALUES (?,?,?)",
            (grant_id, str(resolved), now()),
        )
        db.commit()
    finally:
        db.close()
    return {"status": "completed", "grant": grant_id, "summary": "Папка выбрана."}


def import_grant(db, grant_id: str) -> dict:
    if not grant_id or "/" in grant_id or "\\" in grant_id:
        return {"task_id": None, "status": "failed", "summary": "Эта папка не выбрана в окне Ученика.", "saved": 0, "skipped": []}
    row = db.execute("SELECT path FROM path_grants WHERE id=?", (grant_id,)).fetchone()
    if row is None:
        return {"task_id": None, "status": "failed", "summary": "Эта папка не выбрана в окне Ученика.", "saved": 0, "skipped": []}
    return import_directory(db, row["path"])


# Только доверенный обработчик системного выбора файла вправе вызывать выдачу.
# HTTP/MCP не должны принимать raw_path или вызывать её от имени страницы.
# В отличие от папок, файловая capability одноразовая и живёт только в процессе.
import os
import secrets
import stat
import threading
import time
from dataclasses import dataclass

from uchenik.paths import data_dir

_VIDEO_GRANTS = {}
_VIDEO_GRANTS_LOCK = threading.Lock()
_VIDEO_GRANT_TTL = 900


@dataclass(frozen=True)
class _VideoGrant:
    path: Path
    identity: tuple
    home: str
    expires: float


def _video_identity(info):
    # Python 3.12 Windows: fstat.st_ctime — mtime, stat.st_ctime — creation.
    # birthtime_ns согласован для обоих; на POSIX используем change time.
    changed = getattr(info, 'st_birthtime_ns', info.st_ctime_ns) if os.name == 'nt' else info.st_ctime_ns
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed)


def _video_no_links(path: Path):
    """Не resolve(): иначе потеряется след junction/reparse у предка."""
    if not path.is_absolute() or '..' in path.parts or str(path).startswith(('\\\\', '//')):
        raise ValueError('VIDEO_PATH_FORBIDDEN')
    if os.name == 'nt':
        if any(':' in part for part in path.parts[1:]):
            raise ValueError('VIDEO_PATH_FORBIDDEN')  # ADS / device namespace.
        import ctypes
        drive_type = ctypes.WinDLL('kernel32', use_last_error=True).GetDriveTypeW
        drive_type.argtypes = [ctypes.c_wchar_p]
        drive_type.restype = ctypes.c_uint32
        if drive_type(path.anchor) not in {2, 3, 5, 6}:
            raise ValueError('VIDEO_PATH_FORBIDDEN')  # В том числе mapped SMB drive.
    for node in (*reversed(path.parents), path):
        info = node.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('VIDEO_REPARSE_FORBIDDEN')


def _open_video_file(path: Path):
    """На Windows handle запрещает запись/замену до закрытия; без follow reparse."""
    _video_no_links(path)
    if os.name == 'nt':
        import ctypes
        import msvcrt
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        api.CreateFileW.restype = ctypes.c_void_p
        api.CloseHandle.argtypes = [ctypes.c_void_p]
        # GENERIC_READ, FILE_SHARE_READ (не WRITE/DELETE), OPEN_EXISTING,
        # FILE_FLAG_OPEN_REPARSE_POINT. Проверяем fstat и путь до/после открытия.
        handle = api.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError('VIDEO_OPEN_FAILED')
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            api.CloseHandle(handle)
            raise
    else:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        _video_no_links(path)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('VIDEO_NOT_REGULAR')
        if _video_identity(info) != _video_identity(path.stat()):
            raise ValueError('VIDEO_SOURCE_CHANGED')
        return os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise


def grant_video_file(raw_path: str) -> dict:
    """Native picker secret only; результат не содержит путь и не означает обучение."""
    try:
        path = Path(raw_path)
        with _open_video_file(path) as handle:
            info = os.fstat(handle.fileno())
            if info.st_size <= 0:
                raise ValueError('VIDEO_SIZE_LIMIT')
        token = secrets.token_urlsafe(32)
        home = str(data_dir())
        with _VIDEO_GRANTS_LOCK:
            expired = [key for key, value in _VIDEO_GRANTS.items() if value.expires <= time.monotonic()]
            for key in expired:
                _VIDEO_GRANTS.pop(key, None)
            if len(_VIDEO_GRANTS) >= 64:
                raise ValueError('VIDEO_GRANTS_FULL')
            _VIDEO_GRANTS[token] = _VideoGrant(path, _video_identity(info), home,
                                              time.monotonic() + _VIDEO_GRANT_TTL)
        return {'status': 'selected', 'grant': token,
                'title': ''.join(c for c in path.name if c.isprintable())[:200] or 'Видео',
                'bytes': info.st_size, 'learned': False, 'model_called': False}
    except (OSError, ValueError, TypeError):
        return {'status': 'error', 'error': 'VIDEO_SELECTION_FAILED', 'learned': False, 'model_called': False}


def _take_video_grant(token: str):
    if not isinstance(token, str) or len(token) != 43:
        raise ValueError('VIDEO_GRANT_REQUIRED')
    with _VIDEO_GRANTS_LOCK:
        grant = _VIDEO_GRANTS.pop(token, None)
    if grant is None or grant.expires <= time.monotonic() or grant.home != str(data_dir()):
        raise ValueError('VIDEO_GRANT_REQUIRED')
    return grant
