// Runs before first paint: theme and language from this browser only (never the token).
(function () {
  var d = document.documentElement, theme, lang;
  try { theme = localStorage.getItem("xb.theme"); lang = localStorage.getItem("xb.lang"); } catch (e) {}
  if (theme !== "light" && theme !== "dark") {
    theme = window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  }
  d.setAttribute("data-theme", theme);
  var m = document.querySelector('meta[name="theme-color"]');
  if (m) m.setAttribute("content", theme === "light" ? "#f4f6fb" : "#0f1420");
  if (lang === "uz" || lang === "ru" || lang === "en") d.setAttribute("lang", lang);
})();
