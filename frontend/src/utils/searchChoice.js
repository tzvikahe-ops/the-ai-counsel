// Remembers the web-search choice from the chat composer (the globe button)
// across new conversations and page reloads. Stored per browser/device.
// Until the user picks something, the default search provider from Settings is used.
const STORAGE_KEY = 'aiCounsel.chatSearchProvider';
const OFF = 'off';

export function loadChatSearchChoice(defaultProvider) {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (stored === null) return defaultProvider || null;
    return stored === OFF ? null : stored;
  } catch {
    return defaultProvider || null;
  }
}

export function saveChatSearchChoice(providerId) {
  try {
    localStorage.setItem(STORAGE_KEY, providerId || OFF);
  } catch {
    // Storage unavailable (private mode) - the choice just won't persist.
  }
}
