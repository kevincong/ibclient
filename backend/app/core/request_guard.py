"""Which requests the API answers: its own host names, and no state change from another site.

The API places orders and has no login, so two browser attacks matter:

- Cross-site request: any page open in the browser can send a POST to http://localhost:8000
  (`fetch(..., {mode: "no-cors"})` or a form). CORS hides the answer but the request still runs:
  /orders/cancel-all or /positions/close-all need no body. Browsers always send `Origin` on such a
  request, so a state-changing request whose Origin is neither the API's own origin nor one the
  CORS list allows is refused. Programs (the algos, scripts, curl, the MCP server) send no Origin.
- DNS rebinding: a page on a host name the attacker re-points at 127.0.0.1 is same-origin with the
  API under that name. Only the Host names in API_ALLOWED_HOSTS are answered.

API_ALLOWED_HOSTS: comma-separated; an entry starting with "." matches that suffix (the dashboard
reaches the backend through the Vite proxy, which keeps the page's Host, e.g. <machine>.ts.net).
"""

import os
from urllib.parse import urlsplit

DEFAULT_ALLOWED_HOSTS = "localhost,127.0.0.1,[::1],.ts.net"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def allowed_hosts() -> list[str]:
    raw = os.environ.get("API_ALLOWED_HOSTS") or DEFAULT_ALLOWED_HOSTS
    return [h.strip().lower() for h in raw.split(",") if h.strip()]


def _hostname(host: str) -> str:
    """The name of a Host header value, without its port ([::1]:8000 -> [::1])."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1]
    return host.rsplit(":", 1)[0]


def host_allowed(host: str, allowed: list[str]) -> bool:
    name = _hostname(host)
    return bool(name) and any(
        name.endswith(a) and len(name) > len(a) if a.startswith(".") else name == a for a in allowed
    )


def refusal(
    method: str, host: str, origin: str | None, cors_origins: list[str], allowed: list[str]
) -> tuple[int, str] | None:
    """(status, detail) when the request is refused, None when it is answered."""
    if not host_allowed(host, allowed):
        return 400, f"host {_hostname(host)!r} is not served (API_ALLOWED_HOSTS)"
    if method.upper() in SAFE_METHODS or origin is None:
        return None
    if origin in cors_origins or urlsplit(origin).netloc.lower() == host.strip().lower():
        return None
    return 403, f"cross-site {method.upper()} from {origin!r} refused"
