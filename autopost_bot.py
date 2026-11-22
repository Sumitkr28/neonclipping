"""Laptop side of the Telegram cloud bot: bot.json and the POST /sync call."""
import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path

TIMEOUT = 30


class BotError(Exception):
    """`transient` errors (network, 5xx, 429) say nothing about the data: retry on the next run.
    Messages are built from status codes and exception class names only, so the secret
    can never end up in one."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


def load(home: Path) -> dict | None:
    """{worker_url, secret, kv_id, ...} or None when connect-telegram has not been run."""
    p = Path(home) / "bot.json"
    if not p.exists():
        return None
    cfg = json.loads(p.read_text(encoding="utf-8"))
    return cfg if cfg.get("worker_url") and cfg.get("secret") else None


def _tls():
    # Windows' certificate store can lack the newer roots behind *.workers.dev ("certificate has
    # expired"); certifi's bundle is current. Fall back to the system store if certifi is missing.
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _default_http(req):
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=_tls()) as r:
        return r.read()


def _request(home: Path, path: str, payload: dict | None = None, http=None) -> dict:
    try:
        cfg = load(home)
    except (OSError, ValueError) as e:
        raise BotError(f"bot.json unreadable: {type(e).__name__}") from None
    if not cfg:
        raise BotError("bot not configured: run connect-telegram")
    req = urllib.request.Request(
        cfg["worker_url"].rstrip("/") + path, method="GET" if payload is None else "POST",
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        # Cloudflare answers 403 to Python's default "Python-urllib" agent
        headers={"Content-Type": "application/json", "X-Autopost-Secret": cfg["secret"],
                 "User-Agent": "autopost/1.0 (NeonClipping)"})
    try:
        raw = (http or _default_http)(req)
    except urllib.error.HTTPError as e:
        raise BotError(f"bot HTTP {e.code}", transient=e.code >= 500 or e.code == 429) from None
    except Exception as e:  # timeouts, DNS, TLS: the text could echo the request, so keep only the class
        raise BotError(f"bot network error: {type(e).__name__}", transient=True) from None
    try:
        out = json.loads(raw)
    except ValueError:
        raise BotError("bot returned invalid JSON", transient=True) from None
    if not isinstance(out, dict):
        raise BotError("bot returned an unexpected response", transient=True)
    return out


def sync(home: Path, payload: dict, http=None) -> dict:
    return _request(home, "/sync", payload, http)


def state(home: Path, http=None) -> dict:
    """GET /state -> {"paused": bool}. Read-only on the Worker; asked before a run posts anything."""
    return _request(home, "/state", None, http)
