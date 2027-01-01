"""Typed service errors. The API maps each to its HTTP status in one
exception handler (main.py), so routes don't need per-endpoint try/except."""


class AppError(Exception):
    status_code = 500


class BadRequestError(AppError):
    status_code = 400


class PaperOnlyError(AppError):
    """An agent (``order_tags.paper_only``) asked to trade an account that isn't a paper one."""

    status_code = 403


class DayLossError(AppError):
    """The account has lost its most for the day (``app/core/orders/day_loss.py``): nothing new is opened."""

    status_code = 403


class NotFoundError(AppError):
    status_code = 404


class NotConnectedError(AppError):
    status_code = 503


class PortfolioNotSyncedError(AppError):
    """TWS holds positions its portfolio stream hasn't reported (12-04 23:45: after TWS restarted itself
    it re-sent the positions but no portfolio rows): a positions read that would leave them out."""

    status_code = 503


class MarketDataError(AppError):
    """IBKR returned no usable data (no subscription, no quote, scanner failure)."""

    status_code = 503


class UpstreamTimeoutError(AppError):
    """TWS/Gateway accepted a request but never answered it."""

    status_code = 504


class ModelUnavailableError(AppError):
    """A model the backend serves (FinBERT) can't be loaded here."""

    status_code = 503
