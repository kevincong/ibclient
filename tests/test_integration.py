#!/usr/bin/env python3

import unittest
import tempfile
import os
import subprocess
import json
import sys
from unittest.mock import Mock, patch
from io import StringIO

# Add parent directory to path to import main module
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import trailing_stop_trader


class TestIntegration(unittest.TestCase):
    """Integration tests that test the full application workflow with paper trading."""
    
    def setUp(self):
        """Set up test fixtures before each test method."""
        self.test_config = {
            "paper_trading": {
                "host": "127.0.0.1",
                "port": 7497,
                "client_id": 1
            }
        }
        
        # Create temporary config file
        self.temp_config = tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False)
        json.dump(self.test_config, self.temp_config)
        self.temp_config.close()
        
    def tearDown(self):
        """Clean up after each test."""
        if os.path.exists(self.temp_config.name):
            os.unlink(self.temp_config.name)
    
    def test_config_file_loading_integration(self):
        """Test that the application correctly loads and validates config files."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        
        # Verify config was loaded correctly
        self.assertEqual(trader.config, self.test_config)
        
        # Test that required section exists
        self.assertIn('paper_trading', trader.config)
        
        # Test that all required keys exist
        config = trader.config['paper_trading']
        self.assertIn('host', config)
        self.assertIn('port', config)
        self.assertIn('client_id', config)
    
    def test_invalid_config_file_integration(self):
        """Test handling of invalid config files."""
        # Create invalid JSON config
        invalid_config = tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False)
        invalid_config.write('{"invalid": json}')  # Invalid JSON
        invalid_config.close()
        
        try:
            with patch('sys.exit') as mock_exit:
                with patch('builtins.print') as mock_print:
                    trailing_stop_trader.StockTrader(invalid_config.name)
                
                mock_print.assert_called_with(f"Invalid JSON in config file {invalid_config.name}")
                mock_exit.assert_called_with(1)
        finally:
            os.unlink(invalid_config.name)
    
    def test_cli_argument_parsing_integration(self):
        """Test command line argument parsing with various combinations."""
        test_cases = [
            # (args, expected_symbol, expected_quantity, expected_trail_percent)
            (['AAPL'], 'AAPL', None, 2.0),
            (['MSFT', '--quantity', '50'], 'MSFT', 50, 2.0),
            (['GOOGL', '--trail-percent', '3.5'], 'GOOGL', None, 3.5),
            (['NVDA', '--quantity', '25', '--trail-percent', '1.5'], 'NVDA', 25, 1.5),
            (['aapl'], 'AAPL', None, 2.0),  # Test case conversion
        ]
        
        for args, expected_symbol, expected_quantity, expected_trail_percent in test_cases:
            with self.subTest(args=args):
                with patch('sys.argv', ['trailing_stop_trader.py'] + args):
                    with patch('trailing_stop_trader.StockTrader') as mock_trader_class:
                        with patch('builtins.print'):
                            mock_trader = Mock()
                            mock_trader_class.return_value = mock_trader
                            mock_trader.get_stock_price.return_value = 150.0
                            mock_trader.place_buy_order_with_trailing_stop.return_value = None
                            
                            trailing_stop_trader.main()
                            
                            # Verify trader was created with correct config
                            mock_trader_class.assert_called_once_with('config.json')
                            
                            # Verify connect was called with paper_trading mode
                            mock_trader.connect.assert_called_once_with('paper_trading')
                            
                            # Verify order placement with correct parameters
                            if expected_quantity is None:
                                # Auto-calculated quantity: 1000 / 150.0 = 6.67 -> 6
                                expected_quantity = 6
                            
                            mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
                                symbol=expected_symbol,
                                quantity=expected_quantity,
                                trail_percent=expected_trail_percent
                            )
    
    def test_full_workflow_with_mocked_ib(self):
        """Test complete trading workflow with mocked IB connection."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        
        # Mock the IB connection and API calls
        mock_ib = Mock()
        trader.ib = mock_ib
        
        # Mock stock contract creation
        mock_stock = Mock()
        mock_stock.symbol = 'AAPL'
        
        # Mock ticker data
        mock_ticker = Mock()
        mock_ticker.last = 150.0
        mock_ticker.close = 149.0
        mock_ib.reqMktData.return_value = mock_ticker
        
        # Mock successful buy trade
        mock_buy_trade = Mock()
        mock_buy_trade.orderStatus.status = 'Filled'
        mock_buy_trade.order.orderId = 12345
        
        # Mock trailing stop trade
        mock_stop_trade = Mock()
        mock_stop_trade.order.orderId = 12346
        
        mock_ib.placeOrder.side_effect = [mock_buy_trade, mock_stop_trade]
        
        with patch('trailing_stop_trader.Stock', return_value=mock_stock):
            with patch('trailing_stop_trader.MarketOrder') as mock_market_order:
                with patch('trailing_stop_trader.Order') as mock_order:
                    with patch('builtins.print') as mock_print:
                        # Test the complete workflow
                        trader.connect('paper_trading')
                        result = trader.place_buy_order_with_trailing_stop('AAPL', 10, 2.0)
                        trader.disconnect()
        
        # Verify all steps were executed
        mock_ib.connect.assert_called_once_with(
            host='127.0.0.1',
            port=7497,
            clientId=1
        )
        
        # Verify stock price was retrieved
        mock_ib.reqMktData.assert_called()
        mock_ib.sleep.assert_called()
        
        # Verify orders were placed
        self.assertEqual(mock_ib.placeOrder.call_count, 2)
        
        # Verify successful result
        self.assertIsNotNone(result)
        self.assertEqual(result['symbol'], 'AAPL')
        self.assertEqual(result['quantity'], 10)
        self.assertEqual(result['entry_price'], 150.0)
        self.assertEqual(result['trail_percent'], 2.0)
        
        # Verify disconnect was called
        mock_ib.disconnect.assert_called_once()
    
    def test_error_handling_integration(self):
        """Test error handling throughout the complete workflow."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        mock_ib = Mock()
        trader.ib = mock_ib
        
        # Test connection error
        mock_ib.connect.side_effect = Exception("Connection failed")
        
        with patch('sys.exit') as mock_exit:
            with patch('builtins.print') as mock_print:
                trader.connect('paper_trading')
                
                mock_print.assert_called_with("Failed to connect to IB: Connection failed")
                mock_exit.assert_called_with(1)
    
    def test_quantity_calculation_integration(self):
        """Test quantity auto-calculation with various stock prices."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        mock_ib = Mock()
        trader.ib = mock_ib
        
        test_prices = [
            # (price, expected_quantity)
            (100.0, 10),    # 1000 / 100 = 10
            (50.0, 20),     # 1000 / 50 = 20
            (200.0, 5),     # 1000 / 200 = 5
            (1000.0, 1),    # 1000 / 1000 = 1
            (2000.0, 1),    # 1000 / 2000 = 0.5 -> max(1, 0) = 1
            (33.33, 30),    # 1000 / 33.33 = 30.003 -> 30
        ]
        
        for price, expected_quantity in test_prices:
            with self.subTest(price=price):
                # Mock ticker data
                mock_ticker = Mock()
                mock_ticker.last = price
                mock_ticker.close = price - 1
                mock_ib.reqMktData.return_value = mock_ticker
                
                # Mock stock creation
                with patch('trailing_stop_trader.Stock'):
                    actual_price = trader.get_stock_price('TEST')
                    
                    # Calculate expected quantity using same logic as main()
                    calculated_quantity = max(1, int(1000 / actual_price))
                    
                    self.assertEqual(actual_price, price)
                    self.assertEqual(calculated_quantity, expected_quantity)
    
    def test_subprocess_execution_integration(self):
        """Test running the script as a subprocess to verify CLI integration."""
        # Create a simple test that doesn't require actual IB connection
        script_content = f"""
import sys
sys.path.insert(0, '{os.path.dirname(os.path.dirname(__file__))}')
import trailing_stop_trader
from unittest.mock import Mock, patch

# Mock everything to avoid actual IB connection
with patch('trailing_stop_trader.StockTrader') as mock_trader_class:
    mock_trader = Mock()
    mock_trader_class.return_value = mock_trader
    mock_trader.get_stock_price.return_value = 100.0
    mock_trader.place_buy_order_with_trailing_stop.return_value = None
    
    # Override sys.argv for this test
    original_argv = sys.argv
    sys.argv = ['trailing_stop_trader.py', 'AAPL', '--quantity', '5', '--trail-percent', '1.5']
    
    try:
        trailing_stop_trader.main()
        print("SUCCESS: Script executed without errors")
        
        # Verify the correct calls were made
        mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
            symbol='AAPL',
            quantity=5,
            trail_percent=1.5
        )
        print("SUCCESS: Correct parameters passed")
        
    except Exception as e:
        print(f"ERROR: {{e}}")
        sys.exit(1)
    finally:
        sys.argv = original_argv
"""
        
        # Write the test script to a temporary file
        with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as test_script:
            test_script.write(script_content)
            test_script_path = test_script.name
        
        try:
            # Run the test script as a subprocess
            result = subprocess.run(
                [sys.executable, test_script_path],
                capture_output=True,
                text=True,
                timeout=10
            )
            
            # Check that the script executed successfully
            self.assertEqual(result.returncode, 0, f"Script failed with output: {result.stderr}")
            self.assertIn("SUCCESS: Script executed without errors", result.stdout)
            self.assertIn("SUCCESS: Correct parameters passed", result.stdout)
            
        finally:
            os.unlink(test_script_path)
    
    def test_config_validation_integration(self):
        """Test that the application properly validates paper trading config."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        mock_ib = Mock()
        trader.ib = mock_ib
        
        with patch('builtins.print') as mock_print:
            trader.connect('paper_trading')
            
            # Should use paper_trading config
            mock_ib.connect.assert_called_once_with(
                host='127.0.0.1',
                port=7497,
                clientId=1
            )
    
    def test_error_recovery_integration(self):
        """Test that the application handles and recovers from various error conditions."""
        trader = trailing_stop_trader.StockTrader(self.temp_config.name)
        mock_ib = Mock()
        trader.ib = mock_ib
        
        # Test price retrieval failure
        mock_ticker = Mock()
        mock_ticker.last = None
        mock_ticker.close = None
        mock_ib.reqMktData.return_value = mock_ticker
        
        with patch('trailing_stop_trader.Stock'):
            with self.assertRaises(ValueError) as context:
                trader.get_stock_price('INVALID_SYMBOL')
            
            self.assertIn("Could not get price for INVALID_SYMBOL", str(context.exception))
        
        # Test order placement failure
        mock_ib.placeOrder.side_effect = Exception("Order placement failed")
        
        with patch('trailing_stop_trader.Stock'):
            with patch.object(trader, 'get_stock_price', return_value=100.0):
                with patch('builtins.print') as mock_print:
                    result = trader.place_buy_order_with_trailing_stop('TEST', 10, 2.0)
                    
                    self.assertIsNone(result)
                    # Should print error message
                    mock_print.assert_any_call("Error placing orders: Order placement failed")
    
    def test_end_to_end_trading_simulation(self):
        """Test a complete end-to-end trading simulation."""
        with patch('sys.argv', ['trailing_stop_trader.py', 'AAPL', '--quantity', '10', '--trail-percent', '2.5']):
            with patch('trailing_stop_trader.StockTrader') as mock_trader_class:
                # Setup mock trader
                mock_trader = Mock()
                mock_trader_class.return_value = mock_trader
                
                # Mock successful trading flow
                mock_trader.get_stock_price.return_value = 175.0
                mock_trader.place_buy_order_with_trailing_stop.return_value = {
                    'buy_trade': Mock(order=Mock(orderId=1001)),
                    'stop_trade': Mock(order=Mock(orderId=1002)),
                    'symbol': 'AAPL',
                    'quantity': 10,
                    'entry_price': 175.0,
                    'trail_percent': 2.5
                }
                
                with patch('builtins.print') as mock_print:
                    trailing_stop_trader.main()
                
                # Verify complete workflow
                mock_trader_class.assert_called_once()
                mock_trader.connect.assert_called_once_with('paper_trading')
                mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
                    symbol='AAPL',
                    quantity=10,
                    trail_percent=2.5
                )
                mock_trader.disconnect.assert_called_once()
                
                # Verify trade summary was printed
                mock_print.assert_any_call("\nTrade Summary:")
                mock_print.assert_any_call("Symbol: AAPL")
                mock_print.assert_any_call("Quantity: 10")
                mock_print.assert_any_call("Entry Price: $175.00")
                mock_print.assert_any_call("Trailing Stop: 2.5%")
    
    def test_auto_quantity_calculation_integration(self):
        """Test auto quantity calculation in full workflow."""
        with patch('sys.argv', ['trailing_stop_trader.py', 'TSLA']):  # No quantity specified
            with patch('trailing_stop_trader.StockTrader') as mock_trader_class:
                mock_trader = Mock()
                mock_trader_class.return_value = mock_trader
                
                # Mock price that results in specific quantity calculation
                mock_trader.get_stock_price.return_value = 250.0  # 1000/250 = 4 shares
                mock_trader.place_buy_order_with_trailing_stop.return_value = None
                
                with patch('builtins.print') as mock_print:
                    trailing_stop_trader.main()
                
                # Verify auto-calculation was used
                mock_trader.place_buy_order_with_trailing_stop.assert_called_once_with(
                    symbol='TSLA',
                    quantity=4,  # 1000 / 250 = 4
                    trail_percent=2.0
                )
                
                # Verify auto-calculation message was printed
                mock_print.assert_any_call("Auto-calculated quantity: 4 shares ($250.00 per share)")


if __name__ == '__main__':
    unittest.main()
