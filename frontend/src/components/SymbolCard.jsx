import { useState } from 'react';
import TradingViewWidget from './TradingViewWidget';
import { API_BASE_URL } from '../config/api';
import './SymbolCard.css';

function SymbolCard({ symbol, position = 0, unrealizedPNL = 0, loadDelay = 0 }) {
  const [formData, setFormData] = useState({
    action: 'BUY',
    quantity: 100,
    orderType: 'market',
    limitPrice: '',
    stopPrice: '',
    trailingPercent: ''
  });
  const [loading, setLoading] = useState(false);
  const [quickLoading, setQuickLoading] = useState(null);
  const [message, setMessage] = useState({ type: '', text: '' });

  const handleChange = (e) => {
    const { name, value } = e.target;
    setFormData(prev => ({
      ...prev,
      [name]: value
    }));
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setLoading(true);
    setMessage({ type: '', text: '' });

    try {
      let endpoint = '';
      let body = {
        symbol: symbol,
        action: formData.action,
        quantity: parseInt(formData.quantity)
      };

      switch (formData.orderType) {
        case 'market':
          endpoint = `${API_BASE_URL}/orders/market`;
          break;
        case 'limit':
          endpoint = `${API_BASE_URL}/orders/limit`;
          body.limit_price = parseFloat(formData.limitPrice);
          break;
        case 'stop':
          endpoint = `${API_BASE_URL}/orders/stop`;
          body.stop_price = parseFloat(formData.stopPrice);
          break;
        case 'trailing-stop':
          endpoint = `${API_BASE_URL}/orders/trailing-stop`;
          body.trailing_percent = parseFloat(formData.trailingPercent);
          break;
        default:
          throw new Error('Invalid order type');
      }

      const response = await fetch(endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body)
      });

      const data = await response.json();

      if (response.ok && data.success) {
        setMessage({ type: 'success', text: 'Order placed!' });
        setTimeout(() => setMessage({ type: '', text: '' }), 3000);
      } else {
        setMessage({ type: 'error', text: data.detail || 'Failed to place order' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    } finally {
      setLoading(false);
    }
  };

  const handleQuickOrder = async (action) => {
    setQuickLoading(action);
    setMessage({ type: '', text: '' });

    try {
      const response = await fetch(`${API_BASE_URL}/orders/quick`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ symbol, action })
      });

      const data = await response.json();

      if (response.ok && data.success) {
        const orderInfo = data.data;
        const orderType = orderInfo.orders[0]?.type || 'executed';
        setMessage({ type: 'success', text: `Quick ${action}: ${orderType}` });
        setTimeout(() => setMessage({ type: '', text: '' }), 3000);
      } else {
        setMessage({ type: 'error', text: data.detail || 'Failed to place quick order' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    } finally {
      setQuickLoading(null);
    }
  };

  return (
    <div className="symbol-card">
      <div className="symbol-card-header">
        <h3>{symbol}</h3>
        {position !== 0 && (
          <div className="position-info">
            <span className={`position-badge ${position > 0 ? 'long' : 'short'}`}>
              {position > 0 ? '+' : ''}{position}
            </span>
            <span className={`pnl-badge ${unrealizedPNL >= 0 ? 'profit' : 'loss'}`}>
              {unrealizedPNL >= 0 ? '+$' : '-$'}{Math.abs(unrealizedPNL).toFixed(2)}
            </span>
          </div>
        )}
      </div>

      <div className="symbol-card-chart">
        <TradingViewWidget symbol={symbol} height="350" loadDelay={loadDelay} />
      </div>

      <div className="symbol-card-order">
        <div className="quick-buttons">
          <button
            type="button"
            className="quick-btn quick-buy"
            onClick={() => handleQuickOrder('BUY')}
            disabled={quickLoading !== null}
          >
            {quickLoading === 'BUY' ? '...' : 'Quick Buy'}
          </button>
          <button
            type="button"
            className="quick-btn quick-sell"
            onClick={() => handleQuickOrder('SELL')}
            disabled={quickLoading !== null}
          >
            {quickLoading === 'SELL' ? '...' : 'Quick Sell'}
          </button>
        </div>
        <form onSubmit={handleSubmit} className="inline-order-form">
          <div className="order-row">
            <select
              name="action"
              value={formData.action}
              onChange={handleChange}
              className={`action-select ${formData.action.toLowerCase()}`}
            >
              <option value="BUY">BUY</option>
              <option value="SELL">SELL</option>
            </select>

            <input
              type="number"
              name="quantity"
              value={formData.quantity}
              onChange={handleChange}
              min="1"
              className="quantity-input"
              placeholder="Qty"
            />

            <select
              name="orderType"
              value={formData.orderType}
              onChange={handleChange}
              className="type-select"
            >
              <option value="market">Market</option>
              <option value="limit">Limit</option>
              <option value="stop">Stop</option>
              <option value="trailing-stop">Trail %</option>
            </select>

            {formData.orderType === 'limit' && (
              <input
                type="number"
                name="limitPrice"
                value={formData.limitPrice}
                onChange={handleChange}
                step="0.01"
                placeholder="Limit $"
                className="price-input"
                required
              />
            )}

            {formData.orderType === 'stop' && (
              <input
                type="number"
                name="stopPrice"
                value={formData.stopPrice}
                onChange={handleChange}
                step="0.01"
                placeholder="Stop $"
                className="price-input"
                required
              />
            )}

            {formData.orderType === 'trailing-stop' && (
              <input
                type="number"
                name="trailingPercent"
                value={formData.trailingPercent}
                onChange={handleChange}
                step="0.1"
                placeholder="Trail %"
                className="price-input"
                required
              />
            )}

            <button type="submit" disabled={loading} className="submit-btn">
              {loading ? '...' : 'Send'}
            </button>
          </div>

          {message.text && (
            <div className={`order-message ${message.type}`}>
              {message.text}
              {message.type === 'error' && (
                <button
                  type="button"
                  onClick={() => setMessage({ type: '', text: '' })}
                  className="dismiss-btn"
                >
                  X
                </button>
              )}
            </div>
          )}
        </form>
      </div>
    </div>
  );
}

export default SymbolCard;
