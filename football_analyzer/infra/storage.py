"""跨进程文件锁与原子替换，避免缓存读到半文件或并发写丢失。"""
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def file_lock(path, *, timeout: float = 60.0, poll: float = 0.05,
              stale_seconds: float = 600.0):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout))
    handle = None
    while True:
        try:
            handle = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age >= stale_seconds:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待文件锁超时: {path}")
            time.sleep(poll)
    try:
        try:
            os.write(handle, f"pid={os.getpid()} time={time.time():.3f}".encode("ascii"))
        except OSError:
            pass
        yield path
    finally:
        try:
            os.close(handle)
        finally:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def atomic_write_text(path, text: str):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        raise


def atomic_write_json(path, payload, *, indent=None):
    import json

    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    if indent is not None:
        text += "\n"
    atomic_write_text(path, text)
