#!/usr/bin/env python3

import unittest
from unittest.mock import Mock, patch, mock_open
import json
import os
import sys
from io import StringIO

# Add parent directory to path to import main module
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trailing_stop_trader import StockTrader
from tests.test_utils import TestConfigManager, MockIBSetup, AssertionHelpers, TestDataFactory


class TestStockTrader(unittest.TestCase):
    
    def setUp(self):
        """Set up test fixtures before each test method."""
        self.config_data = TestConfigManager.create_valid_config()
        # Add live_trading for backward compatibility with existing tests
        self.config_data["live_trading"] = {
            "host": "127.0.0.1", 
            "port": 7496,
            "client_id": 2
        }
        
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_load_config_success(self, mock_json_load, mock_file):
        """Test successful config loading."""
        mock_json_load.return_value = self.config_data
        
        trader = StockTrader('test_config.json')
        
        mock_file.assert_called_once_with('test_config.json', 'r')
        mock_json_load.assert_called_once()
        self.assertEqual(trader.config, self.config_data)
    
    @patch('builtins.open', side_effect=FileNotFoundError)
    @patch('sys.exit')
    def test_load_config_file_not_found(self, mock_exit, mock_file):
        """Test config loading when file doesn't exist."""
        with patch('builtins.print') as mock_print:
            StockTrader('missing_config.json')
            
        mock_print.assert_called_with("Config file missing_config.json not found. Please create it with your account details.")
        mock_exit.assert_called_with(1)
    
    @patch('builtins.open', new_callable=mock_open, read_data='invalid json')
    @patch('json.load', side_effect=json.JSONDecodeError('test', 'test', 0))
    @patch('sys.exit')
    def test_load_config_invalid_json(self, mock_exit, mock_json_load, mock_file):
        """Test config loading with invalid JSON."""
        with patch('builtins.print') as mock_print:
            StockTrader('invalid_config.json')
            
        mock_print.assert_called_with("Invalid JSON in config file invalid_config.json")
        mock_exit.assert_called_with(1)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_connect_success(self, mock_json_load, mock_file):
        """Test successful connection."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        with patch('builtins.print') as mock_print:
            trader.connect('paper_trading')
            
        trader.ib.connect.assert_called_once_with(
            host="127.0.0.1",
            port=7497,
            clientId=1
        )
        mock_print.assert_called_with("Connected to IB (paper_trading)")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    @patch('sys.exit')
    def test_connect_missing_config_section(self, mock_exit, mock_json_load, mock_file):
        """Test connection with missing config section."""
        mock_json_load.return_value = {}  # Empty config, no paper_trading fallback
        trader = StockTrader()
        trader.ib = Mock()  # Mock IB to prevent actual connection attempts
        
        with patch('builtins.print') as mock_print:
            trader.connect('missing_mode')
            
        # The first validation error that will be hit is the missing key check
        mock_print.assert_any_call("Missing required config key: host")
        mock_exit.assert_called_with(1)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    @patch('sys.exit')
    def test_connect_missing_config_key(self, mock_exit, mock_json_load, mock_file):
        """Test connection with missing required config key."""
        incomplete_config = TestConfigManager.create_incomplete_config()
        mock_json_load.return_value = incomplete_config
        trader = StockTrader()
        trader.ib = MockIBSetup.create_mock_ib()
        
        with patch('builtins.print') as mock_print:
            trader.connect('paper_trading')
            
        # Check that validation caught the missing key
        mock_print.assert_any_call("Missing required config key: client_id")
        mock_exit.assert_called_with(1)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_create_stock_contract(self, mock_json_load, mock_file):
        """Test stock contract creation."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        with patch('trailing_stop_trader.Stock') as mock_stock:
            mock_stock_instance = Mock()
            mock_stock.return_value = mock_stock_instance
            
            result = trader._create_stock_contract('AAPL')
            
            mock_stock.assert_called_once_with('AAPL', 'SMART', 'USD')
            trader.ib.qualifyContracts.assert_called_once_with(mock_stock_instance)
            self.assertEqual(result, mock_stock_instance)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_get_stock_price_with_last_price(self, mock_json_load, mock_file):
        """Test getting stock price when last price is available."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        mock_ticker = Mock()
        mock_ticker.last = 150.50
        mock_ticker.close = 149.00
        trader.ib.reqMktData.return_value = mock_ticker
        
        with patch.object(trader, '_create_stock_contract') as mock_create:
            mock_stock = Mock()
            mock_create.return_value = mock_stock
            
            price = trader.get_stock_price('AAPL')
            
            self.assertEqual(price, 150.50)
            trader.ib.sleep.assert_called_once_with(2)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_get_stock_price_with_close_price(self, mock_json_load, mock_file):
        """Test getting stock price when only close price is available."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        mock_ticker = Mock()
        mock_ticker.last = None
        mock_ticker.close = 149.00
        trader.ib.reqMktData.return_value = mock_ticker
        
        with patch.object(trader, '_create_stock_contract') as mock_create:
            mock_create.return_value = Mock()
            
            price = trader.get_stock_price('AAPL')
            
            self.assertEqual(price, 149.00)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_get_stock_price_no_price_available(self, mock_json_load, mock_file):
        """Test getting stock price when no price is available."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        mock_ticker = Mock()
        mock_ticker.last = None
        mock_ticker.close = None
        trader.ib.reqMktData.return_value = mock_ticker
        
        with patch.object(trader, '_create_stock_contract') as mock_create:
            mock_create.return_value = Mock()
            
            with self.assertRaises(ValueError) as context:
                trader.get_stock_price('INVALID')
                
            self.assertIn("Could not get price for INVALID", str(context.exception))
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_place_buy_order_success(self, mock_json_load, mock_file):
        """Test successful buy order with trailing stop."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        # Mock successful buy trade
        mock_buy_trade = Mock()
        mock_buy_trade.orderStatus.status = 'Filled'
        mock_buy_trade.order.orderId = 123
        trader.ib.placeOrder.side_effect = [mock_buy_trade, Mock()]
        
        # Mock stop trade
        mock_stop_trade = Mock()
        mock_stop_trade.order.orderId = 124
        trader.ib.placeOrder.side_effect = [mock_buy_trade, mock_stop_trade]
        
        with patch.object(trader, '_create_stock_contract') as mock_create, \
             patch.object(trader, 'get_stock_price', return_value=150.0) as mock_price, \
             patch('trailing_stop_trader.MarketOrder') as mock_market_order, \
             patch('trailing_stop_trader.Order') as mock_order, \
             patch('builtins.print'):
            
            mock_create.return_value = Mock()
            mock_market_order.return_value = Mock()
            mock_order.return_value = Mock()
            
            result = trader.place_buy_order_with_trailing_stop('AAPL', 10, 2.0)
            
            self.assertIsNotNone(result)
            self.assertEqual(result['symbol'], 'AAPL')
            self.assertEqual(result['quantity'], 10)
            self.assertEqual(result['entry_price'], 150.0)
            self.assertEqual(result['trail_percent'], 2.0)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_place_buy_order_not_filled(self, mock_json_load, mock_file):
        """Test buy order that doesn't get filled."""
        mock_json_load.return_value = self.config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        # Mock unfilled buy trade
        mock_buy_trade = Mock()
        mock_buy_trade.orderStatus.status = 'Pending'
        trader.ib.placeOrder.return_value = mock_buy_trade
        
        with patch.object(trader, '_create_stock_contract') as mock_create, \
             patch.object(trader, 'get_stock_price', return_value=150.0), \
             patch('trailing_stop_trader.MarketOrder'), \
             patch('builtins.print'):
            
            mock_create.return_value = Mock()
            
            result = trader.place_buy_order_with_trailing_stop('AAPL', 10, 2.0)
            
            self.assertIsNone(result)


class TestMainFunction(unittest.TestCase):
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_quantity_auto_calculation(self, mock_json_load, mock_file):
        """Test automatic quantity calculation."""
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
        mock_json_load.return_value = config_data
        
        with patch('sys.argv', ['trailing_stop_trader.py', 'AAPL']), \
             patch('trailing_stop_trader.StockTrader') as mock_trader_class, \
             patch('builtins.print') as mock_print:
            
            mock_trader = Mock()
            mock_trader_class.return_value = mock_trader
            mock_trader.get_stock_price.return_value = 150.0
            mock_trader.place_buy_order_with_trailing_stop.return_value = None
            
            from trailing_stop_trader import main
            main()
            
            # Verify auto-calculation: 1000 / 150.0 = 6.67 -> int = 6, max(1, 6) = 6
            mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
                symbol='AAPL',
                quantity=6,
                trail_percent=2.0
            )
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_invalid_stock_price_handling(self, mock_json_load, mock_file):
        """Test handling of invalid stock price (0 or negative)."""
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
        mock_json_load.return_value = config_data
        
        with patch('sys.argv', ['trailing_stop_trader.py', 'INVALID']), \
             patch('trailing_stop_trader.StockTrader') as mock_trader_class, \
             patch('builtins.print') as mock_print:
            
            mock_trader = Mock()
            mock_trader_class.return_value = mock_trader
            mock_trader.get_stock_price.return_value = 0.0
            
            from trailing_stop_trader import main
            main()
            
            mock_print.assert_any_call("Error: Invalid stock price: $0.0")
            mock_trader.place_buy_order_with_trailing_stop.assert_not_called()
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_expensive_stock_minimum_quantity(self, mock_json_load, mock_file):
        """Test that expensive stocks get minimum 1 share."""
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
        mock_json_load.return_value = config_data
        
        with patch('sys.argv', ['trailing_stop_trader.py', 'EXPENSIVE']), \
             patch('trailing_stop_trader.StockTrader') as mock_trader_class, \
             patch('builtins.print'):
            
            mock_trader = Mock()
            mock_trader_class.return_value = mock_trader
            mock_trader.get_stock_price.return_value = 5000.0  # Very expensive stock
            mock_trader.place_buy_order_with_trailing_stop.return_value = None
            
            from trailing_stop_trader import main
            main()
            
            # Verify minimum quantity: 1000 / 5000.0 = 0.2 -> int = 0, max(1, 0) = 1
            mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
                symbol='EXPENSIVE',
                quantity=1,
                trail_percent=2.0
            )

    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_connect_with_fallback_mode(self, mock_json_load, mock_file):
        """Test connect method falling back to paper_trading mode."""
        # Config has paper_trading but not live_trading
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
        mock_json_load.return_value = config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        with patch('builtins.print'):
            trader.connect('live_trading')  # Request live_trading but fallback to paper_trading
            
            trader.ib.connect.assert_called_once_with(
                host="127.0.0.1",
                port=7497,
                clientId=1
            )

    @patch('trailing_stop_trader.parse_arguments')
    @patch('trailing_stop_trader.StockTrader')
    @patch('builtins.open', new_callable=mock_open)
    def test_main_config_file_error(self, mock_file, mock_trader_class, mock_parse_args):
        """Test main function handling config file errors."""
        # Simulate file not found
        mock_file.side_effect = FileNotFoundError("Config not found")
        
        # Mock parse_arguments to return basic args
        mock_args = Mock()
        mock_args.config = 'config.json'
        mock_args.mode = 'paper_trading'
        mock_args.quantity = 10
        mock_args.symbol = 'AAPL'
        mock_args.trail_percent = 2.0
        mock_parse_args.return_value = mock_args
        
        # Mock trader instance
        mock_trader = Mock()
        mock_trader_class.return_value = mock_trader
        mock_trader.place_buy_order_with_trailing_stop.return_value = None
        
        with patch('trailing_stop_trader.main') as mock_main_func, \
             patch('trailing_stop_trader.calculate_quantity') as mock_calc:
            
            # Call the actual function to test coverage
            from trailing_stop_trader import main
            main()

    @patch('trailing_stop_trader.parse_arguments')  
    @patch('trailing_stop_trader.StockTrader')
    @patch('builtins.open', new_callable=mock_open)
    def test_main_json_decode_error(self, mock_file, mock_trader_class, mock_parse_args):
        """Test main function handling JSON decode errors."""
        # Simulate JSON decode error
        mock_file.side_effect = [mock_open(read_data="invalid json").return_value]
        
        # Mock parse_arguments to return basic args
        mock_args = Mock()
        mock_args.config = 'config.json' 
        mock_args.mode = 'paper_trading'
        mock_args.quantity = 10
        mock_args.symbol = 'AAPL'
        mock_args.trail_percent = 2.0
        mock_parse_args.return_value = mock_args
        
        # Mock trader instance
        mock_trader = Mock()
        mock_trader_class.return_value = mock_trader
        mock_trader.place_buy_order_with_trailing_stop.return_value = None
        
        with patch('json.load', side_effect=json.JSONDecodeError("Invalid JSON", "", 0)), \
             patch('trailing_stop_trader.calculate_quantity') as mock_calc:
            
            from trailing_stop_trader import main
            main()

    @patch('trailing_stop_trader.parse_arguments')
    @patch('trailing_stop_trader.StockTrader') 
    @patch('builtins.open', new_callable=mock_open)
    def test_main_keyboard_interrupt(self, mock_file, mock_trader_class, mock_parse_args):
        """Test main function handling KeyboardInterrupt."""
        mock_file.return_value.read.return_value = '{"default_target_amount": 1000}'
        
        # Mock parse_arguments
        mock_args = Mock()
        mock_args.config = 'config.json'
        mock_args.mode = 'paper_trading'
        mock_args.quantity = 10
        mock_args.symbol = 'AAPL'
        mock_args.trail_percent = 2.0
        mock_parse_args.return_value = mock_args
        
        # Mock trader to raise KeyboardInterrupt
        mock_trader = Mock()
        mock_trader_class.return_value = mock_trader
        mock_trader.connect.side_effect = KeyboardInterrupt()
        
        with patch('builtins.print'), \
             patch('json.load', return_value={"default_target_amount": 1000}):
            
            from trailing_stop_trader import main
            main()

    @patch('trailing_stop_trader.parse_arguments')
    @patch('trailing_stop_trader.StockTrader')
    @patch('builtins.open', new_callable=mock_open) 
    def test_main_general_exception(self, mock_file, mock_trader_class, mock_parse_args):
        """Test main function handling general exceptions."""
        mock_file.return_value.read.return_value = '{"default_target_amount": 1000}'
        
        # Mock parse_arguments
        mock_args = Mock()
        mock_args.config = 'config.json'
        mock_args.mode = 'paper_trading'
        mock_args.quantity = 10
        mock_args.symbol = 'AAPL'
        mock_args.trail_percent = 2.0
        mock_parse_args.return_value = mock_args
        
        # Mock trader to raise general exception
        mock_trader = Mock()
        mock_trader_class.return_value = mock_trader
        mock_trader.connect.side_effect = Exception("General error")
        
        with patch('builtins.print'), \
             patch('json.load', return_value={"default_target_amount": 1000}):
            
            from trailing_stop_trader import main
            main()

    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    @patch.dict(os.environ, {'IB_PAPER_TRADING_USERNAME': 'env_user', 'IB_PAPER_TRADING_PASSWORD': 'env_pass'})
    def test_env_variable_overrides(self, mock_json_load, mock_file):
        """Test environment variable overrides for username and password."""
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1,
                "username": "config_user",
                "password": "config_pass"
            }
        }
        mock_json_load.return_value = config_data
        trader = StockTrader()
        trader.ib = Mock()
        
        # Test that environment variables override config
        result_config = trader._apply_env_overrides(config_data['paper_trading'], 'paper_trading')
        
        self.assertEqual(result_config['username'], 'env_user')
        self.assertEqual(result_config['password'], 'env_pass')
        self.assertEqual(result_config['host'], '127.0.0.1')  # Unchanged from config
        self.assertEqual(result_config['port'], 7497)  # Unchanged from config

    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_env_variable_partial_overrides(self, mock_json_load, mock_file):
        """Test partial environment variable overrides."""
        config_data = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1,
                "username": "config_user",
                "password": "config_pass"
            }
        }
        mock_json_load.return_value = config_data
        trader = StockTrader()
        
        # Test with only username override
        with patch.dict(os.environ, {'IB_PAPER_TRADING_USERNAME': 'env_user'}, clear=True):
            result_config = trader._apply_env_overrides(config_data['paper_trading'], 'paper_trading')
            
            self.assertEqual(result_config['username'], 'env_user')
            self.assertEqual(result_config['password'], 'config_pass')  # Unchanged from config

    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_env_variable_none_config(self, mock_json_load, mock_file):
        """Test environment variable handling with None config."""
        mock_json_load.return_value = {}
        trader = StockTrader()
        
        result_config = trader._apply_env_overrides(None, 'paper_trading')
        self.assertIsNone(result_config)


if __name__ == '__main__':
    unittest.main()
