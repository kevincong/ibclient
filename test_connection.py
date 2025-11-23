#!/usr/bin/env python3
"""
Test connection script for Interactive Brokers.

This script tests the connection to IB and displays user profile information
if the connection is successful.

Usage:
    python test_connection.py                    # Test paper trading connection
    python test_connection.py --mode live       # Test live trading connection
    python test_connection.py --config my.json  # Use custom config file
"""

import argparse
import sys
from ib_async import IB

# Import StockTrader from main trading module
from scripts.trailing_stop_trader import StockTrader


class ConnectionTester:
    """Test IB connection and display account information."""
    
    def __init__(self, config_path='config.json'):
        self.ib = IB()
        self.trader = StockTrader(config_path)
        
    def test_connection(self, mode='paper_trading'):
        """Test connection and display account information."""
        print(f"Testing connection to Interactive Brokers ({mode})...")
        print("=" * 60)
        
        try:
            # Connect using the StockTrader's connection method
            self.trader.ib = self.ib  # Use our IB instance
            self.trader.connect(mode)
            
            # Connection successful - get account information
            print("✅ Connection successful!")
            self._display_connection_info(mode)
            self._display_account_info()
            
            return True
            
        except KeyboardInterrupt:
            print("\n❌ Connection test cancelled by user")
            return False
        except Exception as e:
            print(f"❌ Connection failed: {e}")
            return False
        finally:
            self._disconnect()
    
    def _display_connection_info(self, mode):
        """Display connection information."""
        print(f"\n📡 Connection Details:")
        print(f"   Mode: {mode}")
        print(f"   Server Time: {self.ib.reqCurrentTime()}")
        print(f"   Connection Status: Connected")
        
        # Get managed accounts
        accounts = self.ib.managedAccounts()
        if accounts:
            print(f"   Managed Accounts: {', '.join(accounts)}")
        else:
            print("   Managed Accounts: None found")
    
    def _display_account_info(self):
        """Display account information."""
        print(f"\n👤 Account Information:")
        
        try:
            # Get account summary
            account_summary = self.ib.accountSummary()
            
            if account_summary:
                # Display key account metrics
                key_metrics = [
                    'NetLiquidation',
                    'TotalCashValue', 
                    'BuyingPower',
                    'DayTradesRemaining',
                    'Cushion'
                ]
                
                print("   Key Metrics:")
                for item in account_summary:
                    if item.tag in key_metrics:
                        currency = f" {item.currency}" if item.currency else ""
                        print(f"     {item.tag}: {item.value}{currency}")
                
                # Display positions if any
                positions = self.ib.positions()
                if positions:
                    print(f"\n   📊 Current Positions ({len(positions)} total):")
                    for pos in positions[:5]:  # Show first 5 positions
                        print(f"     {pos.contract.symbol}: {pos.position} shares")
                    if len(positions) > 5:
                        print(f"     ... and {len(positions) - 5} more positions")
                else:
                    print("\n   📊 Current Positions: No open positions")
                
                # Display recent orders
                orders = self.ib.orders()
                if orders:
                    print(f"\n   📋 Recent Orders ({len(orders)} total):")
                    for order in orders[:3]:  # Show first 3 orders
                        # Handle both Trade objects (which have .order) and Order objects (which don't)
                        action = getattr(order.order, 'action', getattr(order, 'action', 'N/A'))
                        quantity = getattr(order.order, 'totalQuantity', getattr(order, 'totalQuantity', 'N/A'))
                        symbol = getattr(order.contract, 'symbol', 'N/A')
                        status = getattr(order.orderStatus, 'status', 'N/A')
                        print(f"     {action} {quantity} {symbol} - {status}")
                    if len(orders) > 3:
                        print(f"     ... and {len(orders) - 3} more orders")
                else:
                    print("\n   📋 Recent Orders: No recent orders")
                    
            else:
                print("   No account summary available")
                
        except Exception as e:
            print(f"   ⚠️ Could not retrieve account details: {e}")
    
    def _disconnect(self):
        """Disconnect from IB."""
        if self.ib.isConnected():
            self.ib.disconnect()
            print(f"\n🔌 Disconnected from Interactive Brokers")


def parse_arguments():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description='Test Interactive Brokers connection')
    parser.add_argument('--mode', choices=['paper_trading', 'live_trading'], 
                       default='paper_trading',
                       help='Trading mode to test (default: paper_trading)')
    parser.add_argument('--config', default='config.json',
                       help='Config file path (default: config.json)')
    parser.add_argument('--verbose', '-v', action='store_true',
                       help='Enable verbose output')
    
    return parser.parse_args()


def main():
    """Main function."""
    args = parse_arguments()
    
    print("🔗 Interactive Brokers Connection Tester")
    print("=" * 60)
    
    if args.verbose:
        print(f"Using config file: {args.config}")
        print(f"Testing mode: {args.mode}")
        print()
    
    tester = ConnectionTester(args.config)
    success = tester.test_connection(args.mode)
    
    print("\n" + "=" * 60)
    if success:
        print("🎉 Connection test completed successfully!")
        print("You can now run the trading application with confidence.")
        sys.exit(0)
    else:
        print("💥 Connection test failed!")
        print("Please check your configuration and try again.")
        sys.exit(1)


if __name__ == '__main__':
    main()
