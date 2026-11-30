"""Task-owned package directories; packaging never replaces existing output.

Allocate selects a fresh path; owned_output holds its OS lock throughout packaging.
The durable receipt is also the only authority for automatic publication cleanup.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import shutil
import uuid

OWNER = ".package-owner.json"
LOCK = ".package.lock"
RUN = ".package-run.json"


def allocate(dist_root: Path, tag: str) -> Path:
    if not tag or Path(tag).name != tag or tag in (".", "..") or "\\" in tag or ":" in tag:
        raise ValueError("Invalid staging tag")
    run_id = uuid.uuid4().hex
    run = Path(dist_root).resolve() / ".staging" / run_id
    run.mkdir(parents=True, exist_ok=False)
    (run / RUN).write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    return run / tag


@contextmanager
def _directory_lock(path: Path):
    handle = (path / LOCK).open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, 2)
            if not handle.tell():
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(f"Another packaging task owns output directory: {path}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(f"Another packaging task owns output directory: {path}") from exc
        locked = True
        yield
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@contextmanager
def owned_output(out_dir: Path):
    requested = Path(out_dir).absolute()
    if requested.is_symlink():
        raise ValueError("Staging output must not be a symbolic link")
    path = requested.resolve()
    if any((parent / OWNER).exists() for parent in path.parents):
        raise RuntimeError("Output is nested inside another task's staging directory")
    path.mkdir(parents=True, exist_ok=True)
    if (path / LOCK).is_symlink() or any(p.name != LOCK for p in path.iterdir()):
        raise RuntimeError(f"Staging output must be a new or empty directory; choose another output: {path}")
    with _directory_lock(path):
        if any(p.name != LOCK for p in path.iterdir()):
            raise RuntimeError(f"Staging output must be a new or empty directory; choose another output: {path}")
        run_file = path.parent / RUN
        managed = False
        run_id = uuid.uuid4().hex
        if run_file.is_file() and not run_file.is_symlink():
            run = json.loads(run_file.read_text(encoding="utf-8"))
            if run.get("run_id") == path.parent.name and path.parent.parent.name == ".staging":
                run_id = run["run_id"]
                managed = True
        receipt = {"run_id": run_id, "out_dir": str(path), "managed": managed}
        with (path / OWNER).open("x", encoding="utf-8") as output:
            json.dump(receipt, output)
        print(f"Staging package ({run_id}): {path}")
        yield path
        # Both success and interruption retain the receipt and all original bytes.


def isolated_package(function):
    """Give every public packager the same empty-output and lifetime-lock contract."""
    signature = inspect.signature(function)
    @wraps(function)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        with owned_output(bound.arguments["out_dir"]) as path:
            bound.arguments["out_dir"] = path
            return function(*bound.args, **bound.kwargs)
    return wrapped


def ownership(out_dir: Path):
    path = Path(out_dir).resolve()
    marker = path / OWNER
    if not marker.is_file() or marker.is_symlink():
        return None
    value = json.loads(marker.read_text(encoding="utf-8"))
    if value.get("out_dir") != str(path) or not isinstance(value.get("run_id"), str):
        raise ValueError("Staging ownership receipt does not match output directory")
    return value


def cleanup(out_dir: Path, expected) -> bool:
    """Delete only a completed transaction's provably owned default directory."""
    path = Path(out_dir).absolute()
    if not expected or not expected.get("managed") or not path.exists():
        return False
    if path.is_symlink() or path.resolve() != path or ownership(path) != expected:
        raise ValueError("Staging ownership changed; package retained")
    run = path.parent
    if run.name != expected["run_id"] or run.parent.name != ".staging":
        raise ValueError("Managed staging path changed; package retained")
    if json.loads((run / RUN).read_text(encoding="utf-8")) != {"run_id": expected["run_id"]}:
        raise ValueError("Staging task identity changed; package retained")
    shutil.rmtree(path)
    return True
