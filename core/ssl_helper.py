"""
ssl_helper.py
=============
Generates and reuses a persistent self-signed X.509 certificate for local/LAN HTTPS
so SEBN-TN Maintenance Portal launches over HTTPS out of the box.
"""

import datetime
import ipaddress
import os
import socket
from typing import Optional, Tuple, Union


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def ensure_ssl_certs(cert_dir: Optional[str] = None) -> Union[Tuple[str, str], str]:
    """
    Ensures a persistent (cert.pem, key.pem) pair exists with SANs for localhost,
    127.0.0.1, hostname, and LAN IP. Falls back to Werkzeug 'adhoc' on error.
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

    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        if os.path.getsize(cert_path) > 0 and os.path.getsize(key_path) > 0:
            return (cert_path, key_path)

    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        lan_ip = get_local_ip()
        hostname = socket.gethostname()

        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COUNTRY_NAME, "TN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SEBN-TN Maintenance System"),
            x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        ])

        san_entries = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
        if hostname and hostname.lower() != "localhost":
            san_entries.append(x509.DNSName(hostname))
        try:
            ip_obj = ipaddress.ip_address(lan_ip)
            if str(ip_obj) != "127.0.0.1":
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
