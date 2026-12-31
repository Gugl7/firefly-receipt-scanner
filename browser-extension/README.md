# Firefly Receipt Scanner Connector (Browser Extension)

Lightweight Manifest V3 extension for Chrome / Brave / Edge that gives `firefly-receipt-scanner`'s **🔌 Connections** tab 1-click automatic login & token sync (the browser equivalent of `automatic-invoice`'s Android WebView):

- **Lidl Plus Austria:** Opens Lidl sign-in, intercepts `com.lidlplus.app://callback?code=...` automatically after 2FA, exchanges it for a refresh token, closes the tab, and refreshes the Connections tab.
- **dm Austria / Action Austria / OBI Austria:** Opens the store's purchase page, waits until sign-in is verified, captures the session cookies (+ dm bearer token), saves them to `firefly-receipt-scanner`, closes the tab, and refreshes the Connections tab.

## 10-Second One-Time Install
1. Open `chrome://extensions` (or `brave://extensions` / `edge://extensions`).
2. Enable **Developer mode** (top right).
3. Click **Load unpacked** and select this `browser-extension/` folder.
4. Reload `firefly-receipt-scanner` → **🔌 Connections** tab — the banner will turn green (**✅ Auto-Login Connector active**), and clicking **Connect** on any store will redirect, wait for login, and return automatically with your token saved.
