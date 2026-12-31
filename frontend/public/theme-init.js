(function () {
  var storageKey = 'agentforge-color-scheme';
  var stored = 'light dark';
  try {
    var val = localStorage.getItem(storageKey);
    if (val === 'light' || val === 'dark' || val === 'light dark') {
      stored = val;
    }
  } catch (_e) {
    stored = 'light dark';
  }
  var meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.setAttribute('content', stored);
  }
  var isDark =
    stored === 'dark' ||
    (stored === 'light dark' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.classList.toggle('dark', isDark);
  document.documentElement.dataset.theme = stored;
})();
