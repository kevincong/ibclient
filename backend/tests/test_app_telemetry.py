"""FastAPI's native OpenTelemetry logging stays off: with opentelemetry 1.46 FastAPI took the
default logger provider for a configured one and every request failed (CI 2026-12-04)."""

import fastapi.telemetry._asgi as fastapi_otel

from conftest import api_request


def test_requests_never_reach_fastapis_otel_logger(monkeypatch):
    """Every provider reads as configured (what 1.46's moved default did to the logger provider)
    and getting a logger raises (what fastapi 0.165.1's call did on 1.46): requests still answer."""

    def refuse(*args, **kwargs):
        raise TypeError("get_logger called")

    monkeypatch.setattr(fastapi_otel, "_unconfigured", lambda provider: False)
    monkeypatch.setattr(fastapi_otel._logs, "get_logger", refuse)
    assert api_request("GET", "/health").status_code == 200
