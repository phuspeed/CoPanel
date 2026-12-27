"""Nginx ``server_name`` parsing in ssl_manager and web_manager.

Regression: ``proxy_ssl_server_name on;`` used to be read as a domain named
``on`` because the old regex had no boundary before ``server_name``.
"""
from pathlib import Path

import pytest

from modules.ssl_manager import logic as ssl_logic
from modules.web_manager import logic as web_logic

PROXY_VHOST = """server {
    listen 443 ssl;
    server_name copanel.io.vn;
    location / {
        proxy_pass https://127.0.0.1:8443;
        proxy_ssl_server_name on;
        proxy_ssl_name $host;
    }
}
server {
    listen 80;
    server_name copanel.io.vn;
    proxy_ssl_server_name off;
}
"""


def ssl_domains(tmp_path: Path, content: str, name: str = "site.conf"):
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return ssl_logic.SSLManager.extract_domains_from_nginx(p)


def web_domain(content: str) -> str:
    return web_logic.parse_nginx_config(content)["domain"]


def test_proxy_ssl_server_name_is_not_a_domain(tmp_path):
    assert ssl_domains(tmp_path, PROXY_VHOST) == ["copanel.io.vn"]
    assert web_domain(PROXY_VHOST) == "copanel.io.vn"


def test_proxy_ssl_server_name_only_falls_back_to_filename(tmp_path):
    content = "location / {\n    proxy_ssl_server_name on;\n    proxy_ssl_server_name off;\n}\n"
    assert ssl_domains(tmp_path, content, "proxy-only.conf") == ["proxy-only"]
    assert web_domain(content) == "unknown"


def test_commented_server_name_is_ignored(tmp_path):
    content = (
        "server {\n"
        "    # server_name commented.example.com;\n"
        "    server_name real.example.com; # server_name trailing.example.com;\n"
        "}\n"
    )
    assert ssl_domains(tmp_path, content) == ["real.example.com"]
    assert web_domain(content) == "real.example.com"


def test_multiple_names_on_one_directive(tmp_path):
    content = "server {\n    listen 80;\n    server_name example.com www.example.com;\n}\n"
    assert ssl_domains(tmp_path, content) == ["example.com", "www.example.com"]
    assert web_domain(content) == "example.com www.example.com"


def test_inline_server_block(tmp_path):
    content = "server { listen 80; server_name inline.example.com; }\n"
    assert ssl_domains(tmp_path, content) == ["inline.example.com"]
    assert web_domain(content) == "inline.example.com"


@pytest.mark.parametrize("token", ["$host", "~^sub\\.", "_", "default", "localhost", "on", "off"])
def test_non_domain_tokens_are_skipped(tmp_path, token):
    content = (
        "server {\n    listen 80;\n    server_name " + token + ";\n}\n"
        "server {\n    server_name good.example.com;\n}\n"
    )
    assert ssl_domains(tmp_path, content) == ["good.example.com"]
    assert web_domain(content) == "good.example.com"


def test_mixed_tokens_and_quotes(tmp_path):
    content = "server {\n    server_name \"Quoted.Example.com\" $host ~^re\\.example\\.com _ default;\n}\n"
    assert ssl_domains(tmp_path, content) == ["quoted.example.com"]
    assert web_domain(content) == "quoted.example.com"


def test_duplicates_removed_preserving_order(tmp_path):
    content = (
        "server { server_name b.example.com a.example.com; }\n"
        "server { server_name a.example.com c.example.com b.example.com; }\n"
    )
    assert ssl_domains(tmp_path, content) == ["b.example.com", "a.example.com", "c.example.com"]


def test_web_manager_keeps_root_parsing():
    content = "server {\n    proxy_ssl_server_name on;\n    server_name root.example.com;\n    root /var/www/root;\n}\n"
    assert web_logic.parse_nginx_config(content) == {"domain": "root.example.com", "root": "/var/www/root"}
