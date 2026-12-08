"""内容根的持久化写锁、原子文件及普通文件校验。"""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LockTimeout(TimeoutError):
    pass


class FileLock:
    """锁随 fd 关闭或进程退出释放；锁文件本身永不删除。"""

    def __init__(self, path: Path, *, timeout: float = 10.0):
        self.path = path
        self.timeout = timeout

    def __enter__(self):
        handle = self.path.open("a+b")
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                try:
                    if os.name == "nt":
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    if time.monotonic() >= deadline:
                        raise LockTimeout("内容根写锁等待超时，请刷新后重试") from None
                    time.sleep(0.05)
                else:
                    self.handle = handle
                    return self
        except BaseException:
            handle.close()
            raise

    def __exit__(self, exc_type, exc, tb):
        self.handle.close()


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_file(path: Path, content: bytes, *, mode=0o600) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            os.chmod(tmp, mode)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def plain_stat(path: Path, *, directory=False):
    info = path.lstat()
    good_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not good_type(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("路径不是允许的普通文件或目录")
    return info


def read_bounded(path: Path, limit: int) -> bytes:
    if plain_stat(path).st_size > limit:
        raise ValueError("文件超过大小限制")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("文件超过大小限制")
    return raw
