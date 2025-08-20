#!/usr/bin/env python3

"""Common utilities for unit and integration tests."""

import tempfile
import json
import os
from unittest.mock import Mock


class TestConfigManager:
    """Manages test configuration files."""
    
    @staticmethod
    def create_valid_config():
        """Create a valid test configuration."""
        return {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
    
    @staticmethod
    def create_incomplete_config():
        """Create a config missing required keys."""
        return {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497
                # missing client_id
            }
        }
    
    @staticmethod
    def create_temp_config(config_data):
        """Create a temporary config file."""
        temp_file = tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False)
        json.dump(config_data, temp_file)
        temp_file.close()
        return temp_file.name
    
    @staticmethod
    def cleanup_temp_file(file_path):
        """Clean up temporary file."""
        if os.path.exists(file_path):
            os.unlink(file_path)


class MockIBSetup:
    """Setup mock IB objects for testing."""
    
    @staticmethod
    def create_mock_ib():
        """Create a basic mock IB object."""
        mock_ib = Mock()
        mock_ib.connect.return_value = None
        mock_ib.disconnect.return_value = None
        mock_ib.sleep.return_value = None
        return mock_ib
    
    @staticmethod
    def create_mock_ticker(last_price=None, close_price=None):
        """Create a mock ticker with specified prices."""
        mock_ticker = Mock()
        mock_ticker.last = last_price
        mock_ticker.close = close_price
        return mock_ticker
    
    @staticmethod
    def create_mock_trade(status='Filled', order_id=12345):
        """Create a mock trade object."""
        mock_trade = Mock()
        mock_trade.orderStatus.status = status
        mock_trade.order.orderId = order_id
        return mock_trade
    
    @staticmethod
    def create_successful_trading_mocks():
        """Create all mocks needed for a successful trading scenario."""
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ticker = MockIBSetup.create_mock_ticker(last_price=150.0, close_price=149.0)
        mock_buy_trade = MockIBSetup.create_mock_trade('Filled', 1001)
        mock_stop_trade = MockIBSetup.create_mock_trade('Submitted', 1002)
        
        mock_ib.reqMktData.return_value = mock_ticker
        mock_ib.placeOrder.side_effect = [mock_buy_trade, mock_stop_trade]
        
        return {
            'ib': mock_ib,
            'ticker': mock_ticker,
            'buy_trade': mock_buy_trade,
            'stop_trade': mock_stop_trade
        }


class AssertionHelpers:
    """Helper methods for common test assertions."""
    
    @staticmethod
    def assert_trader_called_correctly(mock_trader, symbol, quantity, trail_percent):
        """Assert that trader methods were called with correct parameters."""
        mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
            symbol=symbol,
            quantity=quantity,
            trail_percent=trail_percent
        )
    
    @staticmethod
    def assert_connection_called(mock_ib, host, port, client_id):
        """Assert that IB connection was called with correct parameters."""
        mock_ib.connect.assert_called_once_with(
            host=host,
            port=port,
            clientId=client_id
        )
    
    @staticmethod
    def assert_orders_placed(mock_ib, expected_calls=2):
        """Assert that the expected number of orders were placed."""
        assert mock_ib.placeOrder.call_count == expected_calls


class TestDataFactory:
    """Factory for creating test data."""
    
    @staticmethod
    def create_trade_result(symbol='AAPL', quantity=10, price=150.0, trail_percent=2.0):
        """Create a standardized trade result for testing."""
        return {
            'buy_trade': MockIBSetup.create_mock_trade('Filled', 1001),
            'stop_trade': MockIBSetup.create_mock_trade('Submitted', 1002),
            'symbol': symbol,
            'quantity': quantity,
            'entry_price': price,
            'trail_percent': trail_percent
        }
    
    @staticmethod
    def create_cli_test_cases():
        """Create standard CLI test cases."""
        return [
            # (args, expected_symbol, expected_quantity, expected_trail_percent)
            (['AAPL'], 'AAPL', None, 2.0),
            (['MSFT', '--quantity', '50'], 'MSFT', 50, 2.0),
            (['GOOGL', '--trail-percent', '3.5'], 'GOOGL', None, 3.5),
            (['NVDA', '--quantity', '25', '--trail-percent', '1.5'], 'NVDA', 25, 1.5),
            (['aapl'], 'AAPL', None, 2.0),  # Test case conversion
        ]
    
    @staticmethod
    def create_price_quantity_test_cases():
        """Create test cases for price/quantity calculations."""
        return [
            # (price, expected_quantity)
            (100.0, 10),    # 1000 / 100 = 10
            (50.0, 20),     # 1000 / 50 = 20
            (200.0, 5),     # 1000 / 200 = 5
            (1000.0, 1),    # 1000 / 1000 = 1
            (2000.0, 1),    # 1000 / 2000 = 0.5 -> max(1, 0) = 1
            (33.33, 30),    # 1000 / 33.33 = 30.003 -> 30
        ]
