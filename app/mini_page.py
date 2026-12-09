"""Compact desktop view; stays in the same WebView and uses its existing session."""
from html import escape

from app.shell import THEME_RESOLVER


def mini_page(return_to: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Mini Mode · Owlet Dashboard</title>
  {THEME_RESOLVER}
  <link rel="stylesheet" href="/theme.css">
  <link rel="stylesheet" href="/mini.css">
  <script defer src="/mini.js"></script>
</head>
<body class="themed">
  <main class="mini-card">
    <header><b>Mini Mode</b><a id="miniExpand" href="{escape(return_to, quote=True)}">Full dashboard ↗</a></header>
    <p id="miniStatus" role="status">Waiting for a reading…</p>
    <div class="mini-vitals">
      <div><span>Oxygen</span><strong id="miniOxygen">—</strong></div>
      <div><span>Heart rate</span><strong id="miniHeart">—</strong></div>
      <div><span>Battery</span><strong id="miniBattery">—</strong></div>
    </div>
    <div id="miniAlert" data-severity="none" aria-live="polite">No recent notifications</div>
    <small>Supplemental display only. Keep the Owlet base station on.</small>
  </main>
</body>
</html>"""
