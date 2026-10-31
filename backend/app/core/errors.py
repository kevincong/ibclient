"""Typed service errors. The API maps each to its HTTP status in one
exception handler (main.py), so routes don't need per-endpoint try/except."""


class AppError(Exception):
    status_code = 500


class BadRequestError(AppError):
    status_code = 400


class NotFoundError(AppError):
    status_code = 404


class NotConnectedError(AppError):
    status_code = 503


class MarketDataError(AppError):
    """IBKR returned no usable data (no subscription, no quote, scanner failure)."""

    status_code = 503


class UpstreamTimeoutError(AppError):
    """TWS/Gateway accepted a request but never answered it."""

    status_code = 504
