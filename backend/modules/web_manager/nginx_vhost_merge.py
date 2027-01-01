"""Build a restored Nginx vhost that keeps the backup's custom rules.

The backup vhost is parsed with a small brace/quote/comment-aware tokenizer
(no shell). Server identity (listen, server_name, root) and TLS/Certbot lines
are replaced by this server's values; custom rules are copied verbatim.
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Node:
    name: str
    args: List[str] = field(default_factory=list)
    start: int = 0
    end: int = 0
    open_brace: int = -1
    children: Optional[List["Node"]] = None


def tokenize(text: str) -> List[Tuple[str, str, int, int]]:
    """Return (kind, value, start, end); kind is word, '{', '}' or ';'. Comments are skipped."""
    out: List[Tuple[str, str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
        elif ch == "#":
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif ch in "{};":
            out.append((ch, ch, i, i + 1))
            i += 1
        else:
            j = i
            buf: List[str] = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if c in "\"'":
                    j += 1
                    while j < n and text[j] != c:
                        if text[j] == "\\" and j + 1 < n:
                            buf.append(text[j + 1])
                            j += 2
                        else:
                            buf.append(text[j])
                            j += 1
                    j += 1
                    continue
                if c.isspace() or c in ";{}":
                    break
                if c == "#" and not buf:
                    break
                buf.append(c)
                j += 1
            if j == i:
                j = i + 1
            out.append(("word", "".join(buf), i, j))
            i = j
    return out


def parse(text: str) -> Tuple[List[Node], bool]:
    root: List[Node] = []
    stack: List[List[Node]] = [root]
    open_nodes: List[Node] = []
    words: List[Tuple[str, str, int, int]] = []
    balanced = True
    for kind, value, start, end in tokenize(text):
        if kind == "word":
            words.append((value, start, end))
            continue
        if kind == "}":
            if len(stack) > 1:
                stack.pop()
                open_nodes.pop().end = end
            else:
                balanced = False
            words = []
            continue
        if not words:
            if kind == "{":
                balanced = False
            continue
        node = Node(name=words[0][0], args=[w[0] for w in words[1:]], start=words[0][1], end=end)
        stack[-1].append(node)
        if kind == "{":
            node.children = []
            node.open_brace = start
            stack.append(node.children)
            open_nodes.append(node)
        words = []
    if len(stack) > 1 or words:
        balanced = False
    return root, balanced


def _servers(nodes: List[Node]) -> List[Node]:
    found: List[Node] = []
    for node in nodes:
        if node.name == "server" and node.children is not None:
            found.append(node)
        elif node.children is not None:
            found.extend(_servers(node.children))
    return found


def _is_redirect_return(node: Node) -> bool:
    if node.name != "return" or not node.args:
        return False
    target = node.args[1] if len(node.args) > 1 else ""
    return node.args[0] in ("301", "302", "307", "308") and target.startswith("https://")


def _is_redirect_if(node: Node) -> bool:
    if node.name != "if" or node.children is None:
        return False
    return bool(node.children) and all(_is_redirect_return(c) for c in node.children)


def _is_pure_redirect_server(server: Node) -> bool:
    meaningful = [k for k in (server.children or []) if k.name not in ("listen", "server_name")]
    if not meaningful:
        return False
    return all(_is_redirect_return(k) or _is_redirect_if(k) for k in meaningful)


def pick_main_server(servers: List[Node]) -> Optional[Node]:
    candidates = [s for s in servers if not _is_pure_redirect_server(s)]
    if not candidates:
        return None

    def score(s: Node) -> int:
        kids = s.children or []
        sc = 4 if any(k.name == "root" for k in kids) else 0
        return sc + sum(1 for k in kids if k.name == "location")

    return max(candidates, key=score)


def _line_of(text: str, pos: int) -> str:
    ls = text.rfind("\n", 0, pos) + 1
    le = text.find("\n", pos)
    return text[ls: le if le >= 0 else len(text)]


def _include_exists(path: str, conf_dir: str) -> bool:
    full = path if path.startswith("/") else os.path.join(conf_dir, path)
    if any(c in full for c in "*?["):
        return bool(glob.glob(full))
    return os.path.exists(full)


@dataclass
class MergeResult:
    ok: bool
    text: str
    custom_detected: bool
    kept: List[str] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)
    changed: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "vhost": self.text,
            "custom_detected": self.custom_detected,
            "kept": self.kept,
            "dropped": self.dropped,
            "changed": self.changed,
            "notes": self.notes,
            "reason": self.reason,
        }


def _snippet(text: str, node: Node, limit: int = 140) -> str:
    raw = " ".join(text[node.start:node.end].split())
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def _is_php_location(node: Node) -> bool:
    if node.name != "location" or node.children is None:
        return False
    joined = " ".join(node.args)
    return ".php" in joined and "uploads" not in joined and not joined.startswith("/")


_DOT_RE = re.compile(r"(location\s+~\*?\s+)[\x27\x22]?/\\\.[\x27\x22]?\s*\{")
_STD_LOCATION = re.compile(r"^location\s+(/|~\s+\\\.php\$|~\s+/\\\.ht|~\s+/\\\.\\(\?!well-known\\))\s*\{")


def build_merged_vhost(
    source: str,
    *,
    header_lines: List[str],
    template_text: str,
    template_php_block: str,
    php_socket: Optional[str],
    site_type: str,
    conf_dir: str = "/etc/nginx",
    fastcgi_php_snippet: str = "/etc/nginx/snippets/fastcgi-php.conf",
) -> MergeResult:
    if not (source or "").strip():
        return MergeResult(False, template_text, False, reason="The backup has no Nginx vhost.")
    tree, balanced = parse(source)
    if not balanced:
        return MergeResult(False, template_text, False, reason="The backup vhost could not be parsed (unbalanced braces).")
    servers = _servers(tree)
    main = pick_main_server(servers)
    if main is None:
        return MergeResult(False, template_text, False, reason="The backup vhost has no main server block.")

    res = MergeResult(True, "", False)
    body: List[str] = []
    flags = {"php": False, "uploads": False, "dot": False}

    def render(node: Node, indent: str, top: bool) -> Optional[str]:
        name = node.name
        label = _snippet(source, node)
        if top and name in ("listen", "server_name"):
            res.dropped.append(label + " (replaced by this server's " + name + ")")
            return None
        if top and name == "root":
            res.dropped.append(label + " (replaced by the target document root)")
            return None
        if name.startswith("ssl_"):
            res.dropped.append(label + " (SSL is managed by SSL Manager)")
            return None
        if "managed by Certbot" in _line_of(source, node.start):
            res.dropped.append(label + " (managed by Certbot)")
            return None
        if top and (_is_redirect_if(node) or _is_redirect_return(node)):
            res.dropped.append(label + " (HTTPS redirect)")
            return None
        snippet_include = name == "include" and node.args and node.args[0] in (
            "snippets/fastcgi-php.conf", "/etc/nginx/snippets/fastcgi-php.conf")
        if name == "include" and node.args and not snippet_include:
            inc = node.args[0]
            if "letsencrypt" in inc or "certbot" in inc.lower():
                res.dropped.append(label + " (Certbot include)")
                return None
            if not _include_exists(inc, conf_dir):
                res.dropped.append(label + " (file missing on this server)")
                res.notes.append("Skipped include '" + inc + "' because it does not exist on this server.")
                return None
        if name == "auth_basic_user_file" and node.args and not os.path.exists(node.args[0]):
            res.dropped.append(label + " (file missing on this server)")
            res.notes.append("Skipped auth_basic_user_file '" + node.args[0] + "' because it does not exist on this server.")
            return None

        if node.children is None:
            raw = source[node.start:node.end]
            if name == "fastcgi_pass" and php_socket:
                new = "fastcgi_pass unix:" + php_socket + ";"
                if raw != new:
                    res.changed.append(raw + " -> " + new)
                return indent + new
            return indent + raw

        if _is_php_location(node):
            flags["php"] = True
            uses_snippet = any(
                c.name == "include" and c.args and c.args[0].endswith("snippets/fastcgi-php.conf")
                for c in node.children
            )
            if uses_snippet and not os.path.exists(fastcgi_php_snippet):
                res.changed.append(label + ": snippets/fastcgi-php.conf is missing here, used this server's PHP block")
                return "\n".join(indent + ln if ln.strip() else ln for ln in template_php_block.strip("\n").splitlines())
        if name == "location":
            sig = source[node.start:node.open_brace]
            if "uploads" in sig and "php" in sig:
                flags["uploads"] = True
            if "/\\." in sig:
                flags["dot"] = True

        inner: List[str] = []
        for child in node.children:
            piece = render(child, indent + "    ", False)
            if piece is not None:
                inner.append(piece)
        head = source[node.start:node.open_brace].rstrip()
        return "\n".join([indent + head + " {"] + inner + [indent + "}"])

    for child in main.children or []:
        piece = render(child, "    ", True)
        if piece is not None:
            body.append(piece)
            res.kept.append(_snippet(source, child))

    for s in servers:
        if s is not main:
            kind = "HTTP to HTTPS redirect" if _is_pure_redirect_server(s) else "secondary"
            res.dropped.append("server block (" + kind + ")")

    extra: List[str] = []
    if site_type == "wordpress" and not flags["uploads"]:
        extra.append("    location ~* /wp-content/uploads/.*\\.php$ {\n        deny all;\n    }")
        res.changed.append("Added: deny PHP execution in wp-content/uploads")
    if not flags["dot"]:
        extra.append("    location ~ /\\.(?!well-known) {\n        deny all;\n    }")
        res.changed.append("Added: deny dotfiles except /.well-known")
    if php_socket and not flags["php"] and site_type in ("wordpress", "php", "laravel"):
        extra.append("\n".join("    " + ln if ln.strip() else ln for ln in template_php_block.strip("\n").splitlines()))
        res.changed.append("Added: this server's PHP handler (backup had none)")

    # Regex locations match in file order, so the uploads PHP deny must come
    # before the generic PHP handler or it would never be reached.
    php_idx = next((i for i, piece in enumerate(body) if piece.lstrip().startswith("location ~ ") and ".php$" in piece.split("{", 1)[0] and "uploads" not in piece.split("{", 1)[0]), None)
    up_idx = next((i for i, piece in enumerate(body) if piece.lstrip().startswith("location") and "uploads" in piece.split("{", 1)[0] and "php" in piece.split("{", 1)[0]), None)
    if php_idx is not None and up_idx is not None and up_idx > php_idx:
        block = body.pop(up_idx)
        body.insert(php_idx, block)
        res.changed.append("Moved the wp-content/uploads PHP deny above the PHP handler so it takes effect")
    elif php_idx is not None and up_idx is None and extra and extra[0].lstrip().startswith("location ~* /wp-content/uploads"):
        body.insert(php_idx, extra.pop(0))

    fixed: List[str] = []
    for piece in body:
        def _relax(mm):
            head = mm.group(0)[:-1]
            head = re.sub(r"/\\\.\s*$", "/\\.(?!well-known)", head.rstrip())
            return head + " {"
        new_piece, count = _DOT_RE.subn(_relax, piece)
        if count:
            res.changed.append("location ~ /\\. -> location ~ /\\.(?!well-known) (keeps ACME /.well-known reachable)")
        fixed.append(new_piece)

    res.text = "server {\n" + "\n".join(header_lines) + "\n\n" + "\n\n".join(fixed + extra) + "\n}\n"

    custom = False
    for k in res.kept:
        first = k.split(" ", 1)[0]
        if first == "location":
            head = " ".join(k.split("{", 1)[0].split())
            if head not in ("location /", "location ~ \\.php$", "location ~ /\\.ht", "location ~ /\\.(?!well-known)", "location ~ /\\."):
                custom = True
                custom = True
        elif first not in ("index", "client_max_body_size", "charset", "access_log", "error_log"):
            custom = True
    res.custom_detected = custom
    return res
