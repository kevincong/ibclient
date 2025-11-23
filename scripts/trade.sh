#!/bin/bash

# Simple wrapper script for trailing_stop_trader.py using venv

# Get the directory where this script is located
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Execute the Python script using .venv python
"$SCRIPT_DIR/.venv/bin/python" "$SCRIPT_DIR/trailing_stop_trader.py" "$@"
