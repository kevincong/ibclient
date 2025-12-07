import { useState, useEffect } from 'react';
import './PositionsPanel.css';
import { API_BASE_URL, POSITIONS_REFRESH_INTERVAL } from '../config/api';

function PositionsPanel() {
  const [positions, setPositions] = useState([]);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState({ type: '', text: '' });

  const fetchPositions = async () => {
    try {
      const response = await fetch(`${API_BASE_URL}/positions/`);
      const data = await response.json();

      if (response.ok && data.success) {
        setPositions(data.data || []);
      } else {
        setMessage({ type: 'error', text: 'Failed to fetch positions' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    }
  };

  useEffect(() => {
    fetchPositions();
    const interval = setInterval(fetchPositions, POSITIONS_REFRESH_INTERVAL);
    return () => clearInterval(interval);
  }, []);

  const closePosition = async (symbol) => {
    setLoading(true);
    setMessage({ type: '', text: '' });

    try {
      const response = await fetch(`${API_BASE_URL}/positions/close/${symbol}`, {
        method: 'POST'
      });
      const data = await response.json();

      if (response.ok && data.success) {
        setMessage({ type: 'success', text: `Closed position for ${symbol}` });
        await fetchPositions();
      } else {
        setMessage({ type: 'error', text: data.detail || 'Failed to close position' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    } finally {
      setLoading(false);
    }
  };

  const closeAllPositions = async () => {
    if (!window.confirm('Are you sure you want to close ALL positions?')) {
      return;
    }

    setLoading(true);
    setMessage({ type: '', text: '' });

    try {
      const response = await fetch(`${API_BASE_URL}/positions/close-all`, {
        method: 'POST'
      });
      const data = await response.json();

      if (response.ok && data.success) {
        setMessage({ type: 'success', text: 'All positions closed successfully' });
        await fetchPositions();
      } else {
        setMessage({ type: 'error', text: data.detail || 'Failed to close all positions' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: error.message });
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="positions-panel">
      <div className="positions-header">
        <h2>Current Positions</h2>
        {positions.length > 0 && (
          <button
            onClick={closeAllPositions}
            disabled={loading}
            className="close-all-btn"
          >
            Close All Positions
          </button>
        )}
      </div>

      {message.text && (
        <div className={`message ${message.type}`}>
          {message.text}
          {message.type === 'error' && (
            <button
              onClick={() => {
                setMessage({ type: '', text: '' });
                fetchPositions();
              }}
              className="retry-btn"
            >
              Retry
            </button>
          )}
        </div>
      )}

      {positions.length === 0 ? (
        <div className="no-positions">No open positions</div>
      ) : (
        <div className="positions-table-wrapper">
          <table className="positions-table">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Position</th>
                <th>Avg Cost</th>
                <th>Market Price</th>
                <th>Market Value</th>
                <th>Unrealized P&L</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {positions.map((position, index) => (
                <tr key={index}>
                  <td className="symbol">{position.symbol || position.contract?.symbol}</td>
                  <td className={position.position > 0 ? 'positive' : 'negative'}>
                    {position.position}
                  </td>
                  <td>${position.avgCost?.toFixed(2) || '0.00'}</td>
                  <td>${position.marketPrice?.toFixed(2) || '0.00'}</td>
                  <td>${position.marketValue?.toFixed(2) || '0.00'}</td>
                  <td className={position.unrealizedPNL >= 0 ? 'positive' : 'negative'}>
                    ${position.unrealizedPNL?.toFixed(2) || '0.00'}
                  </td>
                  <td>
                    <button
                      onClick={() => closePosition(position.symbol || position.contract?.symbol)}
                      disabled={loading}
                      className="close-btn"
                    >
                      Close
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default PositionsPanel;
