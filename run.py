import sys
import os

# Ensure the root of the project is in PYTHONPATH
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

os.environ.setdefault('SEBN_HTTP', '1')
os.environ.setdefault('SEBN_HTTPS', '1')
from web_portal.app import app
from core.ssl_helper import get_local_ip, run_dual_protocol_server

if __name__ == '__main__':
    http_port = int(os.environ.get('HTTP_PORT', os.environ.get('PORT', 5000)))
    https_port = int(os.environ.get('HTTPS_PORT', 5443))
    enable_http = os.environ.get('SEBN_HTTP', '1').lower() not in ('0', 'false', 'no')
    enable_https = os.environ.get('SEBN_HTTPS', '1').lower() not in ('0', 'false', 'no')
    ip = get_local_ip()

    if enable_https and not enable_http:
        app.config['SESSION_COOKIE_SECURE'] = True

    print("=" * 60)
    print("  SEBN-TN Maintenance Suite — Portail Unifié (HTTP + HTTPS)")
    print("=" * 60)
    if enable_http:
        print(f"  HTTP  Local:   http://localhost:{http_port}")
        print(f"  HTTP  Réseau:  http://{ip}:{http_port}")
    if enable_https:
        print(f"  HTTPS Local:   https://localhost:{https_port}")
        print(f"  HTTPS Réseau:  https://{ip}:{https_port}")
    print("=" * 60)

    run_dual_protocol_server(
        app,
        http_port=http_port,
        https_port=https_port,
        enable_http=enable_http,
        enable_https=enable_https,
    )
