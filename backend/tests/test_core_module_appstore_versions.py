"""Core modules must not ship with a lower version than the App Store lists.

Otherwise the App Store offers an "update" that can replace the shipped module
with older code. This test is offline and reads a committed snapshot.

To refresh the snapshot before a release, from the repository root:

    gh api repos/phuspeed/CoPanel-AppStore/contents/packages.json -H "Accept: application/vnd.github.raw" > /tmp/copanel-packages.json
    python backend/tests/test_core_module_appstore_versions.py /tmp/copanel-packages.json

A local CoPanel-AppStore checkout's packages.json can be used instead of
downloading it. Commit the updated backend/tests/fixtures/appstore_core_versions.json
and raise any core module version.txt that is lower.
"""
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SNAPSHOT = Path(__file__).resolve().parent / "fixtures" / "appstore_core_versions.json"
SOURCE = "https://github.com/phuspeed/CoPanel-AppStore/blob/main/packages.json"

_NUM = r"(?:0|[1-9][0-9]*)"
_PRE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_BUILD_ID = r"[0-9A-Za-z-]+"
_SEMVER = re.compile(
    rf"({_NUM})\.({_NUM})\.({_NUM})"
    rf"(?:-({_PRE_ID}(?:\.{_PRE_ID})*))?"
    rf"(?:\+{_BUILD_ID}(?:\.{_BUILD_ID})*)?"
)


def _sign(a: int, b: int) -> int:
    return (a > b) - (a < b)


def compare_semver(a: str, b: str) -> int:
    """Compare two versions according to Semantic Versioning 2.0.0 precedence."""
    parsed = []
    for value in (a, b):
        match = _SEMVER.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise ValueError(f"Invalid semantic version: {value!r}")
        parsed.append(match)
    ma, mb = parsed
    for i in (1, 2, 3):
        diff = _sign(int(ma.group(i)), int(mb.group(i)))
        if diff:
            return diff
    pa, pb = ma.group(4), mb.group(4)
    if pa == pb:
        return 0
    if pa is None:
        return 1
    if pb is None:
        return -1
    ia, ib = pa.split("."), pb.split(".")
    for x, y in zip(ia, ib):
        if x == y:
            continue
        x_num, y_num = x.isdigit(), y.isdigit()
        if x_num and y_num:
            return _sign(int(x), int(y))
        if x_num:
            return -1
        if y_num:
            return 1
        return -1 if x < y else 1
    return _sign(len(ia), len(ib))


def version_regressions(core_versions: dict, modules_dir: Path) -> list:
    problems = []
    for module_id, store_version in sorted(core_versions.items()):
        version_file = modules_dir / module_id / "version.txt"
        if not version_file.is_file():
            problems.append(f"{module_id}: missing {version_file}")
            continue
        current = version_file.read_text(encoding="utf-8").strip()
        if compare_semver(current, store_version) < 0:
            problems.append(
                f"{module_id}: core version {current} is lower than App Store version {store_version}"
            )
    return problems


def test_core_module_versions_not_lower_than_appstore():
    core = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["core_modules"]
    assert core, "App Store core version snapshot is empty"
    problems = version_regressions(core, REPO / "backend" / "modules")
    assert not problems, (
        "Raise the core module version.txt so the App Store does not offer an older package:\n"
        + "\n".join(problems)
    )


def test_detects_reset_site_wizard_version(tmp_path):
    module = tmp_path / "site_wizard"
    module.mkdir()
    for version, expected in (("1.0.4", True), ("1.2.0", False), ("1.2.1", False)):
        (module / "version.txt").write_text(version + "\n", encoding="utf-8")
        assert bool(version_regressions({"site_wizard": "1.2.0"}, tmp_path)) is expected


_ORDERED = [
    "0.9.9",
    "1.0.0-alpha",
    "1.0.0-alpha.1",
    "1.0.0-alpha.beta",
    "1.0.0-beta",
    "1.0.0-beta.2",
    "1.0.0-beta.11",
    "1.0.0-rc.1",
    "1.0.0",
    "1.0.9",
    "1.0.10",
    "1.2.0",
    "1.10.0",
    "2.0.0",
]


@pytest.mark.parametrize("lower,higher", list(zip(_ORDERED, _ORDERED[1:])))
def test_semver_ordering(lower, higher):
    assert compare_semver(lower, higher) == -1
    assert compare_semver(higher, lower) == 1


def test_semver_equality_and_invalid_versions():
    assert compare_semver("1.2.1", "1.2.1") == 0
    assert compare_semver("1.2.1+build.1", "1.2.1+build.2") == 0
    for value in ("", "1.2", "1.02.3", "1.2.3.4", "latest", "1.2.3-"):
        with pytest.raises(ValueError):
            compare_semver(value, "1.0.0")


def refresh_snapshot(packages_path: Path) -> None:
    packages = json.loads(packages_path.read_text(encoding="utf-8"))
    if not isinstance(packages, list):
        raise ValueError("packages.json must contain a list of packages")
    core = {}
    for package in packages:
        if package.get("is_core") is True:
            module_id, version = package["id"], package["version"]
            compare_semver(version, version)
            if module_id in core:
                raise ValueError(f"Duplicate core module: {module_id}")
            core[module_id] = version
    if not core:
        raise ValueError("No core modules found; snapshot was not changed")
    data = {"source": SOURCE, "core_modules": dict(sorted(core.items()))}
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python backend/tests/test_core_module_appstore_versions.py /path/to/packages.json")
    refresh_snapshot(Path(sys.argv[1]))
