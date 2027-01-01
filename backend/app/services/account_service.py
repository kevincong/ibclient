import time

from app.core.ib.ib_connection import ib_connection
from app.core.ib.ib_numbers import num
from app.core.ib.polling import poll_until
from app.services.orders.position_service import settled_portfolio_items

SUMMARY_TAGS = (
    "NetLiquidation",
    "TotalCashValue",
    "BuyingPower",
    "GrossPositionValue",
    "AvailableFunds",
    "ExcessLiquidity",
    "MaintMarginReq",
    # Per-currency rate into the account's base currency (CAD base -> the USD
    # row is CAD per USD). Lets clients put USD position values and
    # base-currency account values on one scale.
    "ExchangeRate",
)
PNL_FIRST_UPDATE_TIMEOUT = 2.0
PNL_STREAM_SECONDS = 600.0  # a P&L stream older than this is replaced (get_pnl)


class AccountService:
    def __init__(self) -> None:
        self._pnl_since: dict[str, float] = {}  # by account: when its stream was asked for

    async def get_account_summary(self):
        ib = ib_connection.get_ib()
        return [
            {
                "tag": value.tag,
                "value": float(value.value) if value.value else 0.0,
                "currency": value.currency,
                "account": value.account,
            }
            for value in ib.accountValues()
            # 'BASE' rows duplicate the account-currency rows in multi-currency accounts.
            if value.tag in SUMMARY_TAGS and value.currency != "BASE"
        ]

    async def get_portfolio(self):
        return await settled_portfolio_items()

    async def get_pnl(self):
        """Daily / unrealized / realized P&L per managed account.

        The first call subscribes (reqPnL) and later calls read the streaming
        values instantly. A reconnect creates a new IB instance, which
        re-subscribes on demand. No stream is kept for long: one open since the
        evening before left out every position opened that day (2026-12-24: +63 CAD
        on a day at -610), while a new one was right at once.
        """
        ib = ib_connection.get_ib()
        accounts = ib.managedAccounts()

        def age(account):
            return time.monotonic() - self._pnl_since.get(account, 0.0)

        def answered(p):
            # IB may open a stream with 0 / 0 / 0, its figures following up to a second later.
            return num(p.dailyPnL) or age(p.account) > PNL_FIRST_UPDATE_TIMEOUT

        for account in accounts:
            if ib.pnl(account) and age(account) > PNL_STREAM_SECONDS:
                ib.cancelPnL(account)
            if not ib.pnl(account):
                ib.reqPnL(account)
                self._pnl_since[account] = time.monotonic()
        await poll_until(
            lambda: all(answered(p) for a in accounts for p in ib.pnl(a)),
            PNL_FIRST_UPDATE_TIMEOUT,
        )
        return [
            {
                "account": p.account,
                "dailyPnL": num(p.dailyPnL),
                "unrealizedPnL": num(p.unrealizedPnL),
                "realizedPnL": num(p.realizedPnL),
            }
            for a in accounts
            for p in ib.pnl(a)
        ]


account_service = AccountService()
