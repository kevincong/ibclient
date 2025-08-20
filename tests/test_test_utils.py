#!/usr/bin/env python3

import unittest
import tempfile
import json
import os
from unittest.mock import Mock

from tests.test_utils import (
    TestConfigManager, 
    MockIBSetup, 
    AssertionHelpers, 
    TestDataFactory
)


class TestTestUtils(unittest.TestCase):
    """Test the test utilities themselves to improve coverage."""
    
    def test_create_incomplete_config(self):
        """Test creation of incomplete config."""
        config = TestConfigManager.create_incomplete_config()
        self.assertIn('paper_trading', config)
        self.assertNotIn('client_id', config['paper_trading'])
        self.assertIn('host', config['paper_trading'])
        self.assertIn('port', config['paper_trading'])
    
    def test_create_temp_config(self):
        """Test temporary config file creation."""
        config_data = {"test": "value"}
        temp_path = TestConfigManager.create_temp_config(config_data)
        
        try:
            # Verify file was created and contains correct data
            self.assertTrue(os.path.exists(temp_path))
            with open(temp_path, 'r') as f:
                loaded_data = json.load(f)
            self.assertEqual(loaded_data, config_data)
        finally:
            TestConfigManager.cleanup_temp_file(temp_path)
    
    def test_cleanup_temp_file(self):
        """Test cleanup of temporary files."""
        # Create a temp file
        config_data = {"test": "cleanup"}
        temp_path = TestConfigManager.create_temp_config(config_data)
        self.assertTrue(os.path.exists(temp_path))
        
        # Clean it up
        TestConfigManager.cleanup_temp_file(temp_path)
        self.assertFalse(os.path.exists(temp_path))
        
        # Test cleanup of non-existent file (should not raise error)
        TestConfigManager.cleanup_temp_file("/non/existent/path")
    
    def test_create_mock_ticker_with_prices(self):
        """Test mock ticker creation with specific prices."""
        ticker = MockIBSetup.create_mock_ticker(last_price=150.0, close_price=149.0)
        self.assertEqual(ticker.last, 150.0)
        self.assertEqual(ticker.close, 149.0)
    
    def test_create_mock_ticker_no_prices(self):
        """Test mock ticker creation without prices."""
        ticker = MockIBSetup.create_mock_ticker()
        self.assertIsNone(ticker.last)
        self.assertIsNone(ticker.close)
    
    def test_create_mock_trade_custom(self):
        """Test mock trade creation with custom parameters."""
        trade = MockIBSetup.create_mock_trade(status='Pending', order_id=999)
        self.assertEqual(trade.orderStatus.status, 'Pending')
        self.assertEqual(trade.order.orderId, 999)
    
    def test_create_successful_trading_mocks(self):
        """Test creation of complete trading mock setup."""
        mocks = MockIBSetup.create_successful_trading_mocks()
        
        self.assertIn('ib', mocks)
        self.assertIn('ticker', mocks)
        self.assertIn('buy_trade', mocks)
        self.assertIn('stop_trade', mocks)
        
        # Verify the IB mock is configured correctly
        self.assertEqual(mocks['ticker'].last, 150.0)
        self.assertEqual(mocks['buy_trade'].orderStatus.status, 'Filled')
        self.assertEqual(mocks['stop_trade'].orderStatus.status, 'Submitted')
    
    def test_assert_connection_called(self):
        """Test connection assertion helper."""
        mock_ib = Mock()
        mock_ib.connect.return_value = None
        
        # Call the method we want to test
        mock_ib.connect(host='localhost', port=7497, clientId=1)
        
        # Test the assertion helper
        AssertionHelpers.assert_connection_called(mock_ib, 'localhost', 7497, 1)
    
    def test_assert_orders_placed(self):
        """Test orders placed assertion helper."""
        mock_ib = Mock()
        mock_ib.placeOrder.return_value = Mock()
        
        # Place two orders
        mock_ib.placeOrder('contract1', 'order1')
        mock_ib.placeOrder('contract2', 'order2')
        
        # Test the assertion helper
        AssertionHelpers.assert_orders_placed(mock_ib, expected_calls=2)
    
    def test_create_trade_result_defaults(self):
        """Test trade result creation with defaults."""
        result = TestDataFactory.create_trade_result()
        
        self.assertEqual(result['symbol'], 'AAPL')
        self.assertEqual(result['quantity'], 10)
        self.assertEqual(result['entry_price'], 150.0)
        self.assertEqual(result['trail_percent'], 2.0)
        self.assertIsNotNone(result['buy_trade'])
        self.assertIsNotNone(result['stop_trade'])
    
    def test_create_trade_result_custom(self):
        """Test trade result creation with custom values."""
        result = TestDataFactory.create_trade_result(
            symbol='MSFT', 
            quantity=25, 
            price=200.0, 
            trail_percent=3.0
        )
        
        self.assertEqual(result['symbol'], 'MSFT')
        self.assertEqual(result['quantity'], 25)
        self.assertEqual(result['entry_price'], 200.0)
        self.assertEqual(result['trail_percent'], 3.0)
    
    def test_create_cli_test_cases(self):
        """Test CLI test cases factory."""
        test_cases = TestDataFactory.create_cli_test_cases()
        
        self.assertIsInstance(test_cases, list)
        self.assertGreater(len(test_cases), 0)
        
        # Check structure of first test case
        first_case = test_cases[0]
        self.assertEqual(len(first_case), 4)  # args, symbol, quantity, trail_percent
        
        # Verify some known test cases
        symbols = [case[1] for case in test_cases]
        self.assertIn('AAPL', symbols)
        self.assertIn('MSFT', symbols)
    
    def test_create_price_quantity_test_cases(self):
        """Test price/quantity test cases factory."""
        test_cases = TestDataFactory.create_price_quantity_test_cases()
        
        self.assertIsInstance(test_cases, list)
        self.assertGreater(len(test_cases), 0)
        
        # Check structure
        for price, expected_quantity in test_cases:
            self.assertIsInstance(price, float)
            self.assertIsInstance(expected_quantity, int)
            self.assertGreater(expected_quantity, 0)


if __name__ == '__main__':
    unittest.main()
