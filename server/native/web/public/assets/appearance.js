// Run before stylesheets so a saved appearance is applied before the first paint.
(() => {
  let appearance = "dark";
  try {
    const saved = localStorage.getItem("taskonaut-appearance");
    if (saved === "light") appearance = "light";
  } catch { /* Storage may be unavailable; the default remains dark. */ }
  const root = document.documentElement;
  root.dataset.theme = appearance;
  root.classList.toggle("dark", appearance === "dark");
  root.style.colorScheme = appearance;
  document.querySelector('meta[name="color-scheme"]')?.setAttribute("content", appearance);
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", appearance === "light" ? "#ffffff" : "#111111");
})();
