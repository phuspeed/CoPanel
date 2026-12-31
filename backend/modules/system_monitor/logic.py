"""
System Monitor Module Logic
Provides lightweight Linux VPS system resource monitoring, process listing & app grouping,
network connections/ports inspection, systemd service management, and PM2 management.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import psutil

# Skip virtual / pseudo filesystems when aggregating disk capacity
_SKIP_DISK_FSTYPES = frozenset({
    "", "tmpfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2",
    "pstore", "bpf", "tracefs", "fusectl", "mqueue", "overlay",
    "rpc_pipefs", "autofs", "binfmt_misc", "securityfs", "debugfs",
    "hugetlbfs", "configfs", "squashfs", "fuse.portal", "fuse.gvfsd-fuse",
})


PM2_ALLOWED_ACTIONS = frozenset({"restart", "stop", "delete", "start"})
PM2_TARGET_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")

PM2_USER_ENV = "COPANEL_PM2_USER"
PM2_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\$?$")

# Systemd service validation & critical unit protection
SERVICE_ALLOWED_ACTIONS = frozenset({"start", "stop", "restart", "enable", "disable"})
SERVICE_DESTRUCTIVE_ACTIONS = frozenset({"stop", "disable"})
SERVICE_UNIT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9@._:-]{0,127}$")

_PROTECTED_SERVICE_EXACT = frozenset({
    "ssh",
    "sshd",
    "openssh-server",
    "dbus",
    "dbus-broker",
    "networking",
    "networkmanager",
    "netplan",
    "init",
    "getty",
    "serial-getty",
})

_PROTECTED_SERVICE_PREFIXES = (
    "copanel",
    "systemd-",
)

# App grouping normalization patterns
_VERSIONED_APP_PREFIXES = (
    ("php-fpm", "php-fpm"),
    ("php8", "php"),
    ("php7", "php"),
    ("python3", "python3"),
    ("python", "python"),
    ("kworker", "kworker"),
    ("ksoftirqd", "ksoftirqd"),
    ("migration", "migration"),
    ("rcu_", "rcu"),
)

# Thread-safe in-memory caches for lightweight polling on 1 GB VPS
_CACHE_LOCK = threading.Lock()
_CPU_PRIMED = False
_STATIC_INFO_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None
_STATIC_INFO_TTL = 300.0
_SERVER_DYNAMIC_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None
_SERVER_DYNAMIC_TTL = 5.0
_RATE_STATE: Optional[Dict[str, float]] = None
_PROC_OBJ_CACHE: Dict[Tuple[int, float], psutil.Process] = {}
_PROC_CMDLINE_CACHE: Dict[Tuple[int, float], str] = {}


def pm2_run_as_user() -> Optional[str]:
    """Configured non-root PM2 owner from ``COPANEL_PM2_USER`` (copanel.env).

    Empty, unset or ``root`` keeps the default behaviour (PM2 of the root
    service account), so existing root PM2 apps are unchanged on upgrade.
    Returns the user name, or "" when the configured value is invalid.
    """
    raw = os.environ.get(PM2_USER_ENV, "").strip()
    if not raw or raw == "root":
        return None
    if not PM2_USER_RE.match(raw):
        return ""
    return raw


def pm2_command(args: List[str], pm2_bin: str = "pm2") -> Optional[List[str]]:
    """argv for a pm2 command, optionally as the configured non-root user.

    Returns None when ``COPANEL_PM2_USER`` is set but invalid or unknown, so the
    panel never silently falls back to root's PM2.
    """
    user = pm2_run_as_user()
    if user is None:
        return [pm2_bin, *args]
    if not user:
        return None
    try:
        import pwd

        pw = pwd.getpwnam(user)
    except (KeyError, ImportError, OSError):
        return None
    if pw.pw_uid == 0:
        return [pm2_bin, *args]
    runuser = shutil.which("runuser")
    if not runuser:
        for cand in ("/usr/sbin/runuser", "/sbin/runuser"):
            if os.path.isfile(cand):
                runuser = cand
                break
    if not runuser:
        return None
    pm2_home = os.path.join(pw.pw_dir, ".pm2")
    return [
        runuser,
        "-u",
        user,
        "--",
        "env",
        f"HOME={pw.pw_dir}",
        f"USER={user}",
        f"LOGNAME={user}",
        f"PM2_HOME={pm2_home}",
        pm2_bin,
        *args,
    ]


def validate_pm2_target(target: str) -> bool:
    if not isinstance(target, str) or not target:
        return False
    if target.startswith("-") or target in {".", ".."}:
        return False
    return bool(PM2_TARGET_RE.fullmatch(target))


def _pm2_target_exists(processes: List[Dict[str, Any]], target: str) -> bool:
    for proc in processes or []:
        if not isinstance(proc, dict):
            continue
        name = proc.get("name")
        if isinstance(name, str) and name == target:
            return True
        pm_id = proc.get("pm_id")
        if pm_id is not None and str(pm_id) == target:
            return True
    return False


def validate_service_unit(unit: str) -> Optional[str]:
    """Validate and normalize a systemd service unit name.

    Returns normalized ``<name>.service`` or None if invalid.
    Only `.service` units are accepted; other unit types, flags, and path traversal are rejected.
    """
    if not isinstance(unit, str):
        return None
    cleaned = unit.strip()
    if not cleaned or cleaned.startswith("-") or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        return None
    if not SERVICE_UNIT_RE.fullmatch(cleaned):
        return None
    if "." in cleaned:
        # Must end with .service (reject .timer, .socket, .target, etc.)
        if not cleaned.endswith(".service"):
            # Allow dots inside service names only if explicitly ending in .service or if no known unit suffix
            known_other = (".socket", ".target", ".timer", ".mount", ".automount", ".swap", ".path", ".slice", ".scope", ".device")
            if cleaned.lower().endswith(known_other):
                return None
            cleaned = f"{cleaned}.service"
    else:
        cleaned = f"{cleaned}.service"
    if len(cleaned) > 136:
        return None
    return cleaned


def is_protected_service(unit: str) -> Tuple[bool, Optional[str]]:
    """Return (is_protected, reason) for critical systemd services that must not be stopped/disabled."""
    if not isinstance(unit, str) or not unit.strip():
        return True, "invalid_unit"
    base = unit.strip().lower()
    if base.endswith(".service"):
        base = base[: -len(".service")]
    # Strip @instance suffix (e.g. getty@tty1 -> getty, ssh@1 -> ssh)
    base_no_inst = base.split("@", 1)[0]

    if base in _PROTECTED_SERVICE_EXACT or base_no_inst in _PROTECTED_SERVICE_EXACT:
        return True, "critical_system_service"
    for prefix in _PROTECTED_SERVICE_PREFIXES:
        if base.startswith(prefix) or base_no_inst.startswith(prefix):
            return True, "critical_system_service"
    return False, None


def normalize_app_group_key(name: str, cmdline_preview: str = "") -> str:
    """Compute a clean application group name for aggregating worker processes."""
    raw = (name or "").strip()
    if not raw and cmdline_preview:
        first = cmdline_preview.strip().split(" ", 1)[0]
        raw = os.path.basename(first)
    if not raw:
        return "unknown"

    # Strip worker/role suffixes like "nginx: worker process" or "php-fpm: pool www"
    head = raw.split(":", 1)[0].strip()
    # Strip kernel thread slash suffix like "kworker/u8:1"
    head = head.split("/", 1)[0].strip()
    low = head.lower()

    for prefix, canonical in _VERSIONED_APP_PREFIXES:
        if low == prefix or low.startswith(prefix):
            return canonical

    if low in {"mariadbd", "mysqld"}:
        return "mariadb" if low == "mariadbd" else "mysql"
    if low in {"nodejs", "node"}:
        return "node"
    if low in {"apache2", "httpd"}:
        return low
    return head


def group_processes(
    processes: List[Dict[str, Any]],
    protected_pids: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """Aggregate flat process rows into expandable application groups."""
    prot = protected_pids if protected_pids is not None else SystemMonitor._protected_pids()
    buckets: Dict[str, Dict[str, Any]] = {}

    for p in processes:
        if not isinstance(p, dict):
            continue
        pid = p.get("pid")
        name = str(p.get("name") or "")
        cmdline = str(p.get("cmdline_preview") or "")
        key = normalize_app_group_key(name, cmdline)
        group_id = key.lower()

        bucket = buckets.get(group_id)
        if bucket is None:
            bucket = {
                "group": key,
                "count": 0,
                "cpu_percent": 0.0,
                "memory_percent": 0.0,
                "rss": 0,
                "num_threads": 0,
                "users": set(),
                "pids": [],
                "protected": False,
                "has_running": False,
                "children": [],
            }
            buckets[group_id] = bucket

        cpu = float(p.get("cpu_percent") or 0.0)
        mem = float(p.get("memory_percent") or 0.0)
        rss = int(p.get("rss") or 0)
        threads = int(p.get("num_threads") or 0)
        user = p.get("username")
        status = str(p.get("status") or "")

        bucket["count"] += 1
        bucket["cpu_percent"] += cpu
        bucket["memory_percent"] += mem
        bucket["rss"] += rss
        bucket["num_threads"] += threads
        if user:
            bucket["users"].add(str(user))
        if isinstance(pid, int):
            bucket["pids"].append(pid)
            if pid in prot:
                bucket["protected"] = True
        if status == "running":
            bucket["has_running"] = True
        bucket["children"].append(p)

    groups: List[Dict[str, Any]] = []
    for bucket in buckets.values():
        children = sorted(
            bucket["children"],
            key=lambda x: (float(x.get("cpu_percent") or 0.0), float(x.get("memory_percent") or 0.0), int(x.get("rss") or 0)),
            reverse=True,
        )
        groups.append({
            "group": bucket["group"],
            "count": bucket["count"],
            "cpu_percent": round(bucket["cpu_percent"], 2),
            "memory_percent": round(bucket["memory_percent"], 2),
            "rss": bucket["rss"],
            "num_threads": bucket["num_threads"],
            "users": sorted(bucket["users"]),
            "pids": bucket["pids"],
            "protected": bucket["protected"],
            "has_running": bucket["has_running"],
            "children": children,
        })

    groups.sort(
        key=lambda g: (g["cpu_percent"] + g["memory_percent"], g["rss"]),
        reverse=True,
    )
    return groups


def _split_host_port(addr: str) -> Tuple[str, Optional[int]]:
    """Split an ss/psutil address string like '0.0.0.0:80', '[::]:443', '*:22' into (ip, port)."""
    s = (addr or "").strip()
    if not s or s in {"*", "*:*"}:
        return "*", None
    if s.startswith("["):
        # IPv6 bracketed: [::1]:8080 or [::]:443
        idx = s.rfind("]:")
        if idx != -1:
            host = s[1:idx]
            port_s = s[idx + 2 :]
            return host, int(port_s) if port_s.isdigit() else None
        return s.strip("[]"), None
    if ":" in s:
        host, port_s = s.rsplit(":", 1)
        # Handle interface suffix like 127.0.0.53%lo
        host = host.split("%", 1)[0]
        return host or "*", int(port_s) if port_s.isdigit() else None
    return s, None


_SS_USER_RE = re.compile(r'\("([^"]+)",pid=(\d+)')


def parse_ss_output(stdout: str) -> List[Dict[str, Any]]:
    """Parse output of `ss -tunapH` into normalized connection rows."""
    items: List[Dict[str, Any]] = []
    if not stdout:
        return items

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 6)
        if len(parts) < 6:
            continue
        netid = parts[0].lower()
        state = parts[1].upper()
        local_raw = parts[4]
        remote_raw = parts[5]
        extra = parts[6] if len(parts) > 6 else ""

        local_ip, local_port = _split_host_port(local_raw)
        remote_ip, remote_port = _split_host_port(remote_raw)

        is_v6 = ":" in local_ip or ":" in remote_ip
        if netid.startswith("tcp"):
            proto = "TCP6" if is_v6 else "TCP"
        elif netid.startswith("udp"):
            proto = "UDP6" if is_v6 else "UDP"
        else:
            proto = netid.upper()

        # Normalize ss states to standard labels
        if state == "ESTAB":
            state = "ESTABLISHED"
        elif state == "UNCONN":
            state = "LISTEN" if (remote_port is None and remote_ip in {"*", "0.0.0.0", "::"}) else "UNCONN"

        pid: Optional[int] = None
        proc_name = ""
        m = _SS_USER_RE.search(extra)
        if m:
            proc_name = m.group(1)
            pid = int(m.group(2))

        items.append({
            "protocol": proto,
            "local_address": local_ip,
            "local_port": local_port,
            "remote_address": remote_ip,
            "remote_port": remote_port,
            "state": state,
            "pid": pid,
            "process_name": proc_name,
        })
    return items


def parse_systemctl_list_units(
    units_stdout: str,
    unit_files_stdout: str = "",
) -> List[Dict[str, Any]]:
    """Parse `systemctl list-units` and `systemctl list-unit-files` output into service dicts."""
    enabled_map: Dict[str, str] = {}
    if unit_files_stdout:
        for raw_line in unit_files_stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(".service"):
                enabled_map[parts[0]] = parts[1].lower()

    seen: Dict[str, Dict[str, Any]] = {}
    if units_stdout:
        for raw_line in units_stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(None, 4)
            if len(parts) < 4:
                continue
            unit = parts[0]
            if not unit.endswith(".service"):
                continue
            load_state = parts[1].lower()
            active_state = parts[2].lower()
            sub_state = parts[3].lower()
            description = parts[4].strip() if len(parts) > 4 else ""
            protected, reason = is_protected_service(unit)
            seen[unit] = {
                "unit": unit,
                "name": unit[: -len(".service")],
                "description": description,
                "load_state": load_state,
                "active_state": active_state,
                "sub_state": sub_state,
                "enabled_state": enabled_map.get(unit, "unknown"),
                "protected": protected,
                "protected_reason": reason,
            }

    # Include installed disabled/static unit files not currently loaded (skip template units ending in @.service)
    for unit, en_state in enabled_map.items():
        if unit in seen or unit.endswith("@.service"):
            continue
        if en_state not in {"enabled", "disabled", "static", "masked", "indirect"}:
            continue
        protected, reason = is_protected_service(unit)
        seen[unit] = {
            "unit": unit,
            "name": unit[: -len(".service")],
            "description": "",
            "load_state": "loaded",
            "active_state": "inactive",
            "sub_state": "dead",
            "enabled_state": en_state,
            "protected": protected,
            "protected_reason": reason,
        }

    # Sort: failed first, then active, then alphabetical
    order = {"failed": 0, "activating": 1, "reloading": 2, "active": 3, "deactivating": 4, "inactive": 5}
    items = list(seen.values())
    items.sort(key=lambda s: (order.get(s["active_state"], 9), s["name"].lower()))
    return items


class SystemMonitor:
    """System monitoring functionality."""

    @staticmethod
    def _protected_pids() -> Set[int]:
        """PIDs that must not receive signals from the panel (avoid self-destruct)."""
        return {1, os.getpid()}

    @staticmethod
    def _read_cpu_model() -> str:
        """Human-readable CPU name (Linux /proc/cpuinfo; macOS sysctl; else platform)."""
        sysname = platform.system()
        if sysname == "Linux":
            try:
                with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        low = line.lower()
                        if low.startswith("model name") or low.startswith("cpu model\t") or low.startswith("hardware\t"):
                            parts = line.split(":", 1)
                            if len(parts) == 2:
                                name = parts[1].strip()
                                if name and not name.isdigit():
                                    return name
            except OSError:
                pass
        if sysname == "Darwin":
            try:
                res = subprocess.run(
                    ["sysctl", "-n", "machdep.cpu.brand_string"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                pass
        return (platform.processor() or "").strip()

    @staticmethod
    def _read_os_pretty() -> str:
        """Read human-friendly OS name from /etc/os-release on Linux."""
        if platform.system() == "Linux":
            try:
                with open("/etc/os-release", encoding="utf-8", errors="replace") as f:
                    vals: Dict[str, str] = {}
                    for line in f:
                        line = line.strip()
                        if "=" in line and not line.startswith("#"):
                            k, v = line.split("=", 1)
                            vals[k.strip()] = v.strip().strip('"').strip("'")
                    if vals.get("PRETTY_NAME"):
                        return vals["PRETTY_NAME"]
                    if vals.get("NAME"):
                        return f"{vals['NAME']} {vals.get('VERSION_ID', '')}".strip()
            except OSError:
                pass
        return platform.platform()

    @staticmethod
    def _detect_virtualization() -> Optional[str]:
        """Best-effort virtualization / container detection on Linux."""
        if platform.system() != "Linux":
            return None

        # Container markers
        if os.path.exists("/.dockerenv"):
            return "Docker"
        if os.path.exists("/run/.containerenv"):
            return "Podman"

        # systemd-detect-virt if available
        virt_bin = shutil.which("systemd-detect-virt")
        if virt_bin:
            try:
                res = subprocess.run([virt_bin], capture_output=True, text=True, timeout=1.5)
                out = (res.stdout or "").strip()
                if out and out.lower() != "none":
                    return out.upper() if len(out) <= 4 else out
            except Exception:
                pass

        # DMI product / vendor hints
        for path in ("/sys/class/dmi/id/product_name", "/sys/class/dmi/id/sys_vendor", "/sys/hypervisor/type"):
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    val = f.read().strip()
                low = val.lower()
                for marker, label in (
                    ("kvm", "KVM"),
                    ("qemu", "QEMU/KVM"),
                    ("vmware", "VMware"),
                    ("virtualbox", "VirtualBox"),
                    ("xen", "Xen"),
                    ("microsoft corporation", "Hyper-V"),
                    ("hyper-v", "Hyper-V"),
                    ("amazon ec2", "AWS EC2"),
                    ("google compute", "GCP"),
                    ("digitalocean", "DigitalOcean"),
                    ("vultr", "Vultr"),
                    ("oracle", "Oracle Cloud"),
                    ("openstack", "OpenStack"),
                ):
                    if marker in low:
                        return label
            except OSError:
                continue

        # cgroup container hint
        try:
            with open("/proc/1/cgroup", encoding="utf-8", errors="replace") as f:
                cg = f.read().lower()
            if "lxc" in cg:
                return "LXC"
            if "docker" in cg:
                return "Docker"
            if "kubepods" in cg:
                return "Kubernetes"
        except OSError:
            pass
        return None

    @staticmethod
    def _get_static_info() -> Dict[str, Any]:
        """Cached static hardware/OS/virtualization info (refreshed every 5 min)."""
        global _STATIC_INFO_CACHE
        now = time.monotonic()
        with _CACHE_LOCK:
            if _STATIC_INFO_CACHE and (now - _STATIC_INFO_CACHE[0]) < _STATIC_INFO_TTL:
                return dict(_STATIC_INFO_CACHE[1])

        cpu_model = SystemMonitor._read_cpu_model()
        proc = platform.processor() or ""
        info = {
            "system": platform.system(),
            "platform": platform.platform(),
            "os_pretty": SystemMonitor._read_os_pretty(),
            "kernel": platform.release(),
            "hostname": platform.node(),
            "processor": proc,
            "cpu_model": cpu_model or proc or "",
            "machine": platform.machine(),
            "physical_cores": psutil.cpu_count(logical=False) or psutil.cpu_count(logical=True) or 1,
            "logical_cores": psutil.cpu_count(logical=True) or 1,
            "virtualization": SystemMonitor._detect_virtualization(),
        }
        with _CACHE_LOCK:
            _STATIC_INFO_CACHE = (now, info)
        return dict(info)

    @staticmethod
    def _compute_io_rates() -> Dict[str, Any]:
        """Compute live disk read/write and network rx/tx byte rates from monotonic counter deltas."""
        global _RATE_STATE
        now = time.monotonic()
        try:
            dio = psutil.disk_io_counters()
        except Exception:
            dio = None
        try:
            nio = psutil.net_io_counters()
        except Exception:
            nio = None

        cur_disk_r = float(dio.read_bytes) if dio else 0.0
        cur_disk_w = float(dio.write_bytes) if dio else 0.0
        cur_net_rx = float(nio.bytes_recv) if nio else 0.0
        cur_net_tx = float(nio.bytes_sent) if nio else 0.0

        disk_r_rate = 0.0
        disk_w_rate = 0.0
        net_rx_rate = 0.0
        net_tx_rate = 0.0

        with _CACHE_LOCK:
            prev = _RATE_STATE
            if prev is not None:
                dt = now - prev["ts"]
                if dt >= 0.05:
                    disk_r_rate = max(0.0, (cur_disk_r - prev["disk_r"]) / dt)
                    disk_w_rate = max(0.0, (cur_disk_w - prev["disk_w"]) / dt)
                    net_rx_rate = max(0.0, (cur_net_rx - prev["net_rx"]) / dt)
                    net_tx_rate = max(0.0, (cur_net_tx - prev["net_tx"]) / dt)
            _RATE_STATE = {
                "ts": now,
                "disk_r": cur_disk_r,
                "disk_w": cur_disk_w,
                "net_rx": cur_net_rx,
                "net_tx": cur_net_tx,
            }

        return {
            "disk_io": {
                "read_bytes": int(cur_disk_r),
                "write_bytes": int(cur_disk_w),
                "read_bytes_per_sec": round(disk_r_rate, 1),
                "write_bytes_per_sec": round(disk_w_rate, 1),
            },
            "net_io": {
                "bytes_recv": int(cur_net_rx),
                "bytes_sent": int(cur_net_tx),
                "packets_recv": int(nio.packets_recv) if nio else 0,
                "packets_sent": int(nio.packets_sent) if nio else 0,
                "rx_bytes_per_sec": round(net_rx_rate, 1),
                "tx_bytes_per_sec": round(net_tx_rate, 1),
            },
        }

    @staticmethod
    def get_load_average() -> List[float]:
        """Return [1m, 5m, 15m] load averages (Linux/Unix)."""
        if hasattr(os, "getloadavg"):
            try:
                l1, l5, l15 = os.getloadavg()
                return [round(float(l1), 2), round(float(l5), 2), round(float(l15), 2)]
            except OSError:
                pass
        return [0.0, 0.0, 0.0]

    @staticmethod
    def get_network_interfaces() -> List[Dict[str, Any]]:
        """Return network interfaces with IPv4/IPv6 addresses and link state."""
        interfaces: List[Dict[str, Any]] = []
        try:
            addrs = psutil.net_if_addrs()
            stats = psutil.net_if_stats()
            for name, addr_list in sorted(addrs.items()):
                if name == "lo":
                    continue
                ipv4: List[str] = []
                ipv6: List[str] = []
                mac: Optional[str] = None
                for a in addr_list:
                    if a.family == socket.AF_INET and a.address:
                        ipv4.append(a.address)
                    elif a.family == socket.AF_INET6 and a.address:
                        ip6 = a.address.split("%", 1)[0]
                        if not ip6.startswith("fe80:"):
                            ipv6.append(ip6)
                    elif getattr(psutil, "AF_LINK", -1) == a.family and a.address:
                        mac = a.address
                st = stats.get(name)
                is_up = bool(st.isup) if st else False
                speed = int(st.speed) if (st and st.speed and st.speed > 0) else None
                if not ipv4 and not ipv6 and not is_up:
                    continue
                interfaces.append({
                    "name": name,
                    "is_up": is_up,
                    "speed_mbps": speed,
                    "ipv4": ipv4,
                    "ipv6": ipv6,
                    "mac": mac,
                })
        except Exception:
            pass
        return interfaces

    @staticmethod
    def get_cpu_usage() -> Dict[str, Any]:
        """Get CPU usage information (non-blocking after initial prime)."""
        global _CPU_PRIMED
        try:
            with _CACHE_LOCK:
                primed = _CPU_PRIMED
                if not primed:
                    _CPU_PRIMED = True
            if not primed:
                psutil.cpu_percent(interval=None)
                time.sleep(0.08)
            cpu_percent = float(psutil.cpu_percent(interval=None))
            cpu_count = psutil.cpu_count(logical=True) or 1
            physical_count = psutil.cpu_count(logical=False) or cpu_count
            cpu_freq = None
            try:
                cpu_freq = psutil.cpu_freq()
            except Exception:
                cpu_freq = None

            return {
                "percent": round(cpu_percent, 1),
                "count": cpu_count,
                "physical_cores": physical_count,
                "logical_cores": cpu_count,
                "load_avg": SystemMonitor.get_load_average(),
                "frequency": {
                    "current": round(cpu_freq.current, 1) if cpu_freq else 0,
                    "min": round(cpu_freq.min, 1) if cpu_freq else 0,
                    "max": round(cpu_freq.max, 1) if cpu_freq else 0,
                } if cpu_freq else None,
            }
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_memory_usage() -> Dict[str, Any]:
        """Get memory usage information."""
        try:
            memory = psutil.virtual_memory()
            swap = psutil.swap_memory()

            return {
                "total": memory.total,
                "used": memory.used,
                "free": memory.free,
                "percent": memory.percent,
                "available": memory.available,
                "cached": int(getattr(memory, "cached", 0) or 0),
                "buffers": int(getattr(memory, "buffers", 0) or 0),
                "swap": {
                    "total": swap.total,
                    "used": swap.used,
                    "free": swap.free,
                    "percent": swap.percent,
                },
            }
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_disk_usage(include_io: bool = True) -> Dict[str, Any]:
        """Get disk usage information (partitions + aggregate + optional I/O rate)."""
        try:
            partitions = []
            seen_devices: set = set()
            agg_total = 0
            agg_used = 0
            agg_free = 0
            for partition in psutil.disk_partitions():
                fst = (partition.fstype or "").lower()
                if fst in _SKIP_DISK_FSTYPES:
                    continue
                mp = partition.mountpoint or ""
                if mp in ("/proc", "/sys", "/dev", "/run") or mp.startswith("/proc/") or mp.startswith("/sys/"):
                    continue
                try:
                    usage = psutil.disk_usage(partition.mountpoint)
                    partitions.append({
                        "device": partition.device,
                        "mountpoint": partition.mountpoint,
                        "fstype": partition.fstype,
                        "total": usage.total,
                        "used": usage.used,
                        "free": usage.free,
                        "percent": usage.percent,
                    })
                    dev_key = partition.device or mp
                    if dev_key not in seen_devices:
                        seen_devices.add(dev_key)
                        agg_total += int(usage.total)
                        agg_used += int(usage.used)
                        agg_free += int(usage.free)
                except PermissionError:
                    continue

            agg_percent = round((agg_used / agg_total) * 100, 1) if agg_total > 0 else 0.0
            result: Dict[str, Any] = {
                "partitions": partitions,
                "aggregate": {
                    "total": agg_total,
                    "used": agg_used,
                    "free": agg_free,
                    "percent": agg_percent,
                    "filesystems_count": len(seen_devices),
                },
            }
            if include_io:
                result["io"] = SystemMonitor._compute_io_rates()["disk_io"]
            return result
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_network_stats(rates: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get network statistics including rx/tx rates."""
        try:
            net_io = rates["net_io"] if rates else SystemMonitor._compute_io_rates()["net_io"]
            try:
                connections = len(psutil.net_connections(kind="inet"))
            except (psutil.AccessDenied, PermissionError, OSError):
                connections = 0

            return {
                "bytes_sent": net_io["bytes_sent"],
                "bytes_recv": net_io["bytes_recv"],
                "packets_sent": net_io["packets_sent"],
                "packets_recv": net_io["packets_recv"],
                "rx_bytes_per_sec": net_io["rx_bytes_per_sec"],
                "tx_bytes_per_sec": net_io["tx_bytes_per_sec"],
                "connections": connections,
            }
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_process_count() -> Dict[str, Any]:
        """Get process and thread counts."""
        try:
            status_counts: Dict[str, int] = {}
            total_threads = 0
            total_procs = 0
            for proc in psutil.process_iter(["status", "num_threads"]):
                try:
                    total_procs += 1
                    status = proc.info.get("status") or "unknown"
                    status_counts[status] = status_counts.get(status, 0) + 1
                    total_threads += int(proc.info.get("num_threads") or 0)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

            return {
                "total": total_procs or len(psutil.pids()),
                "threads": total_threads,
                "running": status_counts.get(psutil.STATUS_RUNNING, 0),
                "sleeping": status_counts.get(psutil.STATUS_SLEEPING, 0),
                "stopped": status_counts.get(psutil.STATUS_STOPPED, 0),
                "zombie": status_counts.get(psutil.STATUS_ZOMBIE, 0),
                "status_counts": status_counts,
            }
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_system_info() -> Dict[str, Any]:
        """Get system information (using cached static hardware/OS details)."""
        try:
            boot_time = psutil.boot_time()
            static = SystemMonitor._get_static_info()
            static["boot_time"] = boot_time
            static["uptime_seconds"] = int(time.time() - boot_time)
            return static
        except Exception as e:
            return {"error": str(e)}

    @staticmethod
    def get_server_info() -> Dict[str, Any]:
        """Data for the 'This server' side panel (cached dynamic disks/interfaces for 5s)."""
        global _SERVER_DYNAMIC_CACHE
        sys_info = SystemMonitor.get_system_info()
        now = time.monotonic()

        dyn: Optional[Dict[str, Any]] = None
        with _CACHE_LOCK:
            if _SERVER_DYNAMIC_CACHE and (now - _SERVER_DYNAMIC_CACHE[0]) < _SERVER_DYNAMIC_TTL:
                dyn = dict(_SERVER_DYNAMIC_CACHE[1])

        if dyn is None:
            disk = SystemMonitor.get_disk_usage(include_io=False)
            mem = SystemMonitor.get_memory_usage()
            ifaces = SystemMonitor.get_network_interfaces()
            dyn = {
                "memory_total": mem.get("total", 0) if isinstance(mem, dict) else 0,
                "swap_total": (mem.get("swap") or {}).get("total", 0) if isinstance(mem, dict) else 0,
                "disks": disk.get("partitions", []) if isinstance(disk, dict) else [],
                "disk_aggregate": disk.get("aggregate") if isinstance(disk, dict) else None,
                "interfaces": ifaces,
            }
            with _CACHE_LOCK:
                _SERVER_DYNAMIC_CACHE = (now, dyn)

        return {
            **sys_info,
            **dyn,
        }

    @staticmethod
    def get_top_processes(limit: int = 200) -> List[Dict[str, Any]]:
        """Process list with cached cmdline and non-blocking CPU% sampling."""
        processes: List[Dict[str, Any]] = []
        protected = SystemMonitor._protected_pids()
        try:
            with _CACHE_LOCK:
                need_prime = len(_PROC_OBJ_CACHE) == 0

            current_keys: Set[Tuple[int, float]] = set()
            live_procs: List[Tuple[Tuple[int, float], psutil.Process]] = []

            for proc in psutil.process_iter():
                try:
                    ctime = proc.create_time()
                    key = (proc.pid, ctime)
                    current_keys.add(key)
                    with _CACHE_LOCK:
                        cached_p = _PROC_OBJ_CACHE.get(key)
                        if cached_p is None:
                            _PROC_OBJ_CACHE[key] = proc
                            cached_p = proc
                            try:
                                cached_p.cpu_percent(interval=None)
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                continue
                    live_procs.append((key, cached_p))
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

            if need_prime and live_procs:
                time.sleep(0.1)

            for key, p in live_procs:
                try:
                    with p.oneshot():
                        cpu = p.cpu_percent(interval=None)
                        pid = p.pid
                        name = p.name() or ""
                        try:
                            username = p.username()
                        except (psutil.AccessDenied, psutil.NoSuchProcess, KeyError):
                            username = None
                        try:
                            mem_pct = float(p.memory_percent() or 0.0)
                        except (psutil.AccessDenied, psutil.NoSuchProcess):
                            mem_pct = 0.0
                        try:
                            mi = p.memory_info()
                            rss = int(mi.rss) if mi else 0
                        except (psutil.AccessDenied, psutil.NoSuchProcess):
                            rss = 0
                        status = SystemMonitor._status_to_str(p.status())
                        num_threads = p.num_threads()
                        ppid = p.ppid()

                    with _CACHE_LOCK:
                        preview = _PROC_CMDLINE_CACHE.get(key)
                    if preview is None:
                        try:
                            cmdline = p.cmdline() or []
                        except (psutil.AccessDenied, psutil.NoSuchProcess):
                            cmdline = []
                        preview = " ".join(cmdline)[:220] if cmdline else ""
                        with _CACHE_LOCK:
                            _PROC_CMDLINE_CACHE[key] = preview

                    processes.append({
                        "pid": pid,
                        "name": name,
                        "username": username,
                        "cpu_percent": round(float(cpu or 0.0), 2),
                        "memory_percent": round(mem_pct, 2),
                        "rss": rss,
                        "status": status,
                        "num_threads": num_threads,
                        "create_time": key[1],
                        "ppid": ppid,
                        "cmdline_preview": preview,
                        "protected": pid in protected,
                        "app_group": normalize_app_group_key(name, preview),
                    })
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue

            # Prune exited PIDs from caches
            with _CACHE_LOCK:
                stale = [k for k in _PROC_OBJ_CACHE if k not in current_keys]
                for k in stale:
                    _PROC_OBJ_CACHE.pop(k, None)
                    _PROC_CMDLINE_CACHE.pop(k, None)

            processes.sort(
                key=lambda x: (x.get("cpu_percent") or 0) + (x.get("memory_percent") or 0),
                reverse=True,
            )
            return processes[: max(1, min(limit, 500))]
        except Exception:
            return []

    @staticmethod
    def get_connections(listening_only: bool = False) -> Dict[str, Any]:
        """List active TCP/UDP listening ports and established connections with owning process."""
        items: List[Dict[str, Any]] = []
        source = "psutil"

        # Build a single lightweight pid -> name map
        pid_names: Dict[int, str] = {}
        for p in psutil.process_iter(["pid", "name"]):
            try:
                pid_names[p.info["pid"]] = p.info.get("name") or ""
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        psutil_ok = False
        try:
            conns = psutil.net_connections(kind="inet")
            psutil_ok = True
            for c in conns:
                is_tcp = c.type == socket.SOCK_STREAM
                is_v6 = c.family == socket.AF_INET6
                if is_tcp:
                    proto = "TCP6" if is_v6 else "TCP"
                else:
                    proto = "UDP6" if is_v6 else "UDP"

                local_ip = c.laddr.ip if c.laddr else "*"
                local_port = c.laddr.port if c.laddr else None
                remote_ip = c.raddr.ip if c.raddr else "*"
                remote_port = c.raddr.port if c.raddr else None

                state = (c.status or "").upper()
                if not is_tcp and not state:
                    state = "LISTEN" if remote_port is None else "ESTABLISHED"
                if state == "NONE":
                    state = "LISTEN" if (not is_tcp and remote_port is None) else "UNCONN"

                pid = c.pid
                proc_name = pid_names.get(pid, "") if pid else ""
                items.append({
                    "protocol": proto,
                    "local_address": local_ip,
                    "local_port": local_port,
                    "remote_address": remote_ip,
                    "remote_port": remote_port,
                    "state": state,
                    "pid": pid,
                    "process_name": proc_name,
                })
        except (psutil.AccessDenied, PermissionError, OSError):
            psutil_ok = False

        if not psutil_ok:
            ss_bin = shutil.which("ss")
            if ss_bin:
                try:
                    res = subprocess.run([ss_bin, "-tunapH"], capture_output=True, text=True, timeout=4)
                    if res.returncode == 0:
                        items = parse_ss_output(res.stdout)
                        source = "ss"
                except Exception:
                    pass

        listening_count = sum(1 for x in items if x.get("state") == "LISTEN")
        established_count = sum(1 for x in items if x.get("state") == "ESTABLISHED")

        if listening_only:
            items = [x for x in items if x.get("state") == "LISTEN"]

        state_order = {"LISTEN": 0, "ESTABLISHED": 1, "SYN_RECV": 2, "SYN_SENT": 3, "TIME_WAIT": 4, "CLOSE_WAIT": 5}
        items.sort(
            key=lambda x: (
                state_order.get(str(x.get("state") or ""), 9),
                int(x["local_port"]) if x.get("local_port") is not None else 99999,
                str(x.get("protocol") or ""),
            )
        )

        return {
            "items": items[:500],
            "total": len(items),
            "listening_count": listening_count,
            "established_count": established_count,
            "source": source,
        }

    @staticmethod
    def _is_systemd_available() -> Tuple[bool, Optional[str]]:
        """Check whether systemd is the active init system and systemctl is present."""
        if platform.system() != "Linux":
            return False, "Systemd is only available on Linux hosts."
        if not shutil.which("systemctl"):
            return False, "systemctl binary was not found on this host."
        if not os.path.isdir("/run/systemd/system"):
            return False, "This host is not booted with systemd (e.g., container or non-systemd init)."
        return True, None

    @staticmethod
    def get_services() -> Dict[str, Any]:
        """List systemd services with active/sub/enabled state and protection flags."""
        available, reason = SystemMonitor._is_systemd_available()
        if not available:
            return {
                "available": False,
                "reason": reason,
                "items": [],
            }
        systemctl = shutil.which("systemctl") or "systemctl"
        try:
            u_res = subprocess.run(
                [systemctl, "list-units", "--type=service", "--all", "--no-pager", "--no-legend", "--plain"],
                capture_output=True,
                text=True,
                timeout=6,
            )
            if u_res.returncode != 0:
                err = (u_res.stderr or u_res.stdout or "systemctl failed").strip()
                return {
                    "available": False,
                    "reason": err[:240],
                    "items": [],
                }
            f_res = subprocess.run(
                [systemctl, "list-unit-files", "--type=service", "--no-pager", "--no-legend", "--plain"],
                capture_output=True,
                text=True,
                timeout=6,
            )
            unit_files_out = f_res.stdout if f_res.returncode == 0 else ""
            items = parse_systemctl_list_units(u_res.stdout, unit_files_out)
            return {
                "available": True,
                "reason": None,
                "items": items,
            }
        except subprocess.TimeoutExpired:
            return {
                "available": False,
                "reason": "Timed out querying systemd services.",
                "items": [],
            }
        except Exception as e:
            return {
                "available": False,
                "reason": str(e)[:240],
                "items": [],
            }

    @staticmethod
    def manage_service(unit: str, action: str) -> Tuple[bool, str, Optional[str]]:
        """Run a validated systemctl action on a service unit.

        Returns (ok, code, detail) where code is:
        ok | invalid_action | invalid_unit | protected_unit | systemd_unavailable | failed | timeout.
        """
        if action not in SERVICE_ALLOWED_ACTIONS:
            return False, "invalid_action", "Unsupported service action."
        normalized = validate_service_unit(unit)
        if not normalized:
            return False, "invalid_unit", "Invalid systemd service unit name."

        protected, _reason = is_protected_service(normalized)
        if protected and action in SERVICE_DESTRUCTIVE_ACTIONS:
            return False, "protected_unit", f"{normalized} is a protected critical service and cannot be stopped or disabled."

        available, reason = SystemMonitor._is_systemd_available()
        if not available:
            return False, "systemd_unavailable", reason or "systemd is not available on this host."

        systemctl = shutil.which("systemctl") or "systemctl"
        try:
            res = subprocess.run(
                [systemctl, action, "--", normalized],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0:
                return True, "ok", None
            err = (res.stderr or res.stdout or f"systemctl {action} failed").strip()
            return False, "failed", err[:240]
        except subprocess.TimeoutExpired:
            return False, "timeout", f"Timed out running {action} on {normalized}."
        except Exception as e:
            return False, "failed", str(e)[:240]

    @staticmethod
    def _status_to_str(status: Any) -> Optional[str]:
        if status is None:
            return None
        if isinstance(status, str):
            return status
        try:
            return str(status)
        except Exception:
            return None

    @staticmethod
    def get_process_detail(pid: int) -> Optional[Dict[str, Any]]:
        """Single process snapshot for drawer / drill-down. Returns sparse dict on partial access."""
        if pid <= 0:
            return None
        try:
            p = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return None
        except (psutil.Error, OSError):
            return None

        out: Dict[str, Any] = {
            "pid": pid,
            "name": "",
            "username": None,
            "cpu_percent": 0.0,
            "memory_percent": 0.0,
            "rss": 0,
            "vms": 0,
            "status": None,
            "num_threads": None,
            "create_time": None,
            "ppid": None,
            "exe": None,
            "cwd": None,
            "cmdline": [],
            "connections_tcp_udp": None,
            "protected": pid in SystemMonitor._protected_pids(),
        }

        try:
            out["name"] = p.name() or ""
        except (psutil.Error, OSError):
            pass

        try:
            out["username"] = p.username()
        except (psutil.Error, OSError):
            pass

        try:
            p.cpu_percent(interval=None)
            time.sleep(0.05)
            out["cpu_percent"] = float(p.cpu_percent(interval=None) or 0.0)
        except (psutil.Error, OSError):
            out["cpu_percent"] = 0.0

        try:
            with p.oneshot():
                info = p.as_dict(
                    attrs=[
                        "pid", "name", "username", "memory_percent", "status",
                        "num_threads", "create_time", "ppid", "exe", "cwd",
                    ]
                )
            if info.get("name"):
                out["name"] = str(info["name"])
            out["memory_percent"] = float(info.get("memory_percent") or 0.0)
            out["status"] = SystemMonitor._status_to_str(info.get("status"))
            out["num_threads"] = info.get("num_threads")
            out["create_time"] = info.get("create_time")
            out["ppid"] = info.get("ppid")
            if info.get("exe"):
                out["exe"] = info.get("exe")
            if info.get("cwd"):
                out["cwd"] = info.get("cwd")
        except (psutil.AccessDenied, psutil.Error, OSError):
            try:
                out["memory_percent"] = float(p.memory_percent() or 0.0)
            except Exception:
                pass

        try:
            mi = p.memory_info()
            if mi:
                out["rss"] = int(mi.rss)
                out["vms"] = int(mi.vms)
        except (psutil.Error, OSError):
            pass

        try:
            out["cmdline"] = list(p.cmdline() or [])
        except (psutil.Error, OSError):
            out["cmdline"] = []

        try:
            if hasattr(p, "net_connections"):
                conns = p.net_connections(kind="inet")
            else:
                conns = p.connections(kind="inet")  # type: ignore[attr-defined]
            out["connections_tcp_udp"] = len(conns) if conns is not None else 0
        except (psutil.AccessDenied, psutil.NoSuchProcess, PermissionError, OSError, AttributeError):
            out["connections_tcp_udp"] = None

        if not out["name"]:
            out["name"] = f"pid-{pid}"
        return out

    @staticmethod
    def send_process_signal(pid: int, sig_name: str) -> Tuple[bool, str]:
        """
        Send SIGTERM (graceful) or SIGKILL (force) to a process.
        Returns (ok, code) where code is ok|protected_pid|invalid|no_such_process|permission_denied|unsupported.
        """
        if pid <= 0:
            return False, "invalid"

        if pid in SystemMonitor._protected_pids():
            return False, "protected_pid"

        if sig_name not in ("term", "kill"):
            return False, "invalid_signal"
        sig_map = {"term": signal.SIGTERM, "kill": signal.SIGKILL}
        sig = sig_map[sig_name]

        if platform.system() == "Windows":
            try:
                proc = psutil.Process(pid)
                if sig_name == "kill":
                    proc.kill()
                else:
                    proc.terminate()
                return True, "ok"
            except psutil.NoSuchProcess:
                return False, "no_such_process"
            except psutil.AccessDenied:
                return False, "permission_denied"
            except Exception:
                return False, "error"

        try:
            os.kill(pid, sig)
            return True, "ok"
        except ProcessLookupError:
            return False, "no_such_process"
        except PermissionError:
            return False, "permission_denied"
        except OSError:
            return False, "error"

    @staticmethod
    def get_pm2_processes() -> List[Dict[str, Any]]:
        """Fetch PM2 processes details."""
        if not shutil.which("pm2"):
            return []
        try:
            cmd = pm2_command(["jlist"])
            if cmd is None:
                return []
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                return json.loads(res.stdout)
        except Exception:
            pass
        return []

    @staticmethod
    def manage_pm2(action: str, target: str) -> bool:
        """Control PM2 processes lifecycle for an existing PM2 process."""
        if not shutil.which("pm2"):
            return False
        if action not in PM2_ALLOWED_ACTIONS:
            return False
        if not validate_pm2_target(target):
            return False
        processes = SystemMonitor.get_pm2_processes()
        if not _pm2_target_exists(processes, target):
            return False
        try:
            cmd = pm2_command([action, "--", target])
            if cmd is None:
                return False
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def get_all_stats(include_pm2: bool = True, include_processes: bool = True) -> Dict[str, Any]:
        """Get all system statistics in one lightweight tick."""
        rates = SystemMonitor._compute_io_rates()
        disk = SystemMonitor.get_disk_usage(include_io=False)
        if isinstance(disk, dict) and "error" not in disk:
            disk["io"] = rates["disk_io"]
        proc_list = SystemMonitor.get_top_processes() if include_processes else []
        proc_counts = SystemMonitor.get_process_count()
        return {
            "system": SystemMonitor.get_system_info(),
            "cpu": SystemMonitor.get_cpu_usage(),
            "memory": SystemMonitor.get_memory_usage(),
            "disk": disk,
            "network": SystemMonitor.get_network_stats(rates=rates),
            "processes": proc_counts,
            "top_processes": proc_list,
            "pm2": SystemMonitor.get_pm2_processes() if include_pm2 else [],
        }
