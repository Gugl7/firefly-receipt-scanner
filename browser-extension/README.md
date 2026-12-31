# Firefly Receipt Scanner Connector (Browser Extension)

Lightweight Manifest V3 extension for **Firefox** and **Chrome / Brave / Edge** that gives `firefly-receipt-scanner`'s **🔌 Connections** tab 1-click automatic login & token sync (the browser equivalent of `automatic-invoice`'s Android WebView):

- **Lidl Plus Austria:** Opens Lidl sign-in, intercepts `com.lidlplus.app://callback?code=...` automatically after 2FA, exchanges it for a refresh token, closes the tab, and refreshes the Connections tab.
- **dm Austria / Action Austria / OBI Austria:** Opens the store's purchase page, waits until sign-in is verified, captures the session cookies (+ dm bearer token), saves them to `firefly-receipt-scanner`, closes the tab, and refreshes the Connections tab.

---

## Install in Firefox

### Quickest (Temporary Add-on — great for linking/re-linking accounts)
1. Open `about:debugging#/runtime/this-firefox` in Firefox.
2. Click **Load Temporary Add-on…**
3. Select `browser-extension/manifest.json`.
4. *(Important in Firefox MV3)* Open `about:addons` → **Extensions** → **Firefly Receipt Scanner Connector** → **Permissions** tab and toggle **Access your data for all websites** ON (Firefox does not auto-grant MV3 host permissions).
5. Reload `firefly-receipt-scanner` → **🔌 Connections** tab (the banner turns green: **✅ Auto-Login Connector active**).

> Note: Temporary add-ons unload when Firefox restarts (you only need it when connecting/reconnecting a store; background polling keeps running on the server afterward).
>
> **For permanent install in Firefox:**
> - **Firefox Developer Edition / Nightly / LibreWolf / Zen:** Set `xpinstall.signatures.required` to `false` in `about:config`, zip the contents of `browser-extension/` as `connector.xpi`, and drag it into Firefox.
> - **Standard Firefox:** Zip the contents of `browser-extension/`, upload it as **Unlisted (On your own)** at [addons.mozilla.org/developers](https://addons.mozilla.org/developers/) to get a Mozilla-signed `.xpi` for personal use (free, takes ~2 minutes).

---

## Install in Chrome / Brave / Edge
1. Open `w` (or `brave://extensions` / `edge://extensions`).
2. Enable **Developer mode** (top right).
3. Click **Load unpacked** and select this `browser-extension/` folder.
4. Reload `firefly-receipt-scanner` → **🔌 Connections** tab.
