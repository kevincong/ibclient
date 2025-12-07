import { useEffect, useRef, useId } from 'react';

// Global script loading state
let scriptLoaded = false;
let scriptLoading = false;
const pendingCallbacks = [];

function loadTradingViewScript(callback) {
  if (scriptLoaded && window.TradingView) {
    callback();
    return;
  }

  pendingCallbacks.push(callback);

  if (scriptLoading) return;

  scriptLoading = true;
  const script = document.createElement('script');
  script.src = 'https://s3.tradingview.com/tv.js';
  script.async = true;
  script.onload = () => {
    scriptLoaded = true;
    scriptLoading = false;
    pendingCallbacks.forEach(cb => cb());
    pendingCallbacks.length = 0;
  };
  document.head.appendChild(script);
}

function TradingViewWidget({ symbol = 'AAPL', height = '400' }) {
  const containerRef = useRef(null);
  const widgetRef = useRef(null);
  const uniqueId = useId().replace(/:/g, '_');
  const containerId = `tradingview_${symbol}_${uniqueId}`;

  useEffect(() => {
    loadTradingViewScript(() => {
      if (containerRef.current && window.TradingView && !widgetRef.current) {
        widgetRef.current = new window.TradingView.widget({
          autosize: true,
          symbol: symbol,
          interval: 'D',
          timezone: 'Etc/UTC',
          theme: 'light',
          style: '1',
          locale: 'en',
          toolbar_bg: '#f1f3f6',
          enable_publishing: false,
          allow_symbol_change: false,
          container_id: containerId,
        });
      }
    });

    return () => {
      if (widgetRef.current) {
        widgetRef.current = null;
      }
    };
  }, [symbol, containerId]);

  return (
    <div
      ref={containerRef}
      id={containerId}
      style={{ height: `${height}px`, width: '100%' }}
    />
  );
}

export default TradingViewWidget;
