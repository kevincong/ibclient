import json
import os
from ib_async import IB
from typing import Optional

class IBConnection:
    def __init__(self):
        self.ib: Optional[IB] = None
        self.config = self._load_config()


    def _load_config(self) -> dict:
        config_path = os.path.join(os.path.dirname(__file__), '..', '..', 'config.json')
        with open(config_path, 'r') as f:
            return json.load(f)

    async def connect(self):
        if self.ib and self.ib.isConnected():
            return self.ib

        mode = self.config.get('default_mode', 'paper_trading')
        config = self.config[mode]

        try:
            self.ib = IB()
            await self.ib.connectAsync(
                host=config['host'],
                port=config['port'],
                clientId=config['client_id'],
                timeout=10
            )
            # Use delayed-frozen data so price requests still return a value
            # without a live market-data subscription and outside RTH.
            self.ib.reqMarketDataType(4)
            return self.ib
        except Exception as e:
            print(f"Failed to connect to TWS/Gateway: {e}")
            print("Application will continue, but trading features won't work until connected")
            self.ib = None
            return None

    async def disconnect(self):
        if self.ib and self.ib.isConnected():
            self.ib.disconnect()
            self.ib = None

    def get_ib(self) -> IB:
        if not self.ib or not self.ib.isConnected():
            raise Exception("Not connected to IBKR. Call connect() first.")
        return self.ib

ib_connection = IBConnection()
