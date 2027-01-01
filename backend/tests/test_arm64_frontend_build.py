"""ARM64 hosts must be allowed to build the panel UI locally.

ARM64 has no AVX flag in /proc/cpuinfo, so the old AVX check treated Oracle
Ampere / other aarch64 servers as no-AVX and installed core modules
backend-only. install.sh also persisted COPANEL_FORCE_NO_AVX=1 there.
"""
import platform

import pytest

import modules.appstore_manager.logic as store


def _fake_cpuinfo(monkeypatch, text):
    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/cpuinfo":
            import io
            return io.StringIO(text)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)


@pytest.mark.parametrize("machine", ["aarch64", "arm64", "AARCH64"])
def test_arm64_is_not_treated_as_no_avx(monkeypatch, machine):
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setenv("COPANEL_FORCE_NO_AVX", "1")
    _fake_cpuinfo(monkeypatch, "processor\t: 0\nFeatures\t: fp asimd evtstrm aes\n")
    assert store._cpu_is_arm64() is True
    assert store._cpu_lacks_avx() is False


def test_x86_without_avx_still_lacks_avx(monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.delenv("COPANEL_FORCE_NO_AVX", raising=False)
    _fake_cpuinfo(monkeypatch, "flags\t\t: fpu sse sse2\n")
    assert store._cpu_lacks_avx() is True


def test_x86_with_avx_can_build(monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.delenv("COPANEL_FORCE_NO_AVX", raising=False)
    _fake_cpuinfo(monkeypatch, "flags\t\t: fpu sse sse2 avx avx2\n")
    assert store._cpu_lacks_avx() is False


def test_force_flag_still_applies_on_x86(monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setenv("COPANEL_FORCE_NO_AVX", "1")
    assert store._cpu_lacks_avx() is True



def test_arm64_core_module_install_uses_rebuild(tmp_path, monkeypatch):
    from tests import test_core_modules_1_1_13 as helpers

    home = tmp_path / "copanel"
    (home / "backend" / "modules").mkdir(parents=True)
    (home / "frontend" / "src" / "modules").mkdir(parents=True)
    monkeypatch.setattr(store, "get_copanel_home", lambda: home)
    monkeypatch.setattr(store, "_resolve_install_paths", lambda root: (home / "backend" / "modules", home / "frontend"))
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setenv("COPANEL_FORCE_NO_AVX", "1")
    url = helpers._pkg_zip(tmp_path / "web_manager.zip")
    res, logs = helpers._run("web_manager", url, True)
    assert res["ok"] is True, logs
    assert res["install_mode"] == "rebuild"
    assert res["needs_rebuild"] is True
    assert (home / "frontend" / "src" / "modules" / "web_manager" / "index.tsx").is_file()
    assert not any("installing backend only" in line for line in logs)


def test_build_reports_missing_node_or_npm(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_cpu_lacks_avx", lambda: False)
    monkeypatch.setattr(store.shutil, "which", lambda name: None if name in ("node", "npm") else "/usr/bin/" + name)
    code, lines = store._run_frontend_build_with_retry(tmp_path)
    assert code != 0
    assert any("node and npm not found" in line for line in lines)
