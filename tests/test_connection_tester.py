#!/usr/bin/env python3

import unittest
from unittest.mock import Mock, patch, mock_open
import json
import sys
import os

# Add parent directory to path to import main module
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_connection import ConnectionTester
from tests.test_utils import TestConfigManager, MockIBSetup


class TestConnectionTester(unittest.TestCase):
    
    def setUp(self):
        """Set up test fixtures before each test method."""
        self.config_data = TestConfigManager.create_valid_config()
        
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_connection_tester_init(self, mock_json_load, mock_file):
        """Test ConnectionTester initialization."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester('test_config.json')
        
        self.assertIsNotNone(tester.ib)
        self.assertIsNotNone(tester.trader)
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_successful_connection(self, mock_json_load, mock_file):
        """Test successful connection and account info display."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        
        # Mock IB connection and responses
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.reqCurrentTime.return_value = "2024-01-01 10:00:00"
        mock_ib.managedAccounts.return_value = ["DU123456"]
        
        # Mock account summary
        mock_summary_item = Mock()
        mock_summary_item.tag = "NetLiquidation"
        mock_summary_item.value = "10000.00"
        mock_summary_item.currency = "USD"
        mock_ib.accountSummary.return_value = [mock_summary_item]
        
        # Mock positions
        mock_position = Mock()
        mock_position.contract.symbol = "AAPL"
        mock_position.position = 100
        mock_ib.positions.return_value = [mock_position]
        
        # Mock orders
        mock_order = Mock()
        mock_order.order.action = "BUY"
        mock_order.order.totalQuantity = 10
        mock_order.contract.symbol = "MSFT"
        mock_order.orderStatus.status = "Filled"
        mock_ib.orders.return_value = [mock_order]
        
        mock_ib.isConnected.return_value = True
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            result = tester.test_connection('paper_trading')
        
        self.assertTrue(result)
        
        # Verify connection info was displayed
        mock_print.assert_any_call("✅ Connection successful!")
        mock_print.assert_any_call("\n📡 Connection Details:")
        
        # Verify account info was displayed
        mock_print.assert_any_call("\n👤 Account Information:")
        
        # Verify disconnect was called
        mock_ib.disconnect.assert_called_once()
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_connection_failure(self, mock_json_load, mock_file):
        """Test connection failure handling."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        tester.trader = Mock()
        tester.trader.connect.side_effect = Exception("Connection failed")
        
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.isConnected.return_value = False
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            result = tester.test_connection('paper_trading')
        
        self.assertFalse(result)
        mock_print.assert_any_call("❌ Connection failed: Connection failed")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_keyboard_interrupt(self, mock_json_load, mock_file):
        """Test keyboard interrupt handling."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        tester.trader = Mock()
        tester.trader.connect.side_effect = KeyboardInterrupt()
        
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.isConnected.return_value = False
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            result = tester.test_connection('paper_trading')
        
        self.assertFalse(result)
        mock_print.assert_any_call("\n❌ Connection test cancelled by user")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_display_connection_info(self, mock_json_load, mock_file):
        """Test connection info display."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.reqCurrentTime.return_value = "2024-01-01 10:00:00"
        mock_ib.managedAccounts.return_value = ["DU123456", "DU789012"]
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            tester._display_connection_info('paper_trading')
        
        mock_print.assert_any_call("\n📡 Connection Details:")
        mock_print.assert_any_call("   Mode: paper_trading")
        mock_print.assert_any_call("   Server Time: 2024-01-01 10:00:00")
        mock_print.assert_any_call("   Managed Accounts: DU123456, DU789012")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_display_account_info_with_data(self, mock_json_load, mock_file):
        """Test account info display with mock data."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        mock_ib = MockIBSetup.create_mock_ib()
        
        # Mock account summary with multiple items
        summary_items = []
        for tag, value, currency in [
            ("NetLiquidation", "10000.00", "USD"),
            ("TotalCashValue", "5000.00", "USD"),
            ("BuyingPower", "15000.00", "USD")
        ]:
            item = Mock()
            item.tag = tag
            item.value = value
            item.currency = currency
            summary_items.append(item)
        
        mock_ib.accountSummary.return_value = summary_items
        mock_ib.positions.return_value = []
        mock_ib.orders.return_value = []
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            tester._display_account_info()
        
        mock_print.assert_any_call("\n👤 Account Information:")
        mock_print.assert_any_call("   Key Metrics:")
        mock_print.assert_any_call("     NetLiquidation: 10000.00 USD")
        mock_print.assert_any_call("     TotalCashValue: 5000.00 USD")
        mock_print.assert_any_call("     BuyingPower: 15000.00 USD")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_display_account_info_error(self, mock_json_load, mock_file):
        """Test account info display with error."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.accountSummary.side_effect = Exception("API Error")
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            tester._display_account_info()
        
        mock_print.assert_any_call("   ⚠️ Could not retrieve account details: API Error")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_disconnect_when_connected(self, mock_json_load, mock_file):
        """Test disconnect when IB is connected."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.isConnected.return_value = True
        tester.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            tester._disconnect()
        
        mock_ib.disconnect.assert_called_once()
        mock_print.assert_called_with("\n🔌 Disconnected from Interactive Brokers")
    
    @patch('builtins.open', new_callable=mock_open)
    @patch('json.load')
    def test_disconnect_when_not_connected(self, mock_json_load, mock_file):
        """Test disconnect when IB is not connected."""
        mock_json_load.return_value = self.config_data
        
        tester = ConnectionTester()
        mock_ib = MockIBSetup.create_mock_ib()
        mock_ib.isConnected.return_value = False
        tester.ib = mock_ib
        
        with patch('builtins.print'):
            tester._disconnect()
        
        mock_ib.disconnect.assert_not_called()


class TestConnectionTesterMain(unittest.TestCase):
    
    def test_main_success(self):
        """Test main function with successful connection."""
        with patch('sys.argv', ['test_connection.py', '--mode', 'paper_trading']):
            with patch('test_connection.ConnectionTester') as mock_tester_class:
                mock_tester = Mock()
                mock_tester_class.return_value = mock_tester
                mock_tester.test_connection.return_value = True
                
                with patch('builtins.print') as mock_print:
                    with patch('sys.exit') as mock_exit:
                        from test_connection import main
                        main()
                
                mock_tester.test_connection.assert_called_once_with('paper_trading')
                mock_print.assert_any_call("🎉 Connection test completed successfully!")
                mock_exit.assert_called_with(0)
    
    def test_main_failure(self):
        """Test main function with connection failure."""
        with patch('sys.argv', ['test_connection.py']):
            with patch('test_connection.ConnectionTester') as mock_tester_class:
                mock_tester = Mock()
                mock_tester_class.return_value = mock_tester
                mock_tester.test_connection.return_value = False
                
                with patch('builtins.print') as mock_print:
                    with patch('sys.exit') as mock_exit:
                        from test_connection import main
                        main()
                
                mock_print.assert_any_call("💥 Connection test failed!")
                mock_exit.assert_called_with(1)
    
    def test_parse_arguments(self):
        """Test argument parsing."""
        with patch('sys.argv', ['test_connection.py', '--mode', 'live_trading', '--config', 'test.json', '-v']):
            from test_connection import parse_arguments
            args = parse_arguments()
            
            self.assertEqual(args.mode, 'live_trading')
            self.assertEqual(args.config, 'test.json')
            self.assertTrue(args.verbose)


if __name__ == '__main__':
    unittest.main()
