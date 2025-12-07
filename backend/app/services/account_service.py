from app.core.ib_connection import ib_connection

class AccountService:
    async def get_account_summary(self):
        ib = ib_connection.get_ib()
        account_values = ib.accountValues()

        summary = []
        for value in account_values:
            if value.tag in ['NetLiquidation', 'TotalCashValue', 'BuyingPower', 'GrossPositionValue']:
                summary.append({
                    'tag': value.tag,
                    'value': float(value.value) if value.value else 0.0,
                    'currency': value.currency,
                    'account': value.account
                })

        return summary

    async def get_portfolio(self):
        ib = ib_connection.get_ib()
        positions = ib.portfolio()

        portfolio = []
        for position in positions:
            portfolio.append({
                'symbol': position.contract.symbol,
                'secType': position.contract.secType,
                'position': position.position,
                'marketPrice': position.marketPrice,
                'marketValue': position.marketValue,
                'averageCost': position.averageCost,
                'unrealizedPNL': position.unrealizedPNL,
                'realizedPNL': position.realizedPNL,
                'account': position.account
            })

        return portfolio

account_service = AccountService()
