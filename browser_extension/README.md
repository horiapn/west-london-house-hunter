# Browser Capture for OpenRent / Zoopla

OpenRent and Zoopla put up browser Human Verification gates, so the 24/7 server can't fetch their pages directly.
Instead, when one of you already has a listing open in your own browser, **one click** sends that already-loaded page to your Railway bot for the full pipeline (Gemini Vision photo review, TfL walk & commute, 100-pt score, room split, Google Sheet + Telegram voting card).
The bot never contacts the portal itself; it only parses the HTML you already loaded.

## 1. Server Setup (Railway)
1. Generate any random secret string (e.g. `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`).
2. Add `INGEST_SECRET=<your_secret>` in Railway's **Variables** tab.
3. Make sure your Railway service has a public domain (**Settings → Networking → Generate Domain**), e.g. `https://your-app.up.railway.app`.

## 2. Chrome / Edge / Brave (Desktop)
1. Edit `config.js` with your Railway `/ingest` URL and the same `INGEST_SECRET`.
2. Open `chrome://extensions` → toggle **Developer mode** ON → click **Load unpacked** → select this `browser_extension` folder.
3. Pin the extension. When viewing any OpenRent, Zoopla, Rightmove, or OnTheMarket listing, click the icon — the badge shows the score (e.g. `82`) or `err`.

## 3. iPhone (Apple Shortcuts, from Safari Share Sheet)
1. Create a new Shortcut → tap `(i)` → enable **Show in Share Sheet**, accept *Safari web pages*.
2. Add **Run JavaScript on Web Page**:
   ```js
   completion({ url: location.href, html: document.documentElement.outerHTML });
   ```
3. Add **Get Contents of URL**:
   - URL: `https://YOUR-APP.up.railway.app/ingest`
   - Method: `POST`
   - Header: `X-Ingest-Secret` = `<your_secret>`
   - Request Body: `File` → select the JavaScript result *(or JSON with keys `url` and `html`)*.
4. *(Optional)* Add **Show Result**.
Then on any OpenRent/Zoopla listing in Safari: **Share → your Shortcut**.
