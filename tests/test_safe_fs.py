import os
import pytest
import threading

from litorganizer.utils import safe_fs
from litorganizer.utils.safe_fs import unique_path, safe_move, safe_copy


def test_unique_path_suffixing(tmp_path):
    assert unique_path(tmp_path, "a.pdf") == tmp_path / "a.pdf"
    (tmp_path / "a.pdf").write_bytes(b"x")
    assert unique_path(tmp_path, "a.pdf") == tmp_path / "a_1.pdf"
    (tmp_path / "a_1.pdf").write_bytes(b"x")
    assert unique_path(tmp_path, "a.pdf") == tmp_path / "a_2.pdf"


def test_safe_move_never_overwrites(tmp_path):
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    (dst_dir / "a.pdf").write_bytes(b"old")
    src = tmp_path / "src.pdf"
    src.write_bytes(b"new")
    out = safe_move(src, dst_dir, "a.pdf")
    assert out == dst_dir / "a_1.pdf"
    assert (dst_dir / "a.pdf").read_bytes() == b"old"
    assert out.read_bytes() == b"new"
    assert not src.exists()
    assert not list(dst_dir.glob(".*partial"))


def test_safe_move_cross_device_fallback(tmp_path, monkeypatch):
    def no_link(*a, **k):
        raise OSError(18, "cross-device")
    monkeypatch.setattr(safe_fs.os, "link", no_link)
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    (dst_dir / "a.pdf").write_bytes(b"old")
    src = tmp_path / "src.pdf"
    src.write_bytes(b"new")
    out = safe_move(src, dst_dir, "a.pdf")
    assert out.name == "a_1.pdf"
    assert (dst_dir / "a.pdf").read_bytes() == b"old"
    assert out.read_bytes() == b"new"
    assert not src.exists()
    assert not list(dst_dir.glob(".*partial"))


def test_safe_move_failure_keeps_source(tmp_path, monkeypatch):
    src = tmp_path / "src.pdf"
    src.write_bytes(b"data")
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()

    def no_link(*a, **k):
        raise OSError(18, "cross-device")

    def bad_copy(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(safe_fs.os, "link", no_link)
    monkeypatch.setattr(safe_fs.shutil, "copy2", bad_copy)
    try:
        safe_move(src, dst_dir, "a.pdf")
        assert False, "expected OSError"
    except OSError:
        pass
    assert src.read_bytes() == b"data"
    assert not list(dst_dir.iterdir())


def test_safe_move_threads_same_target(tmp_path):
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    n = 8
    srcs = []
    for i in range(n):
        p = tmp_path / f"s{i}.pdf"
        p.write_bytes(f"content-{i}".encode())
        srcs.append(p)
    barrier = threading.Barrier(n)
    results = []

    def work(p):
        barrier.wait()
        results.append(safe_move(p, dst_dir, "same.pdf"))

    threads = [threading.Thread(target=work, args=(p,)) for p in srcs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(results)) == n
    contents = sorted(p.read_bytes() for p in dst_dir.iterdir())
    assert contents == sorted(f"content-{i}".encode() for i in range(n))


def test_safe_copy_no_overwrite(tmp_path):
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    (dst_dir / "a.pdf").write_bytes(b"old")
    src = tmp_path / "src.pdf"
    src.write_bytes(b"new")
    out = safe_copy(src, dst_dir, "a.pdf")
    assert out.name == "a_1.pdf"
    assert (dst_dir / "a.pdf").read_bytes() == b"old"
    assert out.read_bytes() == b"new"
    assert src.exists()
    assert not list(dst_dir.glob(".*partial"))


def test_unique_path_dangling_symlink(tmp_path):
    link = tmp_path / "a.pdf"
    try:
        os.symlink(tmp_path / "missing-target", link)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlinks not available")
    assert unique_path(tmp_path, "a.pdf").name == "a_1.pdf"


def test_safe_move_threads_same_target_no_link(tmp_path, monkeypatch):
    def no_link(*a, **k):
        raise OSError("links unsupported")
    monkeypatch.setattr(safe_fs.os, "link", no_link)
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    n = 8
    srcs = []
    for i in range(n):
        p = tmp_path / f"s{i}.pdf"
        p.write_bytes(f"content-{i}".encode())
        srcs.append(p)
    barrier = threading.Barrier(n)
    results = []

    def work(p):
        barrier.wait()
        results.append(safe_move(p, dst_dir, "same.pdf"))

    threads = [threading.Thread(target=work, args=(p,)) for p in srcs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == n
    assert len(set(results)) == n
    contents = sorted(p.read_bytes() for p in dst_dir.iterdir())
    assert contents == sorted(f"content-{i}".encode() for i in range(n))
