"""Backend configuration: gateway settings from config.json, Supabase from env.

Secrets live in two places and NEVER in git:
  - config.json         : gateway host/credentials (gitignored)
  - environment / .env  : SUPABASE_URL, SUPABASE_SERVICE_KEY (gitignored)

The Supabase service_role key is server-side only. It must never be sent to the
browser or committed.
"""

import json
import os
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"

CLOUD_DEFAULT = "https://api.sms-gate.app/3rdparty/v1"


def _load_dotenv():
    """Minimal .env loader (no dependency): KEY=VALUE lines, # comments."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def normalize_cloud_url(raw):
    """Correct the cloud base URL. The hosted SMS-Gate cloud always lives at
    https://api.sms-gate.app/3rdparty/v1 on the default TLS port; a mistyped
    port (e.g. :433) points at a dead port and only times out, so for that known
    host we ignore port/path and use the canonical base. Other hosts pass through."""
    s = str(raw or "").strip()
    if not s:
        return CLOUD_DEFAULT
    u = urlparse(s if "://" in s else "https://" + s)
    if u.hostname == "api.sms-gate.app":
        return CLOUD_DEFAULT
    return s.rstrip("/")


def read_config():
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"gateway": {}}


def gateway_settings():
    g = (read_config().get("gateway") or {})
    mode = str(g.get("mode", "local")).strip().lower()
    if mode == "cloud":
        base = normalize_cloud_url(g.get("cloud_url"))
    else:
        base = f"http://{g.get('host', '127.0.0.1')}:{g.get('port', 8080)}"
    return {
        "mode": mode,
        "base_url": base,
        "username": g.get("username", ""),
        "password": g.get("password", ""),
    }


def supabase_settings():
    return {
        "url": os.environ.get("SUPABASE_URL", "").rstrip("/"),
        "service_key": os.environ.get("SUPABASE_SERVICE_KEY", ""),
    }


def supabase_configured():
    s = supabase_settings()
    return bool(s["url"] and s["service_key"])


def server_settings():
    """Server/deployment settings (from env; set in docker-compose / .env)."""
    return {
        # Public HTTPS base URL of this backend, e.g. https://sms.example.com
        # Used to register the gateway's sms:received webhook ( + '/webhook' ).
        "public_base_url": os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"),
        # Internal URL of the WhatsApp Node sidecar.
        "whatsapp_url": os.environ.get("WHATSAPP_URL", "http://whatsapp:3000").rstrip("/"),
        # Shared secret between backend and sidecar (internal calls).
        "sidecar_token": os.environ.get("SIDECAR_TOKEN", ""),
        # Auto-register the gateway webhook on startup when a public URL is set.
        "auto_register_webhook": os.environ.get("AUTO_REGISTER_WEBHOOK", "1") not in ("0", "false", "False", ""),
    }
