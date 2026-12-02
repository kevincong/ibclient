from app.core.ib_connection import ib_connection
from app.core.ib_numbers import has
from app.core.polling import poll_until
from app.services.position_service import portfolio_items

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


def _num(value):
    return None if value is None or value != value else float(value)


class AccountService:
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
        return portfolio_items()

    async def get_pnl(self):
        """Daily / unrealized / realized P&L per managed account.

        The first call subscribes (reqPnL) and the subscription stays live for
        the session, so later calls read the streaming values instantly. A
        reconnect creates a new IB instance, which re-subscribes on demand.
        """
        ib = ib_connection.get_ib()
        accounts = ib.managedAccounts()
        for account in accounts:
            if not ib.pnl(account):
                ib.reqPnL(account)
        await poll_until(
            lambda: all(has(p.dailyPnL) for a in accounts for p in ib.pnl(a)),
            PNL_FIRST_UPDATE_TIMEOUT,
        )
        return [
            {
                "account": p.account,
                "dailyPnL": _num(p.dailyPnL),
                "unrealizedPnL": _num(p.unrealizedPnL),
                "realizedPnL": _num(p.realizedPnL),
            }
            for a in accounts
            for p in ib.pnl(a)
        ]


account_service = AccountService()
