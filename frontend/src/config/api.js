// API Configuration
export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000';
export const POSITIONS_REFRESH_INTERVAL = 5000;
export const WIDGET_LOAD_DELAY = 2000;

// API Endpoints
export const API_ENDPOINTS = {
  // Account
  accountProfile: `${API_BASE_URL}/account/profile`,
  accountPortfolio: `${API_BASE_URL}/account/portfolio`,

  // Orders
  ordersMarket: `${API_BASE_URL}/orders/market`,
  ordersLimit: `${API_BASE_URL}/orders/limit`,
  ordersStop: `${API_BASE_URL}/orders/stop`,
  ordersTrailingStop: `${API_BASE_URL}/orders/trailing-stop`,

  // Positions
  positions: `${API_BASE_URL}/positions/`,
  closePosition: (symbol) => `${API_BASE_URL}/positions/close/${symbol}`,
  closeAllPositions: `${API_BASE_URL}/positions/close-all`,

  // Watchlist
  watchlists: `${API_BASE_URL}/watchlist/`,
  watchlist: (name) => `${API_BASE_URL}/watchlist/${name}`,

  // Screener
  screenerPresets: `${API_BASE_URL}/screener/presets`,
  screenerScan: `${API_BASE_URL}/screener/scan`,
  screenerIndicators: (symbol) => `${API_BASE_URL}/screener/indicators/${symbol}`,
};
