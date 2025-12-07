import { useState, useEffect } from 'react';
import './AccountInfo.css';
import { API_BASE_URL } from '../config/api';

function AccountInfo() {
  const [accountData, setAccountData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const fetchAccountData = async () => {
    setLoading(true);
    setError('');

    try {
      const response = await fetch(`${API_BASE_URL}/account/profile`);
      const data = await response.json();

      if (response.ok && data.success) {
        setAccountData(data.data);
      } else {
        setError(data.detail || 'Failed to fetch account data');
      }
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAccountData();
    const interval = setInterval(fetchAccountData, 30000); // Refresh every 30 seconds
    return () => clearInterval(interval);
  }, []);

  if (loading && !accountData) {
    return (
      <div className="account-info loading">
        <p>Loading account info...</p>
      </div>
    );
  }

  if (error) {
    return (
      <div className="account-info error">
        <p>Error: {error}</p>
        <button onClick={fetchAccountData} className="retry-btn">
          Retry
        </button>
      </div>
    );
  }

  if (!accountData) {
    return null;
  }

  return (
    <div className="account-info">
      <h3>Account Summary</h3>
      <div className="account-grid">
        {accountData.map((item, index) => (
          <div key={index} className="account-item">
            <span className="account-label">{item.tag || item.account}</span>
            <span className="account-value">
              {typeof item.value === 'number'
                ? `$${item.value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
                : item.value}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

export default AccountInfo;
