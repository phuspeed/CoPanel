"""File Manager recursive search: GET /api/file_manager/search."""
import asyncio
import os
import time

import pytest
from fastapi import HTTPException

from modules.file_manager import router as fm
from modules.file_manager.router import search_files

ADMIN = {"id": 1, "username": "admin", "role": "superadmin"}


def _user(folder):
    return {"id": 2, "username": "alice", "role": "user", "permitted_folders": [str(folder)]}


def _search(path, q, user=ADMIN, **kw):
    params = dict(path=path, q=q, recursive=True, max_results=None, max_depth=None, user=user)
    params.update(kw)
    return asyncio.run(search_files(**params))


def _tree(root):
    (root / "Docs").mkdir()
    (root / "Docs" / "Notes").mkdir()
    (root / "Docs" / "Notes" / "deep").mkdir()
    (root / "Docs" / "Report.TXT").write_text("x")
    (root / "Docs" / "Notes" / "report-final.md").write_text("y")
    (root / "Docs" / "Notes" / "deep" / "REPORT.log").write_text("z")
    (root / "other.txt").write_text("o")
    (root / "image.png").write_text("p")


def test_finds_nested_case_insensitive(tmp_path):
    _tree(tmp_path)
    out = _search(str(tmp_path), "report")
    rels = sorted(r["relative_path"] for r in out["results"])
    assert rels == ["Docs/Notes/deep/REPORT.log", "Docs/Notes/report-final.md", "Docs/Report.TXT"]
    assert out["truncated"] is False
    hit = next(r for r in out["results"] if r["name"] == "Report.TXT")
    assert hit["parent_dir"] == str(tmp_path / "Docs")
    assert hit["is_dir"] is False
    assert hit["size"] == 1
    assert "permissions" in hit and "mtime" in hit


def test_finds_nested_directories(tmp_path):
    _tree(tmp_path)
    out = _search(str(tmp_path), "NOTES")
    assert [r["relative_path"] for r in out["results"]] == ["Docs/Notes"]
    assert out["results"][0]["is_dir"] is True


def test_glob_query(tmp_path):
    _tree(tmp_path)
    out = _search(str(tmp_path), "*.TXT")
    assert sorted(r["name"] for r in out["results"]) == ["Report.TXT", "other.txt"]


def test_max_depth_truncates(tmp_path):
    _tree(tmp_path)
    # depth 1 = only entries directly inside the root
    out = _search(str(tmp_path), "report", max_depth=1)
    assert out["results"] == []
    assert out["truncated"] is True
    out = _search(str(tmp_path), "report", max_depth=2)
    assert [r["relative_path"] for r in out["results"]] == ["Docs/Report.TXT"]
    assert out["truncated"] is True
    out = _search(str(tmp_path), "report", max_depth=4)
    assert len(out["results"]) == 3
    assert out["truncated"] is False


def test_max_depth_is_capped(tmp_path):
    _tree(tmp_path)
    out = _search(str(tmp_path), "report", max_depth=999)
    assert out["max_depth"] == fm.SEARCH_MAX_DEPTH_CAP


def test_max_results_truncates(tmp_path):
    for i in range(10):
        d = tmp_path / f"d{i}"
        d.mkdir()
        (d / f"match-{i}.txt").write_text("x")
    out = _search(str(tmp_path), "match", max_results=4)
    assert len(out["results"]) == 4
    assert out["truncated"] is True
    out = _search(str(tmp_path), "match", max_results=10)
    assert len(out["results"]) == 10
    assert out["truncated"] is False
    out = _search(str(tmp_path), "match", max_results=99999)
    assert out["max_results"] == fm.SEARCH_MAX_RESULTS_CAP


def test_time_budget_truncates(tmp_path, monkeypatch):
    _tree(tmp_path)
    monkeypatch.setattr(fm, "SEARCH_TIME_BUDGET_SEC", -1.0)
    out = _search(str(tmp_path), "report")
    assert out["truncated"] is True


def test_does_not_follow_symlink_cycles(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "needle.txt").write_text("x")
    os.symlink(root, root / "sub" / "loop")
    os.symlink(root / "sub", root / "sub" / "self")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "needle-outside.txt").write_text("x")
    os.symlink(outside, root / "to-outside")
    started = time.monotonic()
    out = _search(str(root), "needle", max_depth=15)
    assert time.monotonic() - started < 5
    names = sorted(r["name"] for r in out["results"])
    assert "needle.txt" in names
    assert "needle-outside.txt" not in names
    # the symlink itself can match by name but is not descended
    out2 = _search(str(root), "loop")
    assert [r["name"] for r in out2["results"]] == ["loop"]
    assert out2["results"][0]["is_symlink"] is True


def test_rejects_traversal_for_restricted_user(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "mine-report.txt").write_text("x")
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "secret-report.txt").write_text("x")
    user = _user(home)
    for p in (str(secret), str(home) + "/../secret", "/etc"):
        with pytest.raises(HTTPException) as exc:
            _search(p, "report", user=user)
        assert exc.value.status_code == 403
    out = _search(str(home), "report", user=user)
    assert [r["name"] for r in out["results"]] == ["mine-report.txt"]


def test_restricted_user_symlink_escape_not_followed(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "hidden-report.txt").write_text("x")
    os.symlink(secret, home / "link")
    os.symlink(home, home / "loop")
    out = _search(str(home), "report", user=_user(home))
    assert out["results"] == []


def test_missing_and_file_paths(tmp_path):
    with pytest.raises(HTTPException) as exc:
        _search(str(tmp_path / "nope"), "x")
    assert exc.value.status_code == 404
    f = tmp_path / "f.txt"
    f.write_text("x")
    with pytest.raises(HTTPException) as exc:
        _search(str(f), "x")
    assert exc.value.status_code == 400


def test_empty_query_returns_nothing(tmp_path):
    _tree(tmp_path)
    out = _search(str(tmp_path), "   ")
    assert out["results"] == []
    assert out["truncated"] is False


def test_non_recursive_only_current_folder(tmp_path):
    _tree(tmp_path)
    (tmp_path / "report-root.txt").write_text("x")
    out = _search(str(tmp_path), "report", recursive=False)
    assert [r["name"] for r in out["results"]] == ["report-root.txt"]
