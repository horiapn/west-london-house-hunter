importScripts("config.js");

function badge(tabId, text, color) {
  chrome.action.setBadgeBackgroundColor({ tabId, color });
  chrome.action.setBadgeText({ tabId, text });
  setTimeout(() => chrome.action.setBadgeText({ tabId, text: "" }), 8000);
}

chrome.action.onClicked.addListener(async (tab) => {
  badge(tab.id, "…", "#888");
  try {
    // Reads the page you already loaded in your browser; zero requests made to the portal.
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => ({ url: location.href, html: document.documentElement.outerHTML }),
    });
    const resp = await fetch(self.HH_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Ingest-Secret": self.HH_SECRET },
      body: JSON.stringify(result),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok) {
      badge(tab.id, String(data.score ?? "ok"), "#1a7f37");
    } else {
      badge(tab.id, "err", "#cf222e");
      console.warn("House Hunter ingest error", resp.status, data);
    }
  } catch (e) {
    console.warn("House Hunter capture failed", e);
    badge(tab.id, "err", "#cf222e");
  }
});
