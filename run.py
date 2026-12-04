import sys
import os
import socket

# Ensure the root of the project is in PYTHONPATH
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

os.environ.setdefault('SEBN_HTTPS', '1')
from web_portal.app import app
from core.ssl_helper import ensure_ssl_certs

def get_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except:
        return "localhost"

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    ip = get_ip()
    use_https = os.environ.get('SEBN_HTTPS', '1').lower() not in ('0', 'false', 'no')
    ssl_ctx = ensure_ssl_certs() if use_https else None
    scheme = 'https' if ssl_ctx else 'http'
    if ssl_ctx:
        app.config['SESSION_COOKIE_SECURE'] = True

    print("=" * 60)
    print(f"  SEBN-TN Maintenance Suite — Portail Unifié ({scheme.upper()})")
    print("=" * 60)
    print(f"  Port:     {port}")
    print(f"  Local:    {scheme}://localhost:{port}")
    print(f"  Réseau:   {scheme}://{ip}:{port}")
    print("=" * 60)
    
    # Run the application
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True, ssl_context=ssl_ctx)
