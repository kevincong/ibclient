from app.core.ib_connection import ib_connection
from app.services.position_service import portfolio_items

SUMMARY_TAGS = ('NetLiquidation', 'TotalCashValue', 'BuyingPower', 'GrossPositionValue')


class AccountService:
    async def get_account_summary(self):
        ib = ib_connection.get_ib()
        return [
            {
                'tag': value.tag,
                'value': float(value.value) if value.value else 0.0,
                'currency': value.currency,
                'account': value.account
            }
            for value in ib.accountValues()
            if value.tag in SUMMARY_TAGS
        ]

    async def get_portfolio(self):
        return portfolio_items()


account_service = AccountService()
