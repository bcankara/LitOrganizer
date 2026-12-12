"""
Collision-safe file move/copy helpers.

All destination names are chosen under a process-wide lock and reserved in
memory, and files are published without ever overwriting an existing file
(os.link / rename-if-not-exists), so concurrent workers cannot clobber each
other's output.
"""

import os
import shutil
import threading
import logging
from pathlib import Path
from typing import Set

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_reserved: Set[str] = set()

_MAX_PUBLISH_ATTEMPTS = 100


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _unique_path_locked(directory: Path, filename: str) -> Path:
    """Pick a free, unreserved path. Caller must hold _lock."""
    directory = Path(directory)
    candidate = directory / filename
    stem, suffix = Path(filename).stem, Path(filename).suffix
    counter = 0
    while os.path.lexists(candidate) or _key(candidate) in _reserved:
        counter += 1
        candidate = directory / f"{stem}_{counter}{suffix}"
    return candidate


def unique_path(directory: Path, filename: str) -> Path:
    """Return directory/filename or the first free '<stem>_N<suffix>' variant."""
    with _lock:
        return _unique_path_locked(directory, filename)


def _reserve_unique(directory: Path, filename: str) -> Path:
    with _lock:
        dst = _unique_path_locked(directory, filename)
        _reserved.add(_key(dst))
        return dst


def _release(dst: Path) -> None:
    with _lock:
        _reserved.discard(_key(dst))


def _link_noclobber(src: Path, dst: Path) -> bool:
    """Atomically create dst as a hard link of src. Returns False if links are
    unsupported. Raises FileExistsError if dst exists."""
    if not hasattr(os, "link"):
        return False
    try:
        os.link(src, dst)
        return True
    except FileExistsError:
        raise
    except OSError:
        return False


def _publish_temp(tmp: Path, dst: Path) -> None:
    """Move tmp to dst without clobbering. Raises FileExistsError if dst exists."""
    if _link_noclobber(tmp, dst):
        os.unlink(tmp)
        return
    if os.path.lexists(dst):
        raise FileExistsError(str(dst))
    # On Windows os.rename raises if dst exists; on POSIX only our reservation
    # protects against a concurrent creator (checked just above).
    os.rename(tmp, dst)


def _copy_to_temp(src: Path, dst: Path) -> Path:
    tmp = dst.parent / ("." + dst.name + ".partial")
    try:
        shutil.copy2(src, tmp)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return tmp


def _copy_noclobber(src: Path, directory: Path, filename: str) -> Path:
    """Copy src into directory, picking a unique name. Returns final path."""
    last_exc = None
    for _ in range(_MAX_PUBLISH_ATTEMPTS):
        dst = _reserve_unique(directory, filename)
        tmp = None
        try:
            tmp = _copy_to_temp(src, dst)
            try:
                _publish_temp(tmp, dst)
                tmp = None
                return dst
            except FileExistsError as e:
                # Someone outside our lock created it; try the next name.
                last_exc = e
                continue
            finally:
                if tmp is not None:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        finally:
            _release(dst)
    raise last_exc or FileExistsError(filename)


def safe_copy(src: Path, directory: Path, filename: str) -> Path:
    """Copy src to a unique name in directory without overwriting anything."""
    src = Path(src)
    directory = Path(directory)
    return _copy_noclobber(src, directory, filename)


def safe_move(src: Path, directory: Path, filename: str) -> Path:
    """Move src into directory under a unique name, never overwriting.

    src is deleted only after the destination is fully in place. On failure
    src is left untouched and the exception is raised.
    """
    src = Path(src)
    directory = Path(directory)
    last_exc = None
    for _ in range(_MAX_PUBLISH_ATTEMPTS):
        dst = _reserve_unique(directory, filename)
        try:
            # Fast path: same filesystem hard link (atomic, no-clobber).
            try:
                linked = _link_noclobber(src, dst)
            except FileExistsError as e:
                last_exc = e
                continue
            if linked:
                try:
                    os.unlink(src)
                except OSError:
                    try:
                        os.unlink(dst)
                    except OSError:
                        pass
                    raise
                return dst

            # Fallback: copy to temp in destination dir, publish, then delete src.
            tmp = None
            try:
                tmp = _copy_to_temp(src, dst)
                _publish_temp(tmp, dst)
                tmp = None
            except FileExistsError as e:
                last_exc = e
                continue
            finally:
                if tmp is not None:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
            try:
                os.unlink(src)
            except OSError:
                try:
                    os.unlink(dst)
                except OSError:
                    pass
                raise
            return dst
        finally:
            _release(dst)
    raise last_exc or FileExistsError(filename)
