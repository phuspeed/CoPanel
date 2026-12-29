"""File Manager 1.0.22: recycle bin.

Everything runs on the real filesystem. Cross-filesystem cases use /dev/shm and
are skipped when it is not a different device. Tests that simulate something
(a mount point, a failing copy, a missing renameat2) say so in their name or
docstring.
"""
import asyncio
import errno
import json
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from modules.auth.router import get_current_user
from modules.file_manager import recycle
from modules.file_manager import router as fm

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX only")

ADMIN = {"id": 1, "username": "admin", "role": "superadmin"}


def _user(folder, uid=2, name="alice"):
    return {
        "id": uid,
        "username": name,
        "role": "user",
        "permitted_folders": [str(folder)],
        "permitted_modules": ["file_manager"],
    }


def _run(coro):
    return asyncio.run(coro)


def _trash(user, *paths):
    return _run(fm.trash_items(fm.DeleteMultipleRequest(paths=[str(p) for p in paths]), user=user))


def _list(user=ADMIN):
    return _run(fm.list_trash(user=user))["items"]


def _restore(user, *ids):
    return _run(fm.restore_trash(fm.TrashIdsRequest(ids=list(ids)), user=user))


def _purge(user, *ids):
    return _run(fm.delete_trash(fm.TrashIdsRequest(ids=list(ids)), user=user))


def _empty(user=ADMIN):
    return _run(fm.empty_trash(user=user))


def _delete_permanent(user, *paths):
    return _run(fm.delete_permanent_items(fm.DeleteMultipleRequest(paths=[str(p) for p in paths]), user=user))


def _status(exc_info):
    return exc_info.value.status_code


@pytest.fixture
def bin_path(tmp_path, monkeypatch):
    path = tmp_path / "state" / "recycle_bin"
    monkeypatch.setenv(recycle.BIN_DIR_ENV, str(path))
    return path


@pytest.fixture
def box(tmp_path, bin_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    return home, outside


def _set_deleted_at(bin_path, item_id, when):
    meta_file = bin_path / "items" / item_id / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["deleted_at"] = when
    meta_file.write_text(json.dumps(meta))


def _item_dirs(bin_path):
    items = bin_path / "items"
    return sorted(os.listdir(items)) if items.exists() else []


# --- move to bin and restore -----------------------------------------------

def test_trash_lists_original_path_and_time_then_restores(box, bin_path):
    home, _ = box
    target = home / "report.txt"
    target.write_text("hello")
    os.chmod(target, 0o640)
    os.utime(target, (1_600_000_000, 1_600_000_000))
    before = time.time()

    out = _trash(ADMIN, target)

    assert not target.exists()
    assert len(out["trashed"]) == 1 and out["failed"] == []
    (item,) = _list()
    assert item["original_path"] == str(target)
    assert item["name"] == "report.txt"
    assert item["size"] == 5 and item["is_dir"] is False
    assert before <= item["deleted_at"] <= time.time()
    assert item["expires_at"] == item["deleted_at"] + 30 * 86400

    done = _restore(ADMIN, item["id"])["restored"][0]
    assert done["path"] == str(target) and done["renamed"] is False
    assert str(home) in done["changed_dirs"]
    assert target.read_text() == "hello"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert target.stat().st_mtime == 1_600_000_000
    assert _list() == [] and _item_dirs(bin_path) == []


def test_bin_folders_are_private(box, bin_path):
    home, _ = box
    (home / "a").write_text("a")
    _trash(ADMIN, home / "a")
    (item_id,) = _item_dirs(bin_path)
    for folder in (bin_path, bin_path / "items", bin_path / "items" / item_id):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((bin_path / "items" / item_id / "meta.json").stat().st_mode) == 0o600


def test_loosened_bin_mode_is_tightened(box, bin_path):
    bin_path.mkdir(parents=True)
    os.chmod(bin_path, 0o777)
    _list()
    assert stat.S_IMODE(bin_path.stat().st_mode) == 0o700


def test_bin_that_is_a_symlink_is_refused(box, bin_path, tmp_path, monkeypatch):
    home, outside = box
    (home / "a").write_text("a")
    bin_path.parent.mkdir(parents=True)
    os.symlink(outside, bin_path)
    # bin_dir() resolves the configured path, so simulate a swap after that.
    monkeypatch.setattr(recycle, "bin_dir", lambda: str(bin_path))
    with pytest.raises(HTTPException) as exc:
        _trash(ADMIN, home / "a")
    assert _status(exc) == 500
    assert (home / "a").read_text() == "a"
    assert os.listdir(outside) == ["keep.txt"]


def test_directory_round_trip(box):
    home, _ = box
    (home / "site" / "css").mkdir(parents=True)
    (home / "site" / "css" / "a.css").write_text("body{}")
    (home / "site" / "empty").mkdir()
    _trash(ADMIN, home / "site")
    (item,) = _list()
    assert item["is_dir"] is True and item["size"] is None
    _restore(ADMIN, item["id"])
    assert (home / "site" / "css" / "a.css").read_text() == "body{}"
    assert (home / "site" / "empty").is_dir()


@pytest.mark.parametrize(
    "name,expected",
    [("a.txt", "a (1).txt"), (".env", ".env (1)"), ("Makefile", "Makefile (1)"), ("x.tar.gz", "x.tar (1).gz")],
)
def test_restore_never_overwrites_a_file(box, name, expected):
    home, _ = box
    (home / name).write_text("old")
    _trash(ADMIN, home / name)
    (home / name).write_text("new")
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    assert done["renamed"] is True and done["path"] == str(home / expected)
    assert (home / name).read_text() == "new"
    assert (home / expected).read_text() == "old"


def test_restore_conflict_on_folder_keeps_both(box):
    home, _ = box
    (home / "v1.0").mkdir()
    (home / "v1.0" / "f").write_text("old")
    _trash(ADMIN, home / "v1.0")
    (home / "v1.0").mkdir()  # an empty folder must not be silently replaced
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    assert done["path"] == str(home / "v1.0 (1)")
    assert os.listdir(home / "v1.0") == []
    assert (home / "v1.0 (1)" / "f").read_text() == "old"


def test_restore_name_taken_by_dangling_symlink(box):
    home, outside = box
    (home / "a").write_text("old")
    _trash(ADMIN, home / "a")
    os.symlink(outside / "nothing", home / "a")
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    assert done["path"] == str(home / "a (1)")
    assert os.path.islink(home / "a") and not (outside / "nothing").exists()


def test_restore_long_name_conflict_is_truncated(box):
    home, _ = box
    name = "n" * 251 + ".txt"
    (home / name).write_text("old")
    _trash(ADMIN, home / name)
    (home / name).write_text("new")
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    restored = Path(done["path"]).name
    assert restored.endswith(" (1).txt") and len(restored.encode()) <= 255


@pytest.mark.parametrize("use_renameat2", [True, False])
def test_rename_noreplace_with_and_without_renameat2(tmp_path, monkeypatch, use_renameat2):
    """``False`` simulates a kernel or filesystem without RENAME_NOREPLACE."""
    if not use_renameat2:
        monkeypatch.setattr(recycle, "_renameat2", None)
    for name in ("src_f", "dst_f"):
        (tmp_path / name).write_text(name)
    (tmp_path / "src_d").mkdir()
    (tmp_path / "dst_d").mkdir()
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        for src, dst in (("src_f", "dst_f"), ("src_d", "dst_d"), ("src_f", "dst_d")):
            with pytest.raises(FileExistsError):
                recycle._rename_noreplace(fd, src, fd, dst)
        assert (tmp_path / "dst_f").read_text() == "dst_f"
        recycle._rename_noreplace(fd, "src_f", fd, "new_f")
        recycle._rename_noreplace(fd, "src_d", fd, "new_d")
    finally:
        os.close(fd)
    assert sorted(os.listdir(tmp_path)) == ["dst_d", "dst_f", "new_d", "new_f"]


def test_restore_recreates_missing_parents(box):
    home, _ = box
    (home / "a" / "b").mkdir(parents=True)
    os.chmod(home / "a", 0o750)
    (home / "a" / "b" / "f").write_text("x")
    _trash(ADMIN, home / "a" / "b" / "f")
    shutil.rmtree(home / "a")
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    assert (home / "a" / "b" / "f").read_text() == "x"
    assert stat.S_IMODE((home / "a").stat().st_mode) == 0o750
    assert {str(home), str(home / "a"), str(home / "a" / "b")} <= set(done["changed_dirs"])


def test_restore_does_not_follow_a_parent_swapped_for_a_symlink(box):
    home, outside = box
    (home / "d").mkdir()
    (home / "d" / "f").write_text("x")
    _trash(ADMIN, home / "d" / "f")
    (home / "d").rmdir()
    os.symlink(outside, home / "d")
    item_id = _list()[0]["id"]
    with pytest.raises(HTTPException) as exc:
        _restore(ADMIN, item_id)
    assert _status(exc) == 403
    assert not (outside / "f").exists()
    assert [i["id"] for i in _list()] == [item_id]


def test_non_utf8_file_name(box):
    home, _ = box
    raw = os.path.join(os.fsencode(str(home)), b"bad\xff.txt")
    with open(raw, "wb") as fh:
        fh.write(b"x")
    _trash(ADMIN, os.fsdecode(raw))
    (item,) = _list()
    json.dumps(item, ensure_ascii=False).encode("utf-8")
    _restore(ADMIN, item["id"])
    assert os.path.exists(raw)


# --- symlinks ----------------------------------------------------------------

def test_trashing_a_symlink_moves_the_link_not_the_target(box):
    home, outside = box
    os.symlink(outside, home / "link")
    _trash(ADMIN, home / "link")
    assert not os.path.lexists(home / "link")
    assert (outside / "keep.txt").read_text() == "keep"
    (item,) = _list()
    assert item["is_symlink"] is True and item["is_dir"] is False
    _restore(ADMIN, item["id"])
    assert os.readlink(home / "link") == str(outside)


def test_purging_never_follows_symlinks(box):
    home, outside = box
    (home / "d").mkdir()
    os.symlink(outside, home / "d" / "to_dir")
    os.symlink(outside / "keep.txt", home / "d" / "to_file")
    _trash(ADMIN, home / "d")
    _empty()
    assert (outside / "keep.txt").read_text() == "keep"


def test_delete_permanent_removes_link_only(box):
    home, outside = box
    os.symlink(outside, home / "link")
    for user in (ADMIN, _user(home)):
        if not os.path.lexists(home / "link"):
            os.symlink(outside, home / "link")
        _delete_permanent(user, home / "link")
        assert not os.path.lexists(home / "link")
        assert (outside / "keep.txt").read_text() == "keep"
    assert _list() == []


def test_path_through_symlinked_parent_records_the_real_location(box):
    home, _ = box
    (home / "real").mkdir()
    (home / "real" / "f").write_text("x")
    os.symlink(home / "real", home / "alias")
    _trash(ADMIN, home / "alias" / "f")
    (item,) = _list()
    assert item["original_path"] == str(home / "real" / "f")
    done = _restore(ADMIN, item["id"])["restored"][0]
    assert str(home / "alias") in done["changed_dirs"]


# --- the bin protects itself -------------------------------------------------

@pytest.mark.parametrize("which", ["bin", "item", "parent", "grandparent", "root"])
def test_bin_cannot_be_trashed_or_deleted(box, bin_path, which):
    home, _ = box
    (home / "a").write_text("a")
    _trash(ADMIN, home / "a")
    target = {
        "bin": bin_path,
        "item": bin_path / "items" / _item_dirs(bin_path)[0],
        "parent": bin_path.parent,
        "grandparent": bin_path.parent.parent,
        "root": Path("/"),
    }[which]
    with pytest.raises(HTTPException) as exc:
        _trash(ADMIN, target)
    assert _status(exc) == 400
    if which != "item":  # an admin may still clean up inside the bin
        with pytest.raises(HTTPException):
            _delete_permanent(ADMIN, target)
    assert len(_list()) == 1


def test_bin_reached_through_a_symlinked_parent_cannot_be_trashed(box, bin_path):
    home, _ = box
    _list()
    os.symlink(bin_path.parent, home / "alias")
    with pytest.raises(HTTPException) as exc:
        _trash(ADMIN, home / "alias" / "recycle_bin")
    assert _status(exc) == 400
    assert bin_path.is_dir()


# --- restricted users ----------------------------------------------------------

def test_restricted_user_sees_and_restores_only_own_folders(tmp_path, box):
    home, outside = box
    other = tmp_path / "bob"
    other.mkdir()
    (home / "mine").write_text("m")
    (other / "theirs").write_text("t")
    alice, bob = _user(home), _user(other, 3, "bob")
    _trash(alice, home / "mine")
    _trash(bob, other / "theirs")

    assert [i["name"] for i in _list(alice)] == ["mine"]
    assert [i["name"] for i in _list(bob)] == ["theirs"]
    assert len(_list()) == 2

    theirs = _list(bob)[0]["id"]
    for action in (_restore, _purge):
        with pytest.raises(HTTPException) as exc:
            action(alice, theirs)
        assert _status(exc) == 404

    _empty(alice)
    assert [i["name"] for i in _list()] == ["theirs"]


def test_restricted_user_sees_items_an_admin_deleted_in_their_folder(box):
    home, _ = box
    (home / "a").write_text("a")
    _trash(ADMIN, home / "a")
    alice = _user(home)
    _restore(alice, _list(alice)[0]["id"])
    assert (home / "a").read_text() == "a"


def test_restricted_user_cannot_trash_outside_or_their_own_root(box):
    home, outside = box
    os.symlink(outside, home / "escape")
    alice = _user(home)
    for path in (outside / "keep.txt", home / "escape" / "keep.txt", home / ".." / "outside" / "keep.txt", home):
        for action in (_trash, _delete_permanent):
            with pytest.raises(HTTPException) as exc:
                action(alice, path)
            assert _status(exc) == 403, path
    assert (outside / "keep.txt").read_text() == "keep" and home.is_dir()


def test_restricted_user_loses_sight_of_item_when_folder_now_points_outside(box):
    home, outside = box
    (home / "d").mkdir()
    (home / "d" / "f").write_text("x")
    alice = _user(home)
    _trash(alice, home / "d" / "f")
    (home / "d").rmdir()
    os.symlink(outside, home / "d")
    assert _list(alice) == []
    assert len(_list()) == 1


def test_restricted_user_cannot_restore_setuid_files(box):
    home, _ = box
    (home / "d").mkdir()
    (home / "d" / "tool").write_text("#!/bin/sh\n")
    os.chmod(home / "d" / "tool", 0o4755)
    _trash(ADMIN, home / "d")
    alice = _user(home)
    item_id = _list(alice)[0]["id"]
    with pytest.raises(HTTPException) as exc:
        _restore(alice, item_id)
    assert _status(exc) == 403
    _restore(ADMIN, item_id)
    assert (home / "d" / "tool").stat().st_mode & stat.S_ISUID


def test_restricted_user_cannot_reach_bin_through_other_endpoints(tmp_path, box, bin_path):
    """Even when an assigned folder happens to contain the bin storage."""
    home, _ = box
    (home / "secret-name.txt").write_text("secret")
    _trash(ADMIN, home / "secret-name.txt")
    wide = _user(tmp_path)
    item = bin_path / "items" / _item_dirs(bin_path)[0]
    dest = tmp_path / "home"

    attempts = [
        fm.list_directory(path=str(bin_path), must_exist=False, user=wide),
        fm.read_file(path=str(item / "data"), user=wide),
        fm.download_file(path=str(item / "data"), user=wide),
        fm.delete_item(fm.DeleteRequest(path=str(item)), user=wide),
        fm.copy_items(fm.CopyRequest(source_paths=[str(bin_path.parent)], target_dir=str(dest)), user=wide),
        fm.move_multiple_items(
            fm.MoveMultipleRequest(source_paths=[str(bin_path.parent)], target_dir=str(dest)), user=wide
        ),
        fm.move_item(fm.MoveRequest(source_path=str(bin_path.parent), target_path=str(dest / "m")), user=wide),
        fm.rename_item(
            fm.RenameRequest(old_path=str(bin_path.parent), new_path=str(tmp_path / "renamed")), user=wide
        ),
        fm.zip_items(fm.ZipRequest(paths=[str(bin_path.parent)], archive_path=str(dest / "z.zip")), user=wide),
    ]
    for coro in attempts:
        with pytest.raises(HTTPException) as exc:
            _run(coro)
        assert exc.value.status_code == 403

    found = _run(
        fm.search_files(path=str(tmp_path), q="data", recursive=True, max_results=None, max_depth=None, user=wide)
    )
    assert found["results"] == []
    assert len(_list()) == 1


# --- retention ---------------------------------------------------------------

def test_items_older_than_30_days_are_purged_lazily(box, bin_path):
    home, outside = box
    (home / "old").mkdir()
    os.symlink(outside, home / "old" / "link")
    (home / "young").write_text("y")
    _trash(ADMIN, home / "old")
    _trash(ADMIN, home / "young")
    ids = {i["name"]: i["id"] for i in _list()}
    _set_deleted_at(bin_path, ids["old"], time.time() - 30 * 86400 - 60)
    _set_deleted_at(bin_path, ids["young"], time.time() - 30 * 86400 + 3600)

    assert [i["name"] for i in _list()] == ["young"]
    assert _item_dirs(bin_path) == [ids["young"]]
    assert (outside / "keep.txt").read_text() == "keep"


def test_trashing_also_purges_expired_items(box, bin_path):
    home, _ = box
    (home / "a").write_text("a")
    (home / "b").write_text("b")
    _trash(ADMIN, home / "a")
    old = _item_dirs(bin_path)[0]
    _set_deleted_at(bin_path, old, time.time() - 31 * 86400)
    _trash(ADMIN, home / "b")
    assert old not in _item_dirs(bin_path)


def test_leftovers_of_an_interrupted_move(box, bin_path):
    home, _ = box
    for name in ("half", "no_data", "bad_meta"):
        (home / name).write_text(name)
        _trash(ADMIN, home / name)
    ids = {i["name"]: i["id"] for i in _list()}
    items = bin_path / "items"
    half = json.loads((items / ids["half"] / "meta.json").read_text())
    half["state"] = "copying"
    (items / ids["half"] / "meta.json").write_text(json.dumps(half))
    (items / ids["no_data"] / "data").unlink()
    (items / ids["bad_meta"] / "meta.json").write_text("{broken")

    assert _list() == []
    assert len(_item_dirs(bin_path)) == 3  # too fresh to touch

    for item_id in ids.values():
        os.utime(items / item_id, (time.time() - 7200,) * 2)
    _list()
    # Data next to unreadable metadata is never thrown away.
    assert _item_dirs(bin_path) == [ids["bad_meta"]]


def test_item_in_use_is_not_purged_or_restored(box, bin_path):
    import fcntl

    home, _ = box
    (home / "a").write_text("a")
    _trash(ADMIN, home / "a")
    item_id = _list()[0]["id"]
    _set_deleted_at(bin_path, item_id, 0)
    fd = os.open(bin_path / "items" / item_id, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert recycle.purge_expired() == 0
        with pytest.raises(recycle.RecycleError) as exc:
            recycle.restore(item_id, lambda _m: True, unprivileged=False)
        assert exc.value.status == 409
    finally:
        os.close(fd)
    assert recycle.purge_expired() == 1


# --- API contract --------------------------------------------------------------

def test_legacy_delete_endpoints_stay_permanent(box, bin_path):
    home, _ = box
    (home / "a").write_text("a")
    (home / "b").mkdir()
    _run(fm.delete_item(fm.DeleteRequest(path=str(home / "a")), user=ADMIN))
    out = _run(fm.delete_multiple_items(fm.DeleteMultipleRequest(paths=[str(home / "b")]), user=ADMIN))
    assert out == {"status": "success", "message": "Items deleted successfully."}
    assert os.listdir(home) == []
    assert not bin_path.exists()


def test_batch_reports_partial_failure_and_skips_covered_children(box):
    home, _ = box
    (home / "d").mkdir()
    (home / "d" / "child").write_text("c")
    out = _trash(ADMIN, home / "d" / "child", home / "d", home / "missing", home / "d")
    assert [t["path"] for t in out["trashed"]] == [str(home / "d")]
    assert [f["status"] for f in out["failed"]] == [404]
    (item,) = _list()
    _restore(ADMIN, item["id"])
    assert (home / "d" / "child").read_text() == "c"


def test_batch_where_everything_fails_raises(box):
    with pytest.raises(HTTPException) as exc:
        _restore(ADMIN, "../../etc", "0" * 32)
    assert _status(exc) == 404


def test_http_routes(box):
    home, _ = box
    (home / "a").write_text("a")
    app = FastAPI()
    app.include_router(fm.router, prefix="/api/file_manager")
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    client = TestClient(app)

    res = client.post("/api/file_manager/trash", json={"paths": [str(home / "a")]})
    assert res.status_code == 200, res.text
    listing = client.get("/api/file_manager/trash").json()
    assert listing["retention_days"] == 30
    item_id = listing["items"][0]["id"]
    res = client.post("/api/file_manager/trash/restore", json={"ids": [item_id]})
    assert res.status_code == 200 and (home / "a").exists()
    client.post("/api/file_manager/trash", json={"paths": [str(home / "a")]})
    item_id = client.get("/api/file_manager/trash").json()["items"][0]["id"]
    assert client.post("/api/file_manager/trash/delete", json={"ids": [item_id]}).status_code == 200
    assert client.post("/api/file_manager/trash/empty").status_code == 200
    (home / "b").write_text("b")
    res = client.post("/api/file_manager/delete-permanent", json={"paths": [str(home / "b")]})
    assert res.status_code == 200 and not (home / "b").exists()


# --- mount points (simulated mount table) -----------------------------------

def test_folder_holding_a_mount_is_refused_simulated_mount_table(box, monkeypatch):
    home, _ = box
    (home / "d" / "mnt").mkdir(parents=True)
    monkeypatch.setattr(recycle, "_mount_points", lambda: ["/", str(home / "d" / "mnt")])
    for action in (_trash, _delete_permanent):
        with pytest.raises(HTTPException) as exc:
            action(ADMIN, home / "d")
        assert _status(exc) == 409
    assert (home / "d" / "mnt").is_dir()


def test_mountinfo_escapes_are_decoded(tmp_path, monkeypatch):
    table = tmp_path / "mountinfo"
    table.write_bytes(b"36 35 98:0 / /mnt/with\\040space rw,noatime master:1 - ext3 /dev/root rw\n")
    monkeypatch.setattr(recycle, "MOUNTINFO", str(table))
    assert recycle.has_mount("/mnt")
    assert recycle.has_mount("/mnt/with space")
    assert not recycle.has_mount("/mnt/with")


# --- cross filesystem (real: /dev/shm) ---------------------------------------

@pytest.fixture
def other_fs(tmp_path):
    shm = Path("/dev/shm")
    if not (shm.is_dir() and os.access(shm, os.W_OK)) or shm.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("/dev/shm is not a separate writable filesystem")
    folder = Path(tempfile.mkdtemp(prefix="copanel-recycle-", dir=shm))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def _make_tree(root, outside):
    (root / "sub").mkdir(parents=True)
    big = os.urandom(3 * 1024 * 1024 + 17)
    (root / "sub" / "big.bin").write_bytes(big)
    os.link(root / "sub" / "big.bin", root / "sub" / "hard.bin")
    os.symlink(outside, root / "link_dir")
    os.symlink("does-not-exist", root / "dangling")
    os.mkfifo(root / "pipe")
    (root / "script.sh").write_text("#!/bin/sh\n")
    os.chmod(root / "script.sh", 0o750)
    os.chmod(root / "sub", 0o2710)
    os.utime(root / "script.sh", (1_500_000_000, 1_500_000_000))
    os.utime(root / "sub", (1_500_000_001, 1_500_000_001))
    try:
        os.setxattr(root / "script.sh", "user.copanel", b"tag")
    except OSError:
        pass
    return big


def _assert_tree(root, outside, big):
    assert (root / "sub" / "big.bin").read_bytes() == big
    assert (root / "sub" / "big.bin").stat().st_ino == (root / "sub" / "hard.bin").stat().st_ino
    assert os.readlink(root / "link_dir") == str(outside)
    assert os.readlink(root / "dangling") == "does-not-exist"
    assert stat.S_ISFIFO((root / "pipe").lstat().st_mode)
    assert stat.S_IMODE((root / "script.sh").stat().st_mode) == 0o750
    assert stat.S_IMODE((root / "sub").stat().st_mode) == 0o2710
    assert (root / "script.sh").stat().st_mtime == 1_500_000_000
    assert (root / "sub").stat().st_mtime == 1_500_000_001


def test_cross_filesystem_tree_round_trip(box, other_fs, bin_path):
    _, outside = box
    tree = other_fs / "tree"
    big = _make_tree(tree, outside)
    had_xattr = "user.copanel" in os.listxattr(tree / "script.sh")

    out = _trash(ADMIN, tree)

    assert out["trashed"][0]["partial"] is False
    assert not tree.exists()
    data = bin_path / "items" / _item_dirs(bin_path)[0] / "data"
    assert data.stat().st_dev != other_fs.stat().st_dev
    _assert_tree(data, outside, big)
    assert (outside / "keep.txt").read_text() == "keep"

    _restore(ADMIN, _list()[0]["id"])
    _assert_tree(tree, outside, big)
    if had_xattr:
        assert os.getxattr(tree / "script.sh", "user.copanel") == b"tag"
    assert os.listdir(other_fs) == ["tree"]  # no temporary copy left
    assert _item_dirs(bin_path) == []


def test_cross_filesystem_restore_keeps_both_on_conflict(box, other_fs):
    (other_fs / "a.txt").write_text("old")
    _trash(ADMIN, other_fs / "a.txt")
    (other_fs / "a.txt").write_text("new")
    done = _restore(ADMIN, _list()[0]["id"])["restored"][0]
    assert done["path"] == str(other_fs / "a (1).txt")
    assert (other_fs / "a.txt").read_text() == "new"
    assert (other_fs / "a (1).txt").read_text() == "old"
    assert sorted(os.listdir(other_fs)) == ["a (1).txt", "a.txt"]


def test_cross_filesystem_restricted_round_trip(box, other_fs):
    (other_fs / "d").mkdir()
    (other_fs / "d" / "f").write_text("x")
    alice = _user(other_fs)
    _trash(alice, other_fs / "d")
    assert not (other_fs / "d").exists()
    _restore(alice, _list(alice)[0]["id"])
    assert (other_fs / "d" / "f").read_text() == "x"


def test_cross_filesystem_failed_copy_keeps_source_simulated_error(box, other_fs, bin_path, monkeypatch):
    tree = other_fs / "tree"
    tree.mkdir()
    (tree / "a").write_text("a")
    (tree / "b").write_text("b")
    real = recycle._Copier._file
    calls = []

    def fail_second(self, *args):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(self, *args)

    monkeypatch.setattr(recycle._Copier, "_file", fail_second)
    with pytest.raises(HTTPException):
        _trash(ADMIN, tree)
    assert sorted(os.listdir(tree)) == ["a", "b"]
    assert _item_dirs(bin_path) == []


def test_cross_filesystem_without_enough_space_keeps_source(box, other_fs, bin_path, monkeypatch):
    monkeypatch.setattr(recycle, "SPACE_RESERVE_BYTES", 1 << 62)
    (other_fs / "a").write_text("a")
    with pytest.raises(HTTPException) as exc:
        _trash(ADMIN, other_fs / "a")
    assert _status(exc) == 507
    assert (other_fs / "a").read_text() == "a"
    assert _item_dirs(bin_path) == []


def test_cross_filesystem_failed_restore_keeps_bin_item_simulated_error(box, other_fs, monkeypatch):
    (other_fs / "d").mkdir()
    (other_fs / "d" / "a").write_text("a")
    _trash(ADMIN, other_fs / "d")

    def boom(self, *args):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(recycle._Copier, "_file", boom)
    item_id = _list()[0]["id"]
    with pytest.raises(HTTPException):
        _restore(ADMIN, item_id)
    assert os.listdir(other_fs) == []
    monkeypatch.undo()
    monkeypatch.setenv(recycle.BIN_DIR_ENV, str(box[0].parent / "state" / "recycle_bin"))
    assert [i["id"] for i in _list()] == [item_id]


def test_cross_filesystem_changes_made_during_the_move_are_kept(box, other_fs, monkeypatch):
    """A writer touching the source mid-move is simulated right before removal."""
    tree = other_fs / "logs"
    tree.mkdir()
    (tree / "old.log").write_text("old")
    (tree / "live.log").write_text("live")
    real = recycle._remove

    def writer_then_remove(pfd, name, dev, manifest=None, rel=""):
        if manifest is not None and rel == "":
            (tree / "new.log").write_text("new")
            with open(tree / "live.log", "a") as fh:
                fh.write(" more")
        return real(pfd, name, dev, manifest, rel)

    monkeypatch.setattr(recycle, "_remove", writer_then_remove)
    out = _trash(ADMIN, tree)
    assert out["trashed"][0]["partial"] is True
    assert sorted(os.listdir(tree)) == ["live.log", "new.log"]
    assert (tree / "live.log").read_text() == "live more"
    assert len(_list()) == 1
