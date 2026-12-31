// Bridge between firefly-receipt-scanner Connections tab and extension background worker.
(() => {
  const isScannerPage = Boolean(document.getElementById('section-connections'));
  if (!isScannerPage) return;

  // Signal to the Connections tab that 1-click auto-connect is ready
  document.documentElement.dataset.fireflyConnector = 'ready';
  window.dispatchEvent(new CustomEvent('firefly-connector-ready'));

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const msg = event.data;
    if (!msg || msg.type !== 'FIREFLY_CONNECT_START') return;

    chrome.runtime.sendMessage(
      {
        type: 'START_CONNECT',
        source: msg.source,
        origin: window.location.origin,
      },
      (resp) => {
        if (chrome.runtime.lastError) {
          window.postMessage(
            {
              type: 'FIREFLY_CONNECT_ERROR',
              source: msg.source,
              error: chrome.runtime.lastError.message,
            },
            '*'
          );
        } else if (resp && !resp.ok) {
          window.postMessage(
            {
              type: 'FIREFLY_CONNECT_ERROR',
              source: msg.source,
              error: resp.error || 'Failed to start login flow.',
            },
            '*'
          );
        }
      }
    );
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg) return;
    if (msg.type === 'CONNECT_SUCCESS') {
      window.postMessage({ type: 'FIREFLY_CONNECT_DONE', source: msg.source }, '*');
    } else if (msg.type === 'CONNECT_ERROR') {
      window.postMessage(
        { type: 'FIREFLY_CONNECT_ERROR', source: msg.source, error: msg.error },
        '*'
      );
    }
  });
})();
