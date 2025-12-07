import { useState } from 'react';
import './OrderForm.css';
import { API_BASE_URL } from '../config/api';

function OrderForm() {
  const [formData, setFormData] = useState({
    symbol: '',
    action: 'BUY',
    quantity: 100,
    orderType: 'market',
    limitPrice: '',
    stopPrice: '',
    trailingPercent: ''
  });
  const [loading, setLoading] = useState(false);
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
        symbol: formData.symbol.toUpperCase(),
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
        setMessage({ type: 'success', text: 'Order placed successfully!' });
        // Reset form
        setFormData(prev => ({
          ...prev,
          symbol: '',
          limitPrice: '',
          stopPrice: '',
          trailingPercent: ''
        }));
      } else {
        setMessage({ type: 'error', text: data.detail || 'Failed to place order' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="order-form">
      <h2>Place Order</h2>
      <form onSubmit={handleSubmit}>
        <div className="form-group">
          <label htmlFor="symbol">Symbol</label>
          <input
            type="text"
            id="symbol"
            name="symbol"
            value={formData.symbol}
            onChange={handleChange}
            placeholder="e.g., AAPL"
            required
          />
        </div>

        <div className="form-group">
          <label htmlFor="action">Action</label>
          <select
            id="action"
            name="action"
            value={formData.action}
            onChange={handleChange}
            required
          >
            <option value="BUY">BUY (Long)</option>
            <option value="SELL">SELL (Short)</option>
          </select>
        </div>

        <div className="form-group">
          <label htmlFor="quantity">Quantity</label>
          <input
            type="number"
            id="quantity"
            name="quantity"
            value={formData.quantity}
            onChange={handleChange}
            min="1"
            required
          />
        </div>

        <div className="form-group">
          <label htmlFor="orderType">Order Type</label>
          <select
            id="orderType"
            name="orderType"
            value={formData.orderType}
            onChange={handleChange}
            required
          >
            <option value="market">Market</option>
            <option value="limit">Limit</option>
            <option value="stop">Stop</option>
            <option value="trailing-stop">Trailing Stop</option>
          </select>
        </div>

        {formData.orderType === 'limit' && (
          <div className="form-group">
            <label htmlFor="limitPrice">Limit Price</label>
            <input
              type="number"
              id="limitPrice"
              name="limitPrice"
              value={formData.limitPrice}
              onChange={handleChange}
              step="0.01"
              placeholder="0.00"
              required
            />
          </div>
        )}

        {formData.orderType === 'stop' && (
          <div className="form-group">
            <label htmlFor="stopPrice">Stop Price</label>
            <input
              type="number"
              id="stopPrice"
              name="stopPrice"
              value={formData.stopPrice}
              onChange={handleChange}
              step="0.01"
              placeholder="0.00"
              required
            />
          </div>
        )}

        {formData.orderType === 'trailing-stop' && (
          <div className="form-group">
            <label htmlFor="trailingPercent">Trailing Percent (%)</label>
            <input
              type="number"
              id="trailingPercent"
              name="trailingPercent"
              value={formData.trailingPercent}
              onChange={handleChange}
              step="0.1"
              placeholder="0.0"
              required
            />
          </div>
        )}

        {message.text && (
          <div className={`message ${message.type}`}>
            {message.text}
            {message.type === 'error' && (
              <button
                type="button"
                onClick={() => setMessage({ type: '', text: '' })}
                className="retry-btn"
              >
                Dismiss
              </button>
            )}
          </div>
        )}

        <button type="submit" disabled={loading} className="submit-btn">
          {loading ? 'Placing Order...' : 'Place Order'}
        </button>
      </form>
    </div>
  );
}

export default OrderForm;
