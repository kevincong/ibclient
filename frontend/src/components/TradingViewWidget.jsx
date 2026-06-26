import { useEffect, useRef, useId, useState } from 'react';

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

function TradingViewWidget({ symbol = 'AAPL', height = '400', loadDelay = 0 }) {
  const containerRef = useRef(null);
  const widgetRef = useRef(null);
  const [isVisible, setIsVisible] = useState(false);
  const [isReady, setIsReady] = useState(false);
  const uniqueId = useId().replace(/:/g, '_');
  const containerId = `tradingview_${symbol}_${uniqueId}`;

  // Lazy-load: only mark visible once when entering viewport
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          setIsVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: '100px' }
    );

    if (containerRef.current) {
      observer.observe(containerRef.current);
    }

    return () => observer.disconnect();
  }, []);

  // Staggered loading: wait for delay after becoming visible
  useEffect(() => {
    if (!isVisible) return;

    const timer = setTimeout(() => {
      setIsReady(true);
    }, loadDelay);

    return () => clearTimeout(timer);
  }, [isVisible, loadDelay]);

  // Load widget only after ready (visible + delay passed)
  useEffect(() => {
    if (!isReady) return;

    loadTradingViewScript(() => {
      if (containerRef.current && window.TradingView && !widgetRef.current) {
        widgetRef.current = new window.TradingView.widget({
          autosize: true,
          symbol: symbol,
          interval: '1',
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
  }, [isReady, symbol, containerId]);

  return (
    <div
      ref={containerRef}
      id={containerId}
      style={{ height: `${height}px`, width: '100%' }}
    >
      {!isReady && (
        <div style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          height: '100%',
          color: '#999'
        }}>
          Loading {symbol}...
        </div>
      )}
    </div>
  );
}

export default TradingViewWidget;
