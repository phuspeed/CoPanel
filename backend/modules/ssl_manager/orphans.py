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


def _nginx_binary() -> Optional[str]:
    found = shutil.which("nginx")
    if found:
        return found
    for candidate in (
        "/usr/sbin/nginx", "/usr/bin/nginx", "/usr/local/sbin/nginx",
        "/usr/local/nginx/sbin/nginx", "/sbin/nginx",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _dump_nginx() -> Optional[List[str]]:
    """Return configurations dumped by Nginx, or None if Nginx is not installed."""
    binary = _nginx_binary()
    if not binary:
        return None
    main = NGINX_ROOT / "nginx.conf"
    try:
        result = logic.sysexec.run(
            [binary, "-T", "-c", str(main)],
            timeout=30,
            as_root=True,
        )
    except logic.sysexec.CommandError as exc:
        if not os.path.exists(binary):
            return None
        raise ValueError(f"Could not run nginx -T: {exc}") from exc

    if result.returncode != 0:
        raise ValueError(
            "nginx -T failed; the active configuration is uncertain. "
            + (result.stderr or "").strip()[-600:]
        )
    output = result.stdout
    if not isinstance(output, str) or not output.strip():
        raise ValueError("nginx -T returned no configuration.")

    headers = list(re.finditer(r"(?m)^# configuration file (.+):\r?$", output))
    if not headers or output[:headers[0].start()].strip():
        raise ValueError("nginx -T returned an unrecognized configuration dump.")
    first = headers[0].group(1)
    if not os.path.isabs(first):
        first = os.path.join(str(NGINX_ROOT), first)
    if os.path.realpath(first) != os.path.realpath(str(main)):
        raise ValueError("nginx -T dumped a different main configuration.")

    contents = []
    for index, header in enumerate(headers):
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(output)
        contents.append(output[header.end():stop])
    return contents


def _literal_references(content: str, names: List[str]) -> Set[str]:
    """Find literal certificate paths independently of directive tokenization."""
    live = str(logic.LETSENCRYPT_LIVE)
    archive = str(logic.LETSENCRYPT_LIVE.parent / "archive")
    bases = set()
    for base in (live, archive):
        bases.add(posixpath.normpath(base))
        bases.add(os.path.realpath(base))

    # Ignore only standalone comment lines; inline references remain protected.
    text = "\n".join(
        "" if line.lstrip().startswith("#") else line
        for line in content.lstrip("\ufeff").splitlines()
    )
    text = re.sub(r"/{2,}", "/", text)
    found = set()
    for name in names:
        for base in bases:
            pattern = re.escape(base.rstrip("/") + "/" + name) + r"(?=$|[^A-Za-z0-9._-])"
            if re.search(pattern, text):
                found.add(name)
                break
    return found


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

    dumped = _dump_nginx()

    roots = [str(main)]
    # Also check the standard enabled locations conservatively.
    for directory, pattern in ((NGINX_ROOT / "sites-enabled", "*"), (NGINX_ROOT / "conf.d", "*.conf")):
        try:
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda e: e.name):
                    if not entry.name.startswith(".") and fnmatch.fnmatchcase(entry.name, pattern):
                        roots.append(str(directory / entry.name))
        except FileNotFoundError:
            if directory.is_symlink():
                raise ValueError(f"Broken Nginx configuration directory: {directory}")

    visited: Set[str] = set()
    referenced: Set[str] = set()

    def inspect(content: str, label: str, depth: int = 0, follow: bool = True):
        referenced.update(_literal_references(content, names))
        for directive in _directives(content.lstrip("\ufeff")):
            key, args = directive[0], directive[1:]
            if key == "include":
                if len(args) != 1 or "$" in args[0]:
                    raise ValueError(f"Unsupported Nginx include in {label}.")
                if follow:
                    for included in _expand_include(args[0]):
                        scan(included, depth + 1)
                continue
            is_cert = (
                key in _CERT_DIRECTIVES
                or key.endswith(("_certificate", "_certificate_key", "_crl"))
                or ("certificate" in key and not key.endswith(("_verify", "_verification")))
                or key.endswith("_key") and key.startswith(("ssl", "proxy_ssl", "grpc_ssl", "uwsgi_ssl"))
            )
            if is_cert and not args:
                raise ValueError(f"Missing certificate path in {label}.")
            for arg in args:
                direct = (
                    str(logic.LETSENCRYPT_LIVE) in arg
                    or str(logic.LETSENCRYPT_LIVE.parent / "archive") in arg
                )
                indirect = False
                if not is_cert and not direct and "/" in arg and "$" not in arg and "\x00" not in arg:
                    try:
                        candidate = _absolute(arg)
                        resolved = os.path.realpath(candidate)
                        for base in (
                            str(logic.LETSENCRYPT_LIVE),
                            str(logic.LETSENCRYPT_LIVE.parent / "archive"),
                        ):
                            if _under(resolved, os.path.realpath(base)):
                                indirect = True
                    except (OSError, ValueError):
                        raise
                if not is_cert and not direct and not indirect:
                    continue
                if arg.startswith("data:"):
                    continue
                if is_cert and "$" in arg:
                    prefix = arg.split("$", 1)[0]
                    live = str(logic.LETSENCRYPT_LIVE)
                    archive = str(logic.LETSENCRYPT_LIVE.parent / "archive")
                    normalized = _absolute(prefix) if prefix else ""
                    fixed_lineage_root = any(
                        prefix.startswith("/")
                        and (
                            _under(normalized, posixpath.normpath(base))
                            or _under(normalized, os.path.realpath(base))
                        )
                        for base in (live, archive)
                    )
                    if not fixed_lineage_root:
                        raise ValueError(
                            f"Dynamic certificate path in {label}; cannot determine which certificates Nginx uses."
                        )
                for name in names:
                    if name not in referenced and _matches_lineage(arg, name):
                        referenced.add(name)

    def scan(path: str, depth: int = 0):
        if depth > 64:
            raise ValueError("Nginx include nesting is too deep.")
        resolved = os.path.realpath(path)
        if resolved in visited:
            return
        visited.add(resolved)
        content = Path(path).read_text(encoding="utf-8-sig")
        inspect(content, path, depth)

    if dumped is not None:
        for content in dumped:
            inspect(content, "nginx -T", follow=True)

    for root in roots:
        scan(root)
    return referenced


def certificate_list(is_admin: bool) -> dict:
    rows = [dict(row) for row in logic.SSLManager.get_certificates()]
    warning = None
    lineages: List[str] = []
    referenced: Set[str] = set()
    try:
        lineages = _lineages()
        if lineages:
            referenced = _validated_references(active_referenced_lineages(lineages))
    except Exception as exc:
        referenced = set()
        warning = (
            "Không thể kiểm tra cấu hình Nginx nên không thể xóa chứng chỉ. / "
            f"Could not inspect Nginx configuration; certificate deletion is disabled. ({exc})"
        )
        # Keep certificates visible even when their usage cannot be determined.
        try:
            lineages = _lineages()
        except Exception:
            lineages = []

    def grouped(name: str) -> str:
        d = name.lower()
        if d.endswith(".conf"):
            d = d[:-5]
        d = re.sub(r"^(www\.|\*\.)", "", d)
        return re.sub(r"-\d+$", "", d)

    live = logic.LETSENCRYPT_LIVE
    lineage_set = set(lineages)
    result: List[dict] = []
    shown: Set[str] = set()

    def lineage_row(name: str, base: Optional[dict] = None) -> dict:
        directory = live / name
        certificate = directory / "fullchain.pem"
        if not certificate.is_file():
            certificate = directory / "cert.pem"
        if base is not None:
            row = dict(base)
            expiry = row.get("expiry", "N/A")
            if row.get("type") != "Let's Encrypt" or not row.get("active"):
                expiry = logic.SSLManager.get_cert_expiry(certificate)
        else:
            expiry = logic.SSLManager.get_cert_expiry(certificate)
            row = {}
        row.update({
            "domain": name,
            "lineage": name,
            "active": True,
            "type": "Let's Encrypt",
            "expiry": expiry,
            "orphan": False,
            "orphan_certificates": [],
            "can_delete": bool(is_admin),
        })
        if base is None and any(
            other["domain"] == grouped(name) and (other["domain"] != name)
            for other in rows
        ):
            row["separate_certificate"] = True
        if warning:
            row["usage"] = "unknown"
        elif name in referenced:
            row["usage"] = "in_use"
        else:
            row["usage"] = "unused"
            row["orphan"] = True
            row["orphan_certificates"] = [{
                "name": name,
                "is_primary": True,
                "expiry": expiry,
            }]
            if directory.is_symlink():
                row["can_delete"] = False
        shown.add(name)
        return row

    for row in rows:
        domain = row["domain"]
        if domain in shown:
            continue
        if domain in lineage_set:
            result.append(lineage_row(domain, row))
        else:
            related = [name for name in lineages if grouped(name) == domain]
            if not related or row.get("type") == "Custom":
                row["orphan"] = False
                row["orphan_certificates"] = []
                row["can_delete"] = bool(is_admin)
                result.append(row)
                shown.add(domain)
        for name in lineages:
            if name not in shown and grouped(name) == domain:
                result.append(lineage_row(name))

    for name in lineages:
        if name not in shown:
            result.append(lineage_row(name))

    return {"rows": result, "warning": warning}


def _validated_references(referenced) -> Set[str]:
    if not isinstance(referenced, (set, frozenset)) or any(
        not isinstance(name, str) for name in referenced
    ):
        raise ValueError("Nginx certificate usage detection returned an invalid result.")
    return set(referenced)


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
            referenced = _validated_references(active_referenced_lineages())
        except Exception as exc:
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
