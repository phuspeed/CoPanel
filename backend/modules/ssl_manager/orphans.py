"""Detect and delete Let's Encrypt lineages that active Nginx configuration does not use."""
import fnmatch
import glob
import os
import posixpath
import re
import shutil
import threading
from pathlib import Path
from typing import Dict, List, Optional, Set

from . import logic

NGINX_ROOT = Path("/etc/nginx") if os.name != "nt" else Path("./test_nginx")
_LINEAGE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
_DELETE_LOCK = threading.Lock()
_CERT_DIRECTIVES = {
    "ssl_certificate",
    "ssl_certificate_key",
    "ssl_trusted_certificate",
    "ssl_client_certificate",
    "ssl_stapling_file",
    "proxy_ssl_certificate",
    "proxy_ssl_certificate_key",
    "proxy_ssl_trusted_certificate",
    "grpc_ssl_certificate",
    "grpc_ssl_certificate_key",
    "grpc_ssl_trusted_certificate",
    "uwsgi_ssl_certificate",
    "uwsgi_ssl_certificate_key",
    "uwsgi_ssl_trusted_certificate",
}


class CertificateDeleteError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def valid_lineage_name(name) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 253
        and _LINEAGE.fullmatch(name) is not None
        and ".." not in name
    )


def _directives(content: str) -> List[List[str]]:
    """Tokenize Nginx configuration into directives."""
    directives: List[List[str]] = []
    tokens: List[str] = []
    current: List[str] = []
    started = False
    quote = None
    i = 0

    def finish_token():
        nonlocal started
        if started:
            tokens.append("".join(current))
            current.clear()
            started = False

    def finish_directive():
        nonlocal tokens
        finish_token()
        if tokens:
            directives.append(tokens)
            tokens = []

    while i < len(content):
        ch = content[i]
        if ch == "\\":
            if i + 1 >= len(content):
                raise ValueError("Nginx configuration ends with an escape character.")
            nxt = content[i + 1]
            # Nginx keeps backslashes used by regular expressions.
            if nxt in ("'", '"', "\\", ";", "{", "}", " ", "\t") or quote:
                current.append(nxt)
            else:
                current.extend([ch, nxt])
            started = True
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
            else:
                current.append(ch)
            i += 1
            continue
        if ch == "#" and not started:
            end = content.find("\n", i)
            i = len(content) if end < 0 else end + 1
            continue
        if ch in ("'", '"') and not started:
            quote = ch
            started = True
        elif ch == "$" and i + 1 < len(content) and content[i + 1] == "{":
            end = content.find("}", i + 2)
            if end < 0:
                raise ValueError("Unterminated variable in Nginx configuration.")
            current.append(content[i:end + 1])
            started = True
            i = end + 1
            continue
        elif ch.isspace():
            finish_token()
        elif ch in (";", "{", "}"):
            finish_directive()
        else:
            current.append(ch)
            started = True
        i += 1

    if quote:
        raise ValueError("Unterminated quote in Nginx configuration.")
    finish_directive()
    return directives


def _absolute(value: str) -> str:
    if os.path.isabs(value):
        return posixpath.normpath(value)
    return posixpath.normpath(os.path.join(str(NGINX_ROOT), value))


def _expand_include(pattern: str) -> List[str]:
    path = _absolute(pattern)
    if any(c in path for c in "*?["):
        return sorted(glob.glob(path))
    return [path]


def _lineages() -> List[str]:
    live = logic.LETSENCRYPT_LIVE
    try:
        entries = list(live.iterdir())
    except FileNotFoundError:
        return []
    result = []
    for entry in entries:
        if not valid_lineage_name(entry.name):
            continue
        if entry.is_dir() and (
            (entry / "fullchain.pem").is_file()
            or (entry / "cert.pem").is_file()
            or (entry / "privkey.pem").is_file()
        ):
            result.append(entry.name)
    return sorted(result)


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _matches_lineage(value: str, name: str) -> bool:
    live = str(logic.LETSENCRYPT_LIVE)
    archive = str(logic.LETSENCRYPT_LIVE.parent / "archive")
    bases = [posixpath.join(live, name), posixpath.join(archive, name)]

    if "$" in value:
        # Dynamic certificate paths: protect every lineage the pattern could address.
        parts = re.split(r"(\$\{[^}]+\}|\$[A-Za-z0-9_]+)", value)
        pattern = "".join(
            "*" if re.fullmatch(r"\$\{[^}]+\}|\$[A-Za-z0-9_]+", part) else part
            for part in parts
        )
        pattern = _absolute(pattern)
        for base in bases:
            for filename in ("fullchain.pem", "cert.pem", "chain.pem", "privkey.pem"):
                if fnmatch.fnmatchcase(posixpath.join(base, filename), pattern):
                    return True
        # A dynamic path elsewhere may point through a symbolic link.
        # Restrict this to certificate-like locations and inspect matching links.
        glob_pattern = "".join(
            "*" if re.fullmatch(r"\$\{[^}]+\}|\$[A-Za-z0-9_]+", part) else glob.escape(part)
            for part in parts
        )
        for candidate in glob.glob(_absolute(glob_pattern)):
            if "$" not in candidate and _matches_lineage(candidate, name):
                return True
        return False

    path = _absolute(value)
    resolved = os.path.realpath(path)
    for base in bases:
        if _under(path, posixpath.normpath(base)):
            return True
        if _under(resolved, os.path.realpath(base)) or _under(resolved, posixpath.normpath(base)):
            return True

    # The configured value may itself be a directory or another symlink to the lineage.
    for filename in ("fullchain.pem", "cert.pem", "chain.pem", "privkey.pem"):
        candidate = os.path.join(live, name, filename)
        if os.path.lexists(candidate) and resolved == os.path.realpath(candidate):
            return True
    return False


def active_referenced_lineages(lineages: Optional[List[str]] = None) -> Set[str]:
    """Return lineages referenced by Nginx's active configuration.

    Raise if the configuration cannot be inspected completely, so deletion fails closed.
    """
    if logic.IS_WINDOWS:
        raise ValueError("Deleting certificates is not supported on Windows.")
    names = _lineages() if lineages is None else lineages
    main = NGINX_ROOT / "nginx.conf"
    if not main.is_file():
        raise ValueError(f"Nginx configuration not found: {main}")

    roots = [str(main)]
    # Also check the standard enabled locations conservatively.
    roots.extend(sorted(glob.glob(str(NGINX_ROOT / "sites-enabled" / "*"))))
    roots.extend(sorted(glob.glob(str(NGINX_ROOT / "conf.d" / "*.conf"))))

    visited: Set[str] = set()
    referenced: Set[str] = set()

    def scan(path: str, depth: int = 0):
        if depth > 64:
            raise ValueError("Nginx include nesting is too deep.")
        resolved = os.path.realpath(path)
        if resolved in visited:
            return
        visited.add(resolved)
        content = Path(path).read_text(encoding="utf-8")
        for directive in _directives(content):
            key, args = directive[0], directive[1:]
            if key == "include":
                if len(args) != 1 or "$" in args[0]:
                    raise ValueError(f"Unsupported Nginx include in {path}.")
                for included in _expand_include(args[0]):
                    scan(included, depth + 1)
                continue
            is_cert = key in _CERT_DIRECTIVES or (
                "certificate" in key and not key.endswith(("_verify", "_verification"))
            )
            for arg in args:
                direct = (
                    str(logic.LETSENCRYPT_LIVE) in arg
                    or str(logic.LETSENCRYPT_LIVE.parent / "archive") in arg
                )
                if not is_cert and not direct:
                    continue
                if arg.startswith("data:"):
                    continue
                for name in names:
                    if name not in referenced and _matches_lineage(arg, name):
                        referenced.add(name)

    for root in roots:
        scan(root)
    return referenced


def certificate_list(is_admin: bool) -> dict:
    rows = logic.SSLManager.get_certificates()
    warning = None
    try:
        lineages = _lineages()
        referenced = active_referenced_lineages(lineages) if lineages else set()
    except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
        lineages = []
        referenced = set()
        warning = (
            "Không thể kiểm tra cấu hình Nginx nên không thể xóa chứng chỉ. / "
            f"Could not inspect Nginx configuration; certificate deletion is disabled. ({exc})"
        )

    def grouped(name: str) -> str:
        d = name.lower()
        if d.endswith(".conf"):
            d = d[:-5]
        d = re.sub(r"^(www\.|\*\.)", "", d)
        return re.sub(r"-\d+$", "", d)

    def displayed(domain: str) -> Optional[str]:
        live = logic.LETSENCRYPT_LIVE
        if (live / domain / "fullchain.pem").exists():
            return domain
        try:
            for item in live.iterdir():
                if item.is_dir() and item.name.startswith(domain + "-") and (item / "fullchain.pem").exists():
                    return item.name
        except OSError:
            pass
        return None

    rows = [dict(row) for row in rows]
    by_domain = {row["domain"]: row for row in rows}
    for row in rows:
        row["orphan_certificates"] = []
        row["can_delete"] = bool(is_admin)

    for name in lineages:
        if name in referenced:
            continue
        group = grouped(name)
        row = by_domain.get(group)
        primary = displayed(group) if row else None
        entry = {
            "name": name,
            "is_primary": bool(row is None or primary == name),
            "expiry": logic.SSLManager.get_cert_expiry(logic.LETSENCRYPT_LIVE / name / "fullchain.pem"),
        }
        if row is not None and primary == name:
            row["orphan"] = True
            row["orphan_certificates"].append(entry)
        elif row is not None:
            # The existing list merges www and numbered lineages into one row.
            # Keep each hidden lineage visible under its exact name.
            row["orphan_certificates"].append(entry)
        else:
            new_row = {
                "domain": name,
                "active": True,
                "type": "Let's Encrypt",
                "expiry": entry["expiry"],
                "orphan": True,
                "orphan_certificates": [entry],
                "can_delete": bool(is_admin),
            }
            rows.append(new_row)
            by_domain[name] = new_row

    return {"rows": rows, "warning": warning}


def delete_orphan_certificate(name: str) -> dict:
    if not valid_lineage_name(name):
        raise CertificateDeleteError("Tên chứng chỉ không hợp lệ. / Invalid certificate name.", 400)
    if logic.IS_WINDOWS:
        raise CertificateDeleteError("Deleting certificates is not supported on Windows.", 400)

    with _DELETE_LOCK:
        directory = logic.LETSENCRYPT_LIVE / name
        if directory.is_symlink():
            raise CertificateDeleteError(
                "Thư mục chứng chỉ là liên kết không an toàn. / Certificate directory is an unsafe symbolic link.",
                400,
            )
        if name not in _lineages():
            raise CertificateDeleteError(
                f"Không tìm thấy chứng chỉ Let's Encrypt {name}. / Let's Encrypt certificate {name} was not found.",
                404,
            )
        try:
            referenced = active_referenced_lineages()
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            raise CertificateDeleteError(
                "Không thể kiểm tra cấu hình Nginx; chưa xóa chứng chỉ. / "
                f"Could not inspect Nginx configuration; certificate was not deleted. ({exc})",
                409,
            ) from exc
        if name in referenced:
            raise CertificateDeleteError(
                f"Chứng chỉ {name} đang được Nginx sử dụng; không thể xóa. / "
                f"Certificate {name} is used by Nginx and cannot be deleted.",
                409,
            )
        if not shutil.which("certbot"):
            raise CertificateDeleteError("Certbot CLI is not installed on this server.", 400)
        result = logic._certbot(["delete", "--cert-name", name, "--non-interactive"])
        if result.returncode != 0:
            raise CertificateDeleteError(
                f"Certbot deletion failed: {result.stderr or result.stdout}",
                400,
            )
        return {
            "status": "success",
            "message": f"Đã xóa chứng chỉ {name}. / Deleted certificate {name}.",
        }
