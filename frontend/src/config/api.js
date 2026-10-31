export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000';
export const POSITIONS_REFRESH_INTERVAL = 5000;
export const TOP_TRADE_RATE_REFRESH_INTERVAL = 60000;
export const WIDGET_LOAD_DELAY = 2000;

export const API_ENDPOINTS = {
  positions: `${API_BASE_URL}/positions/`,
  topTradeRate: `${API_BASE_URL}/watchlist/top-trade-rate`,
};
