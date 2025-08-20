#!/usr/bin/env python3

import argparse
import json
import os
import sys
from ib_async import IB, Stock, MarketOrder, Order


class StockTrader:
    # Class constants
    REQUIRED_CONFIG_KEYS = ['host', 'port', 'client_id']
    
    def __init__(self, config_path='config.json'):
        self.ib = IB()
        self.config = self.load_config(config_path)
        if self.config:
            self.price_wait_seconds = self.config.get('price_wait_seconds', 2)
            self.order_wait_seconds = self.config.get('order_wait_seconds', 3)
        else:
            self.price_wait_seconds = 2
            self.order_wait_seconds = 3
        
    def load_config(self, config_path):
        try:
            with open(config_path, 'r') as f:
                return json.load(f)
        except FileNotFoundError:
            print(f"Config file {config_path} not found. Please create it with your account details.")
            sys.exit(1)
        except json.JSONDecodeError:
            print(f"Invalid JSON in config file {config_path}")
            sys.exit(1)
    
    def _apply_env_overrides(self, config, mode):
        """Apply environment variable overrides to config."""
        if config is None:
            return None
            
        config = config.copy()  # Don't modify original config
        
        # Environment variable names based on mode
        env_prefix = f"IB_{mode.upper()}_"
        
        # Override username if environment variable exists
        username_env = f"{env_prefix}USERNAME"
        if username_env in os.environ:
            config['username'] = os.environ[username_env]
        
        # Override password if environment variable exists
        password_env = f"{env_prefix}PASSWORD"
        if password_env in os.environ:
            config['password'] = os.environ[password_env]
        
        return config
    
    def connect(self, mode='paper_trading'):
        config = self.config.get(mode)
        if not config:
            # Try paper_trading as fallback only if it exists
            if mode != 'paper_trading' and 'paper_trading' in self.config:
                config = self.config['paper_trading']
            else:
                print(f"Config section '{mode}' not found")
                sys.exit(1)
        
        # Apply environment variable overrides
        config = self._apply_env_overrides(config, mode)
        
        for key in self.REQUIRED_CONFIG_KEYS:
            if not config or key not in config:
                print(f"Missing required config key: {key}")
                sys.exit(1)
        
        try:
            self.ib.connect(
                host=config['host'],
                port=config['port'],
                clientId=config['client_id']
            )
            print(f"Connected to IB ({mode})")
        except Exception as e:
            print(f"Failed to connect to IB: {e}")
            sys.exit(1)
    
    def _create_stock_contract(self, symbol):
        stock = Stock(symbol, 'SMART', 'USD')
        self.ib.qualifyContracts(stock)
        return stock
    
    def get_stock_price(self, symbol):
        stock = self._create_stock_contract(symbol)
        
        ticker = self.ib.reqMktData(stock)
        self.ib.sleep(self.price_wait_seconds)
        
        if ticker.last:
            return float(ticker.last)
        elif ticker.close:
            return float(ticker.close)
        else:
            raise ValueError(f"Could not get price for {symbol}")
    
    def place_buy_order_with_trailing_stop(self, symbol, quantity, trail_percent=2.0):
        try:
            stock = self._create_stock_contract(symbol)
            
            current_price = self.get_stock_price(symbol)
            print(f"Current price for {symbol}: ${current_price:.2f}")
            
            market_order = MarketOrder('BUY', quantity)
            buy_trade = self.ib.placeOrder(stock, market_order)
            
            print(f"Placed buy order for {quantity} shares of {symbol}")
            
            self.ib.sleep(self.order_wait_seconds)
            
            if buy_trade.orderStatus.status in ['Filled', 'PartiallyFilled']:
                print("Buy order filled, placing trailing stop order...")
                
                trailing_stop = Order(
                    action='SELL',
                    totalQuantity=quantity,
                    orderType='TRAIL',
                    trailingPercent=trail_percent
                )
                
                stop_trade = self.ib.placeOrder(stock, trailing_stop)
                print(f"Placed trailing stop order with {trail_percent}% trail")
                
                return {
                    'buy_trade': buy_trade,
                    'stop_trade': stop_trade,
                    'symbol': symbol,
                    'quantity': quantity,
                    'entry_price': current_price,
                    'trail_percent': trail_percent
                }
            else:
                print(f"Buy order not filled. Status: {buy_trade.orderStatus.status}")
                return None
                
        except Exception as e:
            print(f"Error placing orders: {e}")
            return None
    
    def disconnect(self):
        self.ib.disconnect()
        print("Disconnected from IB")




def parse_arguments(config):
    """Parse command line arguments."""
    default_target_amount = config.get('default_target_amount', 1000)
    default_trail_percent = config.get('default_trail_percent', 2.0)
    default_mode = config.get('default_mode', 'paper_trading')
    
    parser = argparse.ArgumentParser(description='Place buy order with trailing stop')
    parser.add_argument('symbol', help='Stock symbol to trade')
    parser.add_argument('--quantity', type=int, default=None, 
                       help=f'Number of shares to buy (default: auto-calculate for ~${default_target_amount})')
    parser.add_argument('--trail-percent', type=float, default=default_trail_percent, 
                       help=f'Trailing stop percentage (default: {default_trail_percent})')
    parser.add_argument('--mode', choices=['paper_trading', 'live_trading'], default=default_mode, 
                       help=f'Trading mode (default: {default_mode})')
    parser.add_argument('--config', default='config.json', 
                       help='Config file path (default: config.json)')
    return parser.parse_args()


def calculate_quantity(trader, symbol, target_amount):
    """Calculate optimal quantity based on target investment amount."""
    current_price = trader.get_stock_price(symbol.upper())
    if current_price <= 0:
        print(f"Error: Invalid stock price: ${current_price}")
        return None
    
    quantity = max(1, int(target_amount / current_price))
    print(f"Auto-calculated quantity: {quantity} shares (${current_price:.2f} per share)")
    return quantity


def print_trade_summary(result):
    """Print formatted trade summary."""
    print(f"\nTrade Summary:")
    print(f"Symbol: {result['symbol']}")
    print(f"Quantity: {result['quantity']}")
    print(f"Entry Price: ${result['entry_price']:.2f}")
    print(f"Trailing Stop: {result['trail_percent']}%")
    print(f"Buy Order ID: {result['buy_trade'].order.orderId}")
    print(f"Stop Order ID: {result['stop_trade'].order.orderId}")


def main():
    # Load config first to get defaults
    try:
        with open('config.json', 'r') as f:
            config = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        config = {}
    
    args = parse_arguments(config)
    trader = StockTrader(args.config)
    
    try:
        trader.connect(args.mode)
        
        # Determine quantity
        quantity = args.quantity
        if quantity is None:
            target_amount = config.get('default_target_amount', 1000)
            quantity = calculate_quantity(trader, args.symbol, target_amount)
            if quantity is None:
                return
        
        # Execute trade
        result = trader.place_buy_order_with_trailing_stop(
            symbol=args.symbol.upper(),
            quantity=quantity,
            trail_percent=args.trail_percent
        )
        
        if result:
            print_trade_summary(result)
        
    except KeyboardInterrupt:
        print("\nOperation cancelled by user")
    except Exception as e:
        print(f"Error: {e}")
    finally:
        trader.disconnect()


if __name__ == '__main__':
    main()
