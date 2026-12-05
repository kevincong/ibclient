"""FastAPI's native OpenTelemetry stays off (tracing, metrics, logs): the backend exports none, and
with opentelemetry 1.46 FastAPI took the default logger provider for a configured one and every
request failed (CI 2026-12-04)."""

import fastapi.telemetry._asgi as fastapi_otel

from conftest import api_request


def test_requests_never_reach_fastapis_otel(monkeypatch):
    """Every provider reads as configured (what 1.46's moved default did to the logger provider, and
    what any library setting a global provider would do) and every OpenTelemetry entry point FastAPI
    uses raises (what fastapi 0.165.1's get_logger call did on 1.46): requests still answer."""

    def refuse(*args, **kwargs):
        raise TypeError("FastAPI telemetry reached OpenTelemetry")

    monkeypatch.setattr(fastapi_otel, "_unconfigured", lambda provider: False)
    # The logs entry point moved between FastAPI releases: 0.165.1 called ``_logs.get_logger``,
    # 0.165.2 imports ``get_logger_provider`` itself. Refuse every one this FastAPI has, and fail
    # if it has none, so the test can't silently stop covering logs.
    logs_entry_points = [
        (target, name)
        for target, name in (
            (getattr(fastapi_otel, "_logs", None), "get_logger"),
            (fastapi_otel, "get_logger_provider"),
        )
        if target is not None and hasattr(target, name)
    ]
    assert logs_entry_points, "FastAPI's telemetry module has no known logs entry point"
    for target, name in logs_entry_points:
        monkeypatch.setattr(target, name, refuse)
    monkeypatch.setattr(fastapi_otel.trace, "get_tracer_provider", refuse)
    monkeypatch.setattr(fastapi_otel.metrics, "get_meter_provider", refuse)
    assert api_request("GET", "/health").status_code == 200
