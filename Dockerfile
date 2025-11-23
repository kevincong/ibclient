# Use Python 3.13 slim image as base
FROM python:3.13-slim

# Set working directory in container
WORKDIR /app

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Install system dependencies if needed
RUN apt-get update && apt-get install -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better Docker layer caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY scripts/trailing_stop_trader.py .
COPY test_connection.py .
COPY config.json .
COPY scripts/trade.sh .

# Make shell script executable
RUN chmod +x trade.sh

# Create non-root user for security
RUN useradd --create-home --shell /bin/bash trader
USER trader

# Set default command
ENTRYPOINT ["python", "trailing_stop_trader.py"]
CMD ["--help"]

# Environment variables for IB credentials (optional - overrides config.json)
# Paper Trading:
#   IB_PAPER_TRADING_USERNAME - Your IB paper trading username
#   IB_PAPER_TRADING_PASSWORD - Your IB paper trading password
# Live Trading:
#   IB_LIVE_TRADING_USERNAME  - Your IB live trading username
#   IB_LIVE_TRADING_PASSWORD  - Your IB live trading password
#
# Example usage:
# docker run -e IB_PAPER_TRADING_USERNAME=myuser -e IB_PAPER_TRADING_PASSWORD=mypass ib-trader AAPL
# docker run -v $(pwd)/config.json:/app/config.json ib-trader AAPL --quantity 10
