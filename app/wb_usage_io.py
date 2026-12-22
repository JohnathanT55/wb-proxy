# -*- coding: utf-8 -*-
"""wb_usage_io.py —— 把一行 JSONL 原子地追加进账本，并与轮转逻辑共享文件锁。

1. **单次 `os.write`**：整行先编码成 bytes，再一次系统调用写完，不给交叉留缝隙；
2. **`O_APPEND`**：由内核把写入位置定在末尾；
3. **跨进程文件锁**：通过独立的 `.lock` 文件协调（Windows 使用 `msvcrt.locking`，
   POSIX 使用 `fcntl.flock`），保证 `append_line()` 与 `wb_usage_gov.rotate_usage_log()`
   绝不会在切分/替换文件时发生竞争或丢行；
4. **按路径分片的进程内可重入线程锁**：同进程多线程先串起来，减少跨进程争抢，
   且支持重入（如外层持锁后再调内部写入）。
"""
import contextlib
import os
import threading
import time

_LOCK_SUFFIX = ".lock"
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS = {}

try:                                                    # Windows
    import msvcrt

    def _lock(lock_fd):
        while True:
            try:
                os.lseek(lock_fd, 0, os.SEEK_SET)
                msvcrt.locking(lock_fd, msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(0.005)
                continue

    def _unlock(lock_fd):
        try:
            os.lseek(lock_fd, 0, os.SEEK_SET)
            msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass

except ImportError:                                     # POSIX
    import fcntl

    def _lock(lock_fd):
        fcntl.flock(lock_fd, fcntl.LOCK_EX)

    def _unlock(lock_fd):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _thread_lock_for(path):
    norm = os.path.normcase(os.path.abspath(str(path)))
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[norm] = lock
        return lock


@contextlib.contextmanager
def usage_lock(path):
    """Acquire both the in-process RLock and cross-process `.lock` file lock for `path`."""
    abs_path = os.path.abspath(str(path))
    directory = os.path.dirname(abs_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tlock = _thread_lock_for(abs_path)
    with tlock:
        lock_fd = os.open(abs_path + _LOCK_SUFFIX, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            _lock(lock_fd)
            try:
                yield
            finally:
                _unlock(lock_fd)
        finally:
            os.close(lock_fd)


def with_usage_lock(path, fn, *args, **kwargs):
    """Run `fn(*args, **kwargs)` while holding `usage_lock(path)`."""
    with usage_lock(path):
        return fn(*args, **kwargs)


def append_line(path, text, error_hook=None):
    """把 `text`（一行，不含换行）原子地追加到 `path`，返回写入字节数。

    失败时调 `error_hook(message)` 而不是抛出：账本写不进去不该让请求失败
    （调用方原本也是 try/except 包着的），但必须留痕。
    """
    payload = (text.rstrip("\n") + "\n").encode("utf-8")
    try:
        with usage_lock(path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                written = 0
                while written < len(payload):
                    written += os.write(fd, payload[written:])
            finally:
                os.close(fd)
    except Exception as exc:                            # noqa: BLE001
        if error_hook is not None:
            error_hook(str(exc))
        return 0
    return len(payload)
