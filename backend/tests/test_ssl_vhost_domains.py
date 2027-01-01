"""SSL Manager issues and renews one certificate for all names of an nginx vhost."""
import datetime
import subprocess
from types import SimpleNamespace

import pytest

from modules.ssl_manager import logic as ssl_logic
from modules.ssl_manager.logic import SSLManager


@pytest.fixture
def env(tmp_path, monkeypatch):
    sites = tmp_path / "sites-available"
    conf_d = tmp_path / "conf.d"
    live = tmp_path / "live"
    for d in (sites, conf_d, live):
        d.mkdir()

    monkeypatch.setattr(ssl_logic, "IS_WINDOWS", False)
    monkeypatch.setattr(ssl_logic, "LETSENCRYPT_LIVE", live)
    monkeypatch.setattr(
        "modules.web_manager.logic.get_nginx_paths",
        lambda: SimpleNamespace(sites_available=str(sites)),
    )

    # Redirect the module's /etc/nginx/conf.d lookup into the temporary directory.
    real_path = ssl_logic.Path

    def mapped_path(*args):
        if len(args) == 1 and str(args[0]) == "/etc/nginx/conf.d":
            return conf_d
        return real_path(*args)

    monkeypatch.setattr(ssl_logic, "Path", mapped_path)
    monkeypatch.setattr(ssl_logic.shutil, "which", lambda name: f"/usr/bin/{name}")

    calls = []
    reloads = []
    state = SimpleNamespace(fail=False)

    def fake_certbot(args, timeout=180):
        calls.append(list(args))
        if state.fail and args[0] == "certonly":
            return subprocess.CompletedProcess(args, 1, "", "challenge failed")
        if args[0] == "certonly":
            name = args[args.index("--cert-name") + 1] if "--cert-name" in args else args[args.index("-d") + 1]
            names = [args[i + 1] for i, a in enumerate(args) if a == "-d"]
            write_cert(name, names)
        return subprocess.CompletedProcess(args, 0, "", "")

    def write_cert(name, names):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=60))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .sign(key, hashes.SHA256())
        )
        (live / name).mkdir(exist_ok=True)
        (live / name / "fullchain.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    def write_vhost(text=None, filename="phuchung.store.conf", directory=None):
        path = (directory or sites) / filename
        if text is None:
            text = "server {\n    listen 80;\n    server_name phuchung.store www.phuchung.store;\n}\n"
        path.write_text(text, encoding="utf-8")
        return path

    def https_vhost(names="phuchung.store www.phuchung.store", cert="phuchung.store"):
        return write_vhost(
            f"server {{\n"
            f"    listen 443 ssl;\n"
            f"    ssl_certificate {live}/{cert}/fullchain.pem;\n"
            f"    ssl_certificate_key {live}/{cert}/privkey.pem;\n"
            f"    server_name {names};\n"
            f"}}\n"
            f"server {{\n"
            f"    listen 80;\n"
            f"    server_name {names};\n"
            f"    return 301 https://$host$request_uri;\n"
            f"}}\n"
        )

    monkeypatch.setattr(ssl_logic, "_certbot", fake_certbot)
    # Existing vhost tests assume every domain has DNS.
    from types import SimpleNamespace as _NS
    import socket
    monkeypatch.setattr(
        ssl_logic, "socket",
        _NS(getaddrinfo=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 0))],
            SOCK_STREAM=socket.SOCK_STREAM),
    )
    monkeypatch.setattr(ssl_logic, "_reload_nginx", lambda: reloads.append(True))
    return SimpleNamespace(
        sites=sites, conf_d=conf_d, live=live, calls=calls, reloads=reloads,
        state=state, write_cert=write_cert, write_vhost=write_vhost, https_vhost=https_vhost,
    )


def domains_of(call):
    return [call[i + 1] for i, arg in enumerate(call) if arg == "-d"]


def test_first_issue_includes_all_vhost_names_and_redirects_them(env):
    vhost = env.write_vhost()
    result = SSLManager.issue_certbot("phuchung.store", "admin@phuchung.store")

    assert result["status"] == "success", result
    assert env.calls == [[
        "certonly", "--nginx", "--cert-name", "phuchung.store", "--expand",
        "-d", "phuchung.store", "-d", "www.phuchung.store",
        "-m", "admin@phuchung.store", "--agree-tos", "--non-interactive",
    ]]
    text = vhost.read_text()
    assert "listen 443 ssl;" in text
    assert text.count("server_name phuchung.store www.phuchung.store;") == 2


@pytest.mark.parametrize("entered", ["phuchung.store", "www.phuchung.store"])
def test_issue_after_adding_www_expands_the_served_certificate(env, entered):
    env.write_cert("phuchung.store", ["phuchung.store"])
    vhost = env.https_vhost()
    before = vhost.read_text()

    result = SSLManager.issue_certbot(entered, "admin@phuchung.store")

    assert result["status"] == "success", result
    call = env.calls[0]
    assert call[call.index("--cert-name") + 1] == "phuchung.store"
    assert "--expand" in call
    assert domains_of(call) == ["phuchung.store", "www.phuchung.store"]
    assert vhost.read_text() == before
    assert sorted(p.name for p in env.live.iterdir()) == ["phuchung.store"]


def test_first_issue_from_www_configures_the_matching_vhost(env):
    vhost = env.write_vhost(filename="website.conf", directory=env.conf_d)
    assert SSLManager.find_nginx_vhost_path("www.phuchung.store") == vhost

    result = SSLManager.issue_certbot("www.phuchung.store", "admin@phuchung.store")

    assert result["status"] == "success", result
    assert set(domains_of(env.calls[0])) == {"phuchung.store", "www.phuchung.store"}
    assert "/etc/letsencrypt/live/www.phuchung.store/fullchain.pem" in vhost.read_text()


@pytest.mark.parametrize("entered", ["phuchung.store", "www.phuchung.store"])
def test_renew_expands_when_vhost_gained_a_name(env, entered):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.https_vhost(names="phuchung.store")
    env.https_vhost()

    result = SSLManager.renew_domain(entered)

    assert result["status"] == "success", result
    assert len(env.calls) == 1
    call = env.calls[0]
    assert call[:5] == ["certonly", "--nginx", "--cert-name", "phuchung.store", "--expand"]
    assert domains_of(call) == ["phuchung.store", "www.phuchung.store"]
    assert env.reloads == [True]

    # Once the certificate covers every name, normal renewal is used again.
    env.calls.clear()
    assert SSLManager.renew_domain(entered)["status"] == "success"
    assert env.calls == [["renew", "--cert-name", "phuchung.store", "--non-interactive"]]


def test_www_issue_and_renew_prefer_served_cert_over_unused_alias_cert(env):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.write_cert("www.phuchung.store", ["www.phuchung.store"])
    env.https_vhost()

    assert SSLManager.renew_domain("www.phuchung.store")["status"] == "success"
    assert SSLManager.issue_certbot("www.phuchung.store", "admin@phuchung.store")["status"] == "success"
    for call in env.calls:
        assert call[call.index("--cert-name") + 1] == "phuchung.store"
        assert domains_of(call) == ["phuchung.store", "www.phuchung.store"]


def test_existing_certificate_is_reused_when_vhost_has_no_ssl_yet(env):
    env.write_cert("phuchung.store", ["phuchung.store", "extra.example.com"])
    vhost = env.write_vhost()

    result = SSLManager.issue_certbot("www.phuchung.store", "admin@phuchung.store")

    assert result["status"] == "success"
    assert domains_of(env.calls[0]) == ["phuchung.store", "www.phuchung.store", "extra.example.com"]
    assert "/etc/letsencrypt/live/phuchung.store/fullchain.pem" in vhost.read_text()


def test_filters_non_http_names_comments_and_duplicates(env):
    env.write_vhost(
        "# server_name commented.example.com;\n"
        "server {\n"
        " listen 80;\n"
        " server_name example.com \"WWW.Example.com\" _ *.example.com .example.com"
        " ~^regex 192.0.2.1 [::1] $host localhost;\n"
        " proxy_ssl_server_name on;\n"
        "}\n"
        "server { listen 8080; server_name example.com alias.example.com; }\n"
    )
    result = SSLManager.issue_certbot("example.com", "admin@example.com")
    assert result["status"] == "success", result
    assert domains_of(env.calls[0]) == ["example.com", "www.example.com", "alias.example.com"]


def test_no_vhost_and_forced_renewal_keep_previous_behavior(env):
    assert SSLManager.issue_certbot("www.standalone.com", "admin@standalone.com")["status"] == "success"
    assert domains_of(env.calls[-1]) == ["www.standalone.com"]
    assert SSLManager.renew_domain("www.standalone.com", force=True)["status"] == "success"
    assert env.calls[-1] == [
        "renew", "--cert-name", "www.standalone.com", "--non-interactive", "--force-renewal",
    ]
    before = len(env.calls)
    assert SSLManager.issue_certbot("../../etc/passwd", "admin@example.com")["status"] == "error"
    assert len(env.calls) == before


def test_renew_all_expands_only_certificates_missing_names(env):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.https_vhost()
    env.write_cert("other.example.com", ["other.example.com"])
    env.write_vhost("server { listen 80; server_name other.example.com; }", filename="other.example.com.conf")

    result = SSLManager.renew_certificates()

    assert result["status"] == "success", result
    assert len(env.calls) == 2
    assert domains_of(env.calls[0]) == ["phuchung.store", "www.phuchung.store"]
    assert env.calls[1] == ["renew", "--non-interactive"]


def test_failed_expansion_keeps_certificate_and_renew_all_continues(env):
    env.write_cert("phuchung.store", ["phuchung.store"])
    vhost = env.https_vhost()
    before = vhost.read_text()
    env.state.fail = True

    result = SSLManager.renew_domain("phuchung.store")
    assert result["status"] == "error"
    assert "challenge failed" in result["message"]
    assert not env.reloads

    env.calls.clear()
    result = SSLManager.renew_certificates()
    assert result["status"] == "error"
    assert env.calls[-1] == ["renew", "--non-interactive"]
    assert ssl_logic._certificate_sans("phuchung.store") == ["phuchung.store"]
    assert vhost.read_text() == before


def test_renewal_does_not_expand_unused_certificate_replaced_by_custom_ssl(env):
    env.write_cert("phuchung.store", ["phuchung.store"])
    env.write_vhost(
        "server { listen 443 ssl; ssl_certificate /etc/nginx/ssl/phuchung.store/fullchain.pem; "
        "server_name phuchung.store www.phuchung.store; }"
    )
    assert SSLManager.renew_domain("phuchung.store")["status"] == "success"
    assert env.calls == [["renew", "--cert-name", "phuchung.store", "--non-interactive"]]
