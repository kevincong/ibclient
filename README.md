# Interactive Brokers Trailing Stop Trader

A Python application for automated trading with Interactive Brokers (IB) that places buy orders with trailing stop losses. The application supports both paper trading (for testing) and live trading modes.

## Features

- 🎯 **Automated Trading**: Place buy orders with automatic trailing stop losses
- 📊 **Smart Quantity Calculation**: Auto-calculate shares based on target investment amount
- 🔒 **Secure Credentials**: Support for environment variables to keep credentials safe
- 🐳 **Docker Ready**: Containerized deployment with Docker support
- 🧪 **Comprehensive Testing**: 99% test coverage with unit and integration tests
- 🔄 **Paper & Live Trading**: Support for both testing and live trading modes
- ⚙️ **Configurable**: Flexible configuration via JSON file and environment variables

## Installation

### Prerequisites

- Python 3.13+
- Interactive Brokers TWS or IB Gateway running
- IB account with API access enabled

### Setup

1. **Clone the repository**:
   ```bash
   git clone <repository-url>
   cd ibclient
   ```

2. **Create virtual environment**:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure credentials** (choose one method):

   **Method A: Update config.json**
   ```json
   {
     "paper_trading": {
       "host": "127.0.0.1",
       "port": 7497,
       "client_id": 1,
       "username": "your_paper_username",
       "password": "your_actual_password"
     },
     "live_trading": {
       "host": "127.0.0.1",
       "port": 7497,
       "client_id": 2,
       "username": "your_live_username",
       "password": "your_actual_password"
     }
   }
   ```

   **Method B: Use environment variables** (recommended for security)
   ```bash
   export IB_PAPER_TRADING_USERNAME="your_username"
   export IB_PAPER_TRADING_PASSWORD="your_password"
   export IB_LIVE_TRADING_USERNAME="your_live_username"
   export IB_LIVE_TRADING_PASSWORD="your_live_password"
   ```

## Usage

### Command Line Interface

**Basic usage:**
```bash
python trailing_stop_trader.py AAPL
```

**With custom parameters:**
```bash
python trailing_stop_trader.py MSFT --quantity 50 --trail-percent 3.0 --mode paper_trading
```

**Using the shell wrapper:**
```bash
./trade.sh GOOGL --quantity 25 --trail-percent 1.5
```

### Available Options

- `symbol` - Stock symbol to trade (required)
- `--quantity NUM` - Number of shares to buy (default: auto-calculated)
- `--trail-percent NUM` - Trailing stop percentage (default: 2.0%)
- `--mode MODE` - Trading mode: `paper_trading` or `live_trading` (default: paper_trading)
- `--config FILE` - Config file path (default: config.json)

### Examples

```bash
# Buy AAPL with auto-calculated quantity and 2% trailing stop
./trade.sh AAPL

# Buy 50 shares of Microsoft with 3% trailing stop
./trade.sh MSFT --quantity 50 --trail-percent 3.0

# Trade Tesla in live trading mode (be careful!)
./trade.sh TSLA --mode live_trading --quantity 10

# Use custom config file
./trade.sh NVDA --config my_config.json
```

## Docker Usage

### Build the Docker image
```bash
docker build -t ib-trader .
```

### Run with environment variables
```bash
docker run \
  -e IB_PAPER_TRADING_USERNAME=your_username \
  -e IB_PAPER_TRADING_PASSWORD=your_password \
  ib-trader AAPL --quantity 10
```

### Run with config file mounted
```bash
docker run -v $(pwd)/config.json:/app/config.json ib-trader MSFT --trail-percent 2.5
```

### Show help
```bash
docker run ib-trader --help
```

## Configuration

The application uses a JSON configuration file with the following structure:

```json
{
  "paper_trading": {
    "host": "127.0.0.1",
    "port": 7497,
    "client_id": 1,
    "username": "your_paper_username",
    "password": "YOUR_PASSWORD_HERE"
  },
  "live_trading": {
    "host": "127.0.0.1",
    "port": 7496,
    "client_id": 2,
    "username": "your_live_username", 
    "password": "YOUR_PASSWORD_HERE"
  },
  "default_mode": "paper_trading",
  "price_wait_seconds": 2,
  "order_wait_seconds": 3,
  "default_target_amount": 1000,
  "default_trail_percent": 2.0
}
```

### Environment Variables

Environment variables override config.json values when set:

| Variable | Description |
|----------|-------------|
| `IB_PAPER_TRADING_USERNAME` | Paper trading username |
| `IB_PAPER_TRADING_PASSWORD` | Paper trading password |
| `IB_LIVE_TRADING_USERNAME` | Live trading username |
| `IB_LIVE_TRADING_PASSWORD` | Live trading password |

## Testing

Run the comprehensive test suite:

```bash
# Run all tests
python run_tests.py

# Run with coverage
coverage run -m pytest tests/
coverage report
coverage html  # Generate HTML report
```

### Test Coverage
- **Overall Coverage**: 99%
- **Unit Tests**: 43 test cases
- **Integration Tests**: 11 test cases  
- **Connection Tests**: 12 test cases

## Development

### Project Structure
```
ibclient/
├── trailing_stop_trader.py    # Main application
├── test_connection.py         # Connection testing utility
├── config.json               # Configuration file
├── trade.sh                  # Shell wrapper script
├── run_tests.py              # Test runner
├── requirements.txt          # Python dependencies
├── Dockerfile               # Docker configuration
├── .dockerignore            # Docker ignore file
└── tests/                   # Test suite
    ├── test_trailing_stop_trader.py
    ├── test_integration.py
    ├── test_connection_tester.py
    ├── test_test_utils.py
    └── test_utils.py
```

### Adding New Features

1. Write tests first (TDD approach)
2. Implement the feature
3. Ensure all tests pass: `python run_tests.py`
4. Update documentation

## Safety & Risk Management

⚠️ **Important Safety Notes:**

- **Always test with paper trading first** before using live trading
- **Use appropriate position sizing** - never risk more than you can afford to lose
- **Monitor your positions** - trailing stops are not guaranteed in volatile markets
- **Keep TWS/Gateway running** - the application requires an active IB connection
- **Check your connection** - use `python test_connection.py` to verify setup

## Interactive Brokers Setup

1. **Enable API Access**:
   - In TWS/Gateway, go to Global Configuration → API → Settings
   - Enable "Enable ActiveX and Socket Clients" 
   - Set trusted IP address (usually 127.0.0.1 for local)

2. **Default Ports**:
   - Paper Trading (TWS): 7497
   - Paper Trading (Gateway): 4002  
   - Live Trading (TWS): 7496
   - Live Trading (Gateway): 4001

3. **Client ID**: Must be unique for each application instance

## Troubleshooting

### Common Issues

**Connection Failed**:
- Ensure TWS/IB Gateway is running
- Check API settings are enabled
- Verify correct host/port in config
- Run `python test_connection.py` to diagnose

**Authentication Issues**:
- Verify username/password in config.json or environment variables
- Check that API access is enabled for your account

**Order Not Filled**:
- Check market hours
- Verify sufficient buying power
- Review order details in TWS

**Docker Issues**:
- Ensure config.json is properly mounted
- Check environment variables are set correctly
- Verify network connectivity from container

## Contributing

1. Fork the repository
2. Create a feature branch
3. Add tests for new functionality  
4. Ensure all tests pass
5. Submit a pull request

## License

This project is for educational and personal use. Please ensure compliance with Interactive Brokers' API terms of service and applicable trading regulations.

## Disclaimer

This software is provided as-is for educational purposes. Trading involves substantial risk of loss. The authors assume no responsibility for trading losses. Always test thoroughly with paper trading before using real money.
