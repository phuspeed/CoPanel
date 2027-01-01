"""DNS filtering prevents one missing alias from blocking certificate issuance."""
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from modules.ssl_manager import logic as ssl_logic
from modules.ssl_manager.logic import SSLManager
from tests.test_ssl_vhost_domains import domains_of, env  # noqa: F401


@pytest.fixture
def dns(env, monkeypatch):
    state = SimpleNamespace(missing=set(), lookups=[], temporary=set())

    def resolve(host, port, *args, **kwargs):
        state.lookups.append(host)
        if host in state.missing:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        if host in state.temporary:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        # Cloudflare proxy addresses are valid for HTTP-01.
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.21.0.1", 0))]

    monkeypatch.setattr(ssl_logic, "socket", SimpleNamespace(
        getaddrinfo=resolve, SOCK_STREAM=socket.SOCK_STREAM,
    ))
    return state


@pytest.mark.parametrize("entered", ["copanel.io.vn", "www.copanel.io.vn"])
def test_issue_skips_only_unresolved_extra_alias(env, dns, entered):
    env.write_vhost(
        "server { listen 80; server_name copanel.io.vn www.copanel.io.vn alias.copanel.io.vn; }",
        filename="copanel.io.vn.conf",
    )
    skipped = "alias.copanel.io.vn"
    dns.missing.add(skipped)
    result = SSLManager.issue_certbot(entered, "admin@copanel.io.vn")
    assert result["status"] == "success", result
    expected = [entered, *[n for n in ["copanel.io.vn", "www.copanel.io.vn"] if n != entered]]
    assert domains_of(env.calls[0]) == expected
    assert result["skipped_domains"] == [skipped]
    assert f"Bỏ qua {skipped} vì chưa có bản ghi DNS" in result["message"]


def test_issue_copanel_without_www_accepts_cloudflare_address(env, dns):
    env.write_vhost("server { listen 80; server_name copanel.io.vn www.copanel.io.vn; }")
    dns.missing.add("www.copanel.io.vn")
    result = SSLManager.issue_certbot("copanel.io.vn", "admin@copanel.io.vn")
    assert result["status"] == "success", result
    assert domains_of(env.calls[0]) == ["copanel.io.vn"]
    assert "Bỏ qua www.copanel.io.vn vì chưa có bản ghi DNS" in result["message"]


@pytest.mark.parametrize("entered", ["copanel.io.vn", "www.copanel.io.vn"])
def test_issue_fails_when_entered_name_does_not_resolve(env, dns, entered):
    vhost = env.write_vhost("server { listen 80; server_name copanel.io.vn www.copanel.io.vn; }")
    before = vhost.read_text()
    dns.missing.add(entered)
    result = SSLManager.issue_certbot(entered, "admin@copanel.io.vn")
    assert result["status"] == "error"
    assert f"Không thể phân giải DNS của {entered}" in result["message"]
    assert f"Could not resolve {entered}" in result["message"]
    assert env.calls == []
    assert vhost.read_text() == before


@pytest.mark.parametrize("mode", ["single", "all"])
def test_renewal_adds_only_resolvable_new_names(env, dns, mode):
    env.write_cert("copanel.io.vn", ["copanel.io.vn"])
    env.https_vhost(names="copanel.io.vn www.copanel.io.vn api.copanel.io.vn", cert="copanel.io.vn")
    dns.missing.add("www.copanel.io.vn")
    result = SSLManager.renew_domain("copanel.io.vn") if mode == "single" else SSLManager.renew_certificates()
    assert result["status"] == "success", result
    assert domains_of(env.calls[0]) == ["copanel.io.vn", "api.copanel.io.vn"]
    assert result["skipped_domains"] == ["www.copanel.io.vn"]


@pytest.mark.parametrize("mode", ["single", "forced", "all"])
def test_renewal_with_no_resolvable_additions_uses_plain_renew(env, dns, mode):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.https_vhost()
    dns.missing.add("www.phuchung.store")
    if mode == "all":
        result = SSLManager.renew_certificates()
        expected = [["renew", "--non-interactive"]]
    else:
        result = SSLManager.renew_domain("phuchung.store", force=mode == "forced")
        expected = [["renew", "--cert-name", "phuchung.store", "--non-interactive"] +
                    (["--force-renewal"] if mode == "forced" else [])]
    assert result["status"] == "success", result
    assert env.calls == expected
    assert "www.phuchung.store" in result["message"]


@pytest.mark.parametrize("mode", ["single", "all"])
def test_renewal_never_shrinks_existing_certificate(env, dns, mode):
    original = ["phuchung.store", "www.phuchung.store", "old.example.com"]
    env.write_cert("phuchung.store", original)
    env.https_vhost(names="phuchung.store www.phuchung.store api.phuchung.store")
    dns.temporary.add("www.phuchung.store")
    result = SSLManager.renew_domain("phuchung.store") if mode == "single" else SSLManager.renew_certificates()
    assert result["status"] == "success", result
    assert env.calls == ([["renew", "--cert-name", "phuchung.store", "--non-interactive"]]
                         if mode == "single" else [["renew", "--non-interactive"]])
    assert ssl_logic._certificate_sans("phuchung.store") == original
    assert "www.phuchung.store" in result["message"]


def test_reissue_does_not_remove_existing_unresolved_name(env, dns):
    original = ["phuchung.store", "www.phuchung.store"]
    env.write_cert("phuchung.store", original)
    env.https_vhost()
    dns.missing.add("www.phuchung.store")
    result = SSLManager.issue_certbot("phuchung.store", "admin@phuchung.store")
    assert result["status"] == "error"
    assert "keeping all existing names" in result["message"]
    assert env.calls == []
    assert ssl_logic._certificate_sans("phuchung.store") == original


def test_renewal_adds_alias_after_dns_is_created(env, dns):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.https_vhost()
    dns.missing.add("www.phuchung.store")
    assert SSLManager.renew_domain("phuchung.store")["status"] == "success"
    dns.missing.clear()
    env.calls.clear()
    assert SSLManager.renew_domain("phuchung.store")["status"] == "success"
    assert domains_of(env.calls[0]) == ["phuchung.store", "www.phuchung.store"]


def test_dns_timeout_is_bounded_and_skips_alias(env, monkeypatch):
    env.write_vhost()
    release = threading.Event()

    def resolve(host, *args, **kwargs):
        if host == "www.phuchung.store":
            release.wait(5)
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700::1", 0, 0, 0))]

    monkeypatch.setattr(ssl_logic, "socket", SimpleNamespace(getaddrinfo=resolve, SOCK_STREAM=socket.SOCK_STREAM))
    monkeypatch.setattr(ssl_logic, "DNS_TIMEOUT_SECONDS", 0.1)
    try:
        start = time.monotonic()
        result = SSLManager.issue_certbot("phuchung.store", "admin@phuchung.store")
        assert time.monotonic() - start < 2
        assert result["status"] == "success", result
        assert result["skipped_domains"] == ["www.phuchung.store"]
    finally:
        release.set()
