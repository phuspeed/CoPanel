"""Keep phpMyAdmin behind the same Nginx Basic Auth gate as the panel.

Nginx locations are siblings: auth written inside location / is not
inherited by the separate /phpmyadmin locations. Stdlib only, so the
installer can load this file before the Python virtual environment is ready.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

PMA_GATE_BEGIN = "# BEGIN COPANEL PHPMYADMIN GATE"
PMA_GATE_END = "# END COPANEL PHPMYADMIN GATE"

_LOCATION = re.compile(
    r"(?m)^([ \t]*)location\s+(?:=\s*|~\*?\s+|\^~\s+)?/phpmyadmin/?\s*\{"
)
_MANAGED = re.compile(
    r"(?m)^[ \t]*" + re.escape(PMA_GATE_BEGIN) + r"[ \t]*\n.*?"
    r"^[ \t]*" + re.escape(PMA_GATE_END) + r"[ \t]*(?:\n|$)",
    re.S,
)
_MAIN = re.compile(
    r"(?m)^[ \t]*# BEGIN COPANEL NGINX GATE[ \t]*\n(.*?)"
    r"^[ \t]*# END COPANEL NGINX GATE[ \t]*$",
    re.S,
)
_AUTH_LINE = re.compile(
    r"(?m)^[ \t]*(auth_basic|auth_basic_user_file)[ \t]+([^;\n]*);[ \t]*(?:#[^\n]*)?(?:\n|$)"
)


def _end(content: str, opening: int) -> int:
    depth = 0
    quote = ""
    comment = False
    escaped = False
    for i in range(opening, len(content)):
        c = content[i]
        if comment:
            if c == "\n":
                comment = False
            continue
        if escaped:
            escaped = False
            continue
        if c == "\\":
            escaped = True
            continue
        if quote:
            if c == quote:
                quote = ""
            continue
        if c in ("'", '"'):
            quote = c
        elif c == "#" and (i == 0 or content[i - 1].isspace()):
            comment = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
    raise ValueError("unbalanced braces in phpMyAdmin nginx config")


def sync_phpmyadmin_gate(content: str, htpasswd_path: Optional[str]) -> str:
    """Add (path given) or remove (None) gate auth on both phpMyAdmin locations.

    Nested locations inherit the auth from their parent location.
    """
    if htpasswd_path is not None:
        if not htpasswd_path or any(c in htpasswd_path for c in ";{}\r\n"):
            raise ValueError("invalid nginx gate password-file path")
    out = []
    cursor = 0
    for match in _LOCATION.finditer(content):
        if match.start() < cursor:
            continue
        opening = match.end() - 1
        closing = _end(content, opening)
        original = content[match.start():closing + 1]
        body_start = opening - match.start() + 1
        body = _MANAGED.sub("", original[body_start:])
        if PMA_GATE_BEGIN in body or PMA_GATE_END in body:
            raise ValueError("nginx config has incomplete phpMyAdmin gate markers")

        def remove_manual(m: re.Match) -> str:
            directive, value = m.group(1), m.group(2).strip()
            unquoted = value.strip("'\"")
            if htpasswd_path is not None:
                # Avoid duplicate directives and nested overrides, including
                # the manual workaround added before this fix.
                return ""
            if directive == "auth_basic" and unquoted == "CoPanel":
                return ""
            if directive == "auth_basic_user_file" and unquoted.endswith("/panel_access.htpasswd"):
                return ""
            return m.group(0)

        body = _AUTH_LINE.sub(remove_manual, body)
        if htpasswd_path is not None:
            indent = match.group(1) + "    "
            snippet = (
                f"{indent}{PMA_GATE_BEGIN}\n"
                f'{indent}auth_basic "CoPanel";\n'
                f"{indent}auth_basic_user_file {htpasswd_path};\n"
                f"{indent}{PMA_GATE_END}\n"
            )
            nl = body.find("\n")
            rest = body[:nl] if nl != -1 else body
            if nl != -1 and (not rest.strip() or rest.strip().startswith("#")):
                body = body[:nl + 1] + snippet + body[nl + 1:]
            else:
                body = "\n" + snippet + body
        out.append(content[cursor:match.start()])
        out.append(original[:body_start] + body)
        cursor = closing + 1
    out.append(content[cursor:])
    return "".join(out)


def saved_gate(store_path: Path, htpasswd_path: Path) -> Optional[str]:
    """Return the password-file path when saved settings enable the gate."""
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    gate = data.get("nginx_gate") or {}
    if isinstance(gate, dict) and gate.get("enabled") and htpasswd_path.is_file():
        return str(htpasswd_path)
    return None


def default_saved_gate() -> Optional[str]:
    override = os.environ.get("COPANEL_TEST_CONFIG_DIR", "").strip()
    directory = Path(override) if override else Path("/opt/copanel/config")
    return saved_gate(directory / "panel_settings.json", directory / "panel_access.htpasswd")


def effective_panel_gate(content: str, saved: Optional[str] = None) -> Optional[str]:
    """Use the live panel gate, or saved settings if the live gate was wiped."""
    match = _MAIN.search(content)
    if match:
        user_file = re.search(r"(?m)^[ \t]*auth_basic_user_file[ \t]+([^;\n]+);", match.group(1))
        if not user_file:
            raise ValueError("nginx panel gate has no auth_basic_user_file")
        return user_file.group(1).strip()
    if re.search(r"(?m)^[ \t]*# BEGIN COPANEL NGINX GATE[ \t]*$", content):
        raise ValueError("nginx config has incomplete panel gate markers")
    return saved
