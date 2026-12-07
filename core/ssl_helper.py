"""
ssl_helper.py
=============
Generates and reuses a persistent self-signed X.509 certificate for local/LAN HTTPS
and provides a shared dual-protocol (HTTP + HTTPS) Werkzeug server runner.
"""

import datetime
import ipaddress
import os
import socket
import ssl
import threading
import time
from typing import List, Optional, Tuple, Union


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _cert_needs_regeneration(cert_path: str, expected_lan_ip: str) -> bool:
    """Return True if existing cert is unreadable, expired, lacks SERVER_AUTH/::1, or changed LAN IP."""
    try:
        from cryptography import x509
        from cryptography.hazmat.backends import default_backend
        from cryptography.x509.oid import ExtendedKeyUsageOID

        with open(cert_path, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read(), default_backend())

        now = datetime.datetime.now(datetime.timezone.utc)
        not_after = cert.not_valid_after_utc if hasattr(cert, "not_valid_after_utc") else cert.not_valid_after.replace(tzinfo=datetime.timezone.utc)
        if not_after <= now + datetime.timedelta(days=30):
            return True

        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        if ExtendedKeyUsageOID.SERVER_AUTH not in eku:
            return True

        cert.extensions.get_extension_for_class(x509.KeyUsage)

        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        ip_strs = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
        if "127.0.0.1" not in ip_strs or "::1" not in ip_strs:
            return True
        if expected_lan_ip and expected_lan_ip != "127.0.0.1" and expected_lan_ip not in ip_strs:
            return True

        return False
    except Exception:
        return True


def ensure_ssl_certs(cert_dir: Optional[str] = None) -> Union[Tuple[str, str], str]:
    """
    Ensures a persistent (cert.pem, key.pem) pair exists with KeyUsage, SERVER_AUTH EKU,
    and SANs for localhost, 127.0.0.1, ::1, hostname, and LAN IP.
    Falls back to Werkzeug 'adhoc' on error.
    """
    env_cert = os.environ.get("SEBN_CERT_FILE", "").strip()
    env_key = os.environ.get("SEBN_KEY_FILE", "").strip()
    if env_cert and env_key and os.path.isfile(env_cert) and os.path.isfile(env_key):
        return (env_cert, env_key)

    if not cert_dir:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cert_dir = os.path.join(project_root, "certs")

    os.makedirs(cert_dir, exist_ok=True)
    cert_path = os.path.join(cert_dir, "cert.pem")
    key_path = os.path.join(cert_dir, "key.pem")
    lan_ip = get_local_ip()

    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        if os.path.getsize(cert_path) > 0 and os.path.getsize(key_path) > 0:
            if not _cert_needs_regeneration(cert_path, lan_ip):
                return (cert_path, key_path)

    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        hostname = socket.gethostname()

        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, "TN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SEBN-TN Maintenance System"),
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        ])

        san_entries = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            x509.IPAddress(ipaddress.ip_address("::1")),
        ]
        if hostname and hostname.lower() != "localhost":
            san_entries.append(x509.DNSName(hostname))
        try:
            ip_obj = ipaddress.ip_address(lan_ip)
            if str(ip_obj) not in ("127.0.0.1", "::1"):
                san_entries.append(x509.IPAddress(ip_obj))
        except ValueError:
            pass

        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=True,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )

        with open(key_path, "wb") as f:
            f.write(
                key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.TraditionalOpenSSL,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))

        return (cert_path, key_path)
    except Exception:
        return "adhoc"


def build_ssl_context(cert_pair: Union[Tuple[str, str], str]) -> Union[ssl.SSLContext, str]:
    """Build a TLS server SSLContext from (cert_path, key_path) or return 'adhoc'."""
    if isinstance(cert_pair, tuple) and len(cert_pair) == 2:
        cert_path, key_path = cert_pair
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        return ctx
    return cert_pair


def create_servers(
    app,
    http_port: int = 5000,
    https_port: int = 5443,
    enable_http: bool = True,
    enable_https: bool = True,
    host: str = "0.0.0.0",
    bind_ipv6_localhost: bool = True,
) -> List[Tuple[str, object]]:
    """
    Create Werkzeug servers for HTTP and/or HTTPS (IPv4 + best-effort IPv6 ::1).
    Returns list of (label, server) tuples.
    """
    from werkzeug.serving import make_server

    servers: List[Tuple[str, object]] = []
    hosts = [host]
    if bind_ipv6_localhost and host == "0.0.0.0":
        hosts.append("::1")

    if enable_http:
        for idx, bind_host in enumerate(hosts):
            try:
                srv = make_server(bind_host, http_port, app, threaded=True)
                servers.append((f"http:{bind_host}:{http_port}", srv))
            except OSError:
                if idx == 0:
                    raise

    if enable_https:
        cert_pair = ensure_ssl_certs()
        ssl_ctx = build_ssl_context(cert_pair)
        for idx, bind_host in enumerate(hosts):
            try:
                srv = make_server(bind_host, https_port, app, threaded=True, ssl_context=ssl_ctx)
                servers.append((f"https:{bind_host}:{https_port}", srv))
            except OSError:
                if idx == 0:
                    raise

    return servers


def run_dual_protocol_server(
    app,
    http_port: int = 5000,
    https_port: int = 5443,
    enable_http: bool = True,
    enable_https: bool = True,
    host: str = "0.0.0.0",
) -> None:
    """Start HTTP and/or HTTPS Werkzeug listeners in parallel and block until interrupted."""
    servers = create_servers(
        app,
        http_port=http_port,
        https_port=https_port,
        enable_http=enable_http,
        enable_https=enable_https,
        host=host,
    )
    if not servers:
        raise RuntimeError("No HTTP or HTTPS server listeners were enabled.")

    threads = []
    for label, srv in servers:
        t = threading.Thread(target=srv.serve_forever, name=f"sebn-{label}", daemon=True)
        t.start()
        threads.append(t)

    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for _, srv in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
