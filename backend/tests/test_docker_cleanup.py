"""Docker Build Cache / unused image cleanup: parsing, system_cleaner and docker_manager."""

import subprocess
import unittest
from unittest.mock import patch

from core import docker_cleanup
from modules.system_cleaner import logic as cleaner

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modules.docker_manager import router as docker_router
    from modules.system_cleaner.router import router as cleaner_router

    FASTAPI_AVAILABLE = True
except Exception:  # pragma: no cover
    FASTAPI_AVAILABLE = False

from modules.docker_manager.logic import DockerManagerError, DockerService


DF_LINES = "\n".join(
    [
        '{"Active":"2","Reclaimable":"1.2GB (40%)","Size":"3GB","TotalCount":"6","Type":"Images"}',
        '{"Active":"1","Reclaimable":"4.1kB (50%)","Size":"8.2kB","TotalCount":"3","Type":"Containers"}',
        '{"Active":"1","Reclaimable":"0B (0%)","Size":"120MB","TotalCount":"2","Type":"Local Volumes"}',
        '{"Active":"0","Reclaimable":"8.94GB","Size":"8.94GB","TotalCount":"41","Type":"Build Cache"}',
    ]
)


def cp(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


class ParseTests(unittest.TestCase):
    def test_size_units(self):
        self.assertEqual(docker_cleanup.parse_docker_size("0B"), 0)
        self.assertEqual(docker_cleanup.parse_docker_size("512B"), 512)
        self.assertEqual(docker_cleanup.parse_docker_size("1.5kB"), 1500)
        self.assertEqual(docker_cleanup.parse_docker_size("218MB"), 218_000_000)
        self.assertEqual(docker_cleanup.parse_docker_size("8.94GB"), 8_940_000_000)
        self.assertEqual(docker_cleanup.parse_docker_size("1TB"), 10**12)
        self.assertEqual(docker_cleanup.parse_docker_size("1KiB"), 1024)
        self.assertEqual(docker_cleanup.parse_docker_size("2MiB"), 2 * 1024**2)
        self.assertEqual(docker_cleanup.parse_docker_size("1.5GiB"), int(1.5 * 1024**3))
        self.assertEqual(docker_cleanup.parse_docker_size("1TiB"), 1024**4)

    def test_size_with_percentage_and_garbage(self):
        self.assertEqual(docker_cleanup.parse_docker_size("8.94GB (100%)"), 8_940_000_000)
        self.assertEqual(docker_cleanup.parse_docker_size("0B (0%)"), 0)
        self.assertEqual(docker_cleanup.parse_docker_size(""), 0)
        self.assertEqual(docker_cleanup.parse_docker_size(None), 0)
        self.assertEqual(docker_cleanup.parse_docker_size("n/a"), 0)
        self.assertEqual(docker_cleanup.parse_docker_size("5XB"), 0)

    def test_parse_system_df_lines(self):
        parsed = docker_cleanup.parse_system_df(DF_LINES)
        self.assertEqual(parsed["images"]["size_bytes"], 3_000_000_000)
        self.assertEqual(parsed["images"]["reclaimable_bytes"], 1_200_000_000)
        self.assertEqual(parsed["images"]["total_count"], 6)
        self.assertEqual(parsed["containers"]["size_bytes"], 8200)
        self.assertEqual(parsed["volumes"]["size_bytes"], 120_000_000)
        self.assertEqual(parsed["build_cache"]["size_bytes"], 8_940_000_000)
        self.assertEqual(parsed["build_cache"]["reclaimable_bytes"], 8_940_000_000)
        self.assertEqual(parsed["build_cache"]["total_count"], 41)

    def test_parse_system_df_array_and_junk_lines(self):
        arr = '[{"Type":"Build Cache","Size":"1GiB","Reclaimable":"1GiB (100%)","TotalCount":"2","Active":"0"}]'
        parsed = docker_cleanup.parse_system_df(arr)
        self.assertEqual(parsed["build_cache"]["size_bytes"], 1024**3)
        self.assertEqual(parsed["images"]["size_bytes"], 0)
        parsed = docker_cleanup.parse_system_df("not json\n{broken\n" + DF_LINES)
        self.assertEqual(parsed["build_cache"]["reclaimable_bytes"], 8_940_000_000)
        parsed = docker_cleanup.parse_system_df("")
        self.assertEqual(set(parsed), {"images", "containers", "volumes", "build_cache"})

    def test_parse_reclaimed(self):
        out = "ID RECLAIMABLE SIZE\nabc\nTotal:\t8.94GB\n"
        self.assertEqual(docker_cleanup.parse_reclaimed(out)["reclaimed_bytes"], 8_940_000_000)
        out2 = "Deleted Images:\nuntagged: x\nTotal reclaimed space: 218MB\n"
        self.assertEqual(docker_cleanup.parse_reclaimed(out2)["reclaimed"], "218MB")
        self.assertEqual(docker_cleanup.parse_reclaimed("nothing")["reclaimed_bytes"], 0)


class DiskUsageAvailabilityTests(unittest.TestCase):
    def test_docker_missing_which(self):
        with patch.object(docker_cleanup, "docker_bin", return_value=None):
            usage = docker_cleanup.get_docker_disk_usage()
        self.assertFalse(usage["available"])
        self.assertEqual(usage["reason"], "not_installed")
        self.assertEqual(usage["build_cache"]["size_bytes"], 0)

    def test_docker_filenotfound(self):
        with patch.object(docker_cleanup, "docker_bin", return_value="/usr/bin/docker"), patch.object(
            docker_cleanup.subprocess, "run", side_effect=FileNotFoundError("docker")
        ):
            usage = docker_cleanup.get_docker_disk_usage()
        self.assertFalse(usage["available"])
        self.assertEqual(usage["reason"], "not_installed")

    def test_daemon_stopped(self):
        err = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
        with patch.object(docker_cleanup, "docker_bin", return_value="/usr/bin/docker"), patch.object(
            docker_cleanup.subprocess, "run", return_value=cp([], 1, "", err)
        ):
            usage = docker_cleanup.get_docker_disk_usage()
        self.assertFalse(usage["available"])
        self.assertEqual(usage["reason"], "daemon_unavailable")

    def test_timeout(self):
        with patch.object(docker_cleanup, "docker_bin", return_value="/usr/bin/docker"), patch.object(
            docker_cleanup.subprocess, "run", side_effect=subprocess.TimeoutExpired(["docker"], 60)
        ):
            usage = docker_cleanup.get_docker_disk_usage()
        self.assertEqual(usage["reason"], "timeout")

    def test_available_uses_json_format_and_no_shell(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return cp(args, 0, DF_LINES)

        with patch.object(docker_cleanup, "docker_bin", return_value="/usr/bin/docker"), patch.object(
            docker_cleanup.subprocess, "run", side_effect=fake_run
        ):
            usage = docker_cleanup.get_docker_disk_usage()
        self.assertTrue(usage["available"])
        self.assertEqual(calls[0][0], ["/usr/bin/docker", "system", "df", "--format", "{{json .}}"])
        self.assertNotIn("shell", calls[0][1])
        self.assertIn("timeout", calls[0][1])


class SystemCleanerDockerTests(unittest.TestCase):
    def _junk(self):
        with patch.object(cleaner, "get_dir_size", return_value=100), patch.object(
            cleaner.subprocess, "run", return_value=cp([], 0, "")
        ):
            return cleaner.get_junk_info()

    def test_junk_info_with_docker(self):
        usage = {"available": True, "reason": None, **docker_cleanup.parse_system_df(DF_LINES)}
        with patch.object(docker_cleanup, "get_docker_disk_usage", return_value=usage):
            info = self._junk()
        self.assertTrue(info["docker_available"])
        self.assertEqual(info["docker_build_cache_bytes"], 8_940_000_000)
        self.assertEqual(info["docker_unused_images_bytes"], 1_200_000_000)
        # total = apt + journal + build cache; unused images are optional and excluded
        self.assertEqual(info["total_bytes"], 200 + 8_940_000_000)

    def test_junk_info_without_docker(self):
        with patch.object(docker_cleanup, "docker_bin", return_value=None):
            info = self._junk()
        self.assertFalse(info["docker_available"])
        self.assertEqual(info["docker_reason"], "not_installed")
        self.assertEqual(info["docker_build_cache_bytes"], 0)
        self.assertEqual(info["docker_unused_images_bytes"], 0)
        self.assertEqual(info["total_bytes"], 200)

    def test_junk_info_daemon_stopped(self):
        stopped = {"available": False, "reason": "daemon_unavailable", **docker_cleanup.parse_system_df("")}
        with patch.object(docker_cleanup, "get_docker_disk_usage", return_value=stopped):
            info = self._junk()
        self.assertFalse(info["docker_available"])
        self.assertEqual(info["docker_reason"], "daemon_unavailable")

    def _clean(self, categories, prune_result=None):
        prune_result = prune_result or {"ok": True, "output": "Total:\t8.94GB", "reclaimed": "8.94GB", "reclaimed_bytes": 8_940_000_000}
        with patch.object(docker_cleanup, "prune_build_cache", return_value=prune_result) as bc, patch.object(
            docker_cleanup, "prune_images", return_value={**prune_result, "reclaimed": "218MB"}
        ) as im, patch.object(cleaner.subprocess, "run", return_value=cp([], 0, "")) as run, patch.object(
            cleaner.os.path, "isfile", return_value=False
        ):
            result = cleaner.clean_junk(categories)
        return result, bc, im, run

    def test_clean_default_categories_do_not_touch_docker(self):
        result, bc, im, _ = self._clean(["apt", "journal", "old_logs"])
        bc.assert_not_called()
        im.assert_not_called()
        self.assertEqual(result["status"], "ok")

    def test_clean_build_cache(self):
        result, bc, im, _ = self._clean(["docker_build_cache"])
        bc.assert_called_once_with()
        im.assert_not_called()
        self.assertTrue(any("8.94GB" in line for line in result["logs"]))

    def test_clean_unused_images_uses_all_flag(self):
        result, bc, im, _ = self._clean(["docker_unused_images"])
        bc.assert_not_called()
        im.assert_called_once_with(all_unused=True)
        self.assertTrue(any("218MB" in line for line in result["logs"]))

    def test_clean_docker_missing_logs_skip(self):
        result, _, _, _ = self._clean(
            ["docker_build_cache", "docker_unused_images"],
            prune_result={"ok": False, "reason": "not_installed", "output": "Docker is not installed.", "reclaimed": "0B", "reclaimed_bytes": 0},
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(sum("not installed" in line for line in result["logs"]), 2)

    def test_prune_commands_exact_args(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return cp(args, 0, "Total reclaimed space: 1GB")

        with patch.object(docker_cleanup, "docker_bin", return_value="/usr/bin/docker"), patch.object(
            docker_cleanup.subprocess, "run", side_effect=fake_run
        ):
            r1 = docker_cleanup.prune_build_cache()
            docker_cleanup.prune_images(all_unused=True)
            docker_cleanup.prune_images()
        self.assertEqual(calls[0], ["/usr/bin/docker", "builder", "prune", "-af"])
        self.assertEqual(calls[1], ["/usr/bin/docker", "image", "prune", "-af"])
        self.assertEqual(calls[2], ["/usr/bin/docker", "image", "prune", "-f"])
        self.assertEqual(r1["reclaimed"], "1GB")
        for c in calls:
            self.assertNotIn("container", c)
            self.assertNotIn("volume", c)
            self.assertNotIn("system", c)


class DockerManagerPruneTests(unittest.TestCase):
    def setUp(self):
        self.svc = DockerService()
        self.calls = []

        def fake_run(args, cwd=None, timeout=None):
            self.calls.append((args, timeout))
            return cp(args, 0, "Total reclaimed space: 8.94GB\n")

        self.patcher = patch.object(self.svc, "_run", side_effect=fake_run)
        self.patcher.start()
        self.bin = patch.object(self.svc, "_docker_bin", return_value="docker")
        self.bin.start()

    def tearDown(self):
        self.patcher.stop()
        self.bin.stop()

    def test_prune_images_default_is_dangling_only(self):
        self.svc.prune_images()
        self.assertEqual(self.calls[0][0], ["docker", "image", "prune", "-f"])

    def test_prune_images_all(self):
        self.svc.prune_images(all_unused=True)
        self.assertEqual(self.calls[0][0], ["docker", "image", "prune", "-af"])

    def test_prune_build_cache(self):
        msg = self.svc.prune_build_cache()
        self.assertEqual(self.calls[0][0], ["docker", "builder", "prune", "-af"])
        self.assertIn("8.94GB", msg)
        self.assertGreaterEqual(self.calls[0][1], 300)

    def test_prune_build_cache_failure_raises(self):
        self.patcher.stop()
        with patch.object(self.svc, "_run", return_value=cp([], 1, "", "Cannot connect to the Docker daemon")):
            with self.assertRaises(DockerManagerError):
                self.svc.prune_build_cache()
        self.patcher.start()

    def test_disk_usage_delegates(self):
        with patch.object(docker_cleanup, "get_docker_disk_usage", return_value={"available": True}):
            self.assertTrue(self.svc.get_disk_usage()["available"])


@unittest.skipUnless(FASTAPI_AVAILABLE, "FastAPI not available")
class RouterTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(docker_router.router, prefix="/api/docker_manager")
        app.include_router(cleaner_router, prefix="/api/system_cleaner")
        self.client = TestClient(app)

    def test_images_prune_backcompat_and_all(self):
        with patch.object(docker_router.docker_service, "prune_images", return_value="ok") as m, patch.object(
            docker_router, "record_audit"
        ):
            r = self.client.post("/api/docker_manager/images/prune")
            self.assertEqual(r.status_code, 200)
            m.assert_called_with(False)
            r = self.client.post("/api/docker_manager/images/prune?all=true")
            self.assertEqual(r.status_code, 200)
            m.assert_called_with(True)
            self.assertTrue(r.json()["all"])

    def test_builder_prune_endpoint(self):
        with patch.object(
            docker_router.docker_service, "prune_build_cache", return_value="Total:\t8.94GB\n"
        ), patch.object(docker_router, "record_audit"):
            r = self.client.post("/api/docker_manager/builder/prune")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reclaimed"], "8.94GB")

    def test_disk_usage_endpoint_unavailable_is_not_500(self):
        usage = docker_cleanup.get_docker_disk_usage.__wrapped__ if hasattr(docker_cleanup.get_docker_disk_usage, "__wrapped__") else None
        with patch.object(docker_cleanup, "docker_bin", return_value=None):
            r = self.client.get("/api/docker_manager/disk-usage")
            r2 = self.client.get("/api/system_cleaner/junk")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["data"]["available"])
        self.assertEqual(r2.status_code, 200)
        self.assertFalse(r2.json()["data"]["docker_available"])

    def test_cleaner_clean_docker_categories(self):
        with patch.object(docker_cleanup, "prune_build_cache", return_value={"ok": True, "reclaimed": "8.94GB", "output": ""}) as bc:
            r = self.client.post("/api/system_cleaner/clean", json={"categories": ["docker_build_cache"]})
        self.assertEqual(r.status_code, 200)
        bc.assert_called_once()

    def test_routes_require_module_dependency(self):
        from core.auth import require_module  # noqa: F401

        self.assertTrue(docker_router.router.dependencies, "docker_manager router must keep its module dependency")
        for route in cleaner_router.routes:
            if getattr(route, "path", "") in {"/junk", "/clean"}:
                names = [d.call for d in route.dependant.dependencies]
                self.assertTrue(names, route.path)


if __name__ == "__main__":
    unittest.main()
