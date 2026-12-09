// Runs inside the desktop WebView only. No native commands or capabilities
// are exposed to the server. Navigation still drives the native window size.
function installOwletMiniEntry(miniCss, startLegacyMini) {
  const dashboardPaths = ["/", "/night", "/rhythms", "/data"];
  const at = new URL(location.href);
  const byId = id => document.getElementById(id);
  const miniLink = id => {
    const control = byId(id);
    if (control) control.click();
  };
  window.owletDesktopToggleMini = () => miniLink(at.pathname === "/desktop/mini"
    ? "miniExpand" : "desktopMiniEntry");

  function miniChrome(expand) {
    document.body.classList.add("desktop-mini-player");
    const style = document.createElement("style");
    style.textContent = miniCss;
    document.head.append(style);
    const header = expand.closest("header") || expand.parentElement;
    const grip = document.createElement("span");
    grip.className = "mini-drag-grip";
    grip.title = "Drag to move Mini Mode";
    grip.setAttribute("aria-hidden", "true");
    grip.textContent = "⋮⋮";
    header.prepend(grip);
    header.dataset.miniDrag = "true";
    expand.setAttribute("aria-label", "Full dashboard");
    expand.title = "Restore full dashboard (Esc)";
    expand.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" ' +
      'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">' +
      '<path d="M15 4h5v5M20 4l-6 6M9 20H4v-5m0 5 6-6"/></svg><span>Expand</span>';
    header.addEventListener("mousedown", event => {
      if (!event.isTrusted || event.button !== 0 || event.target.closest("a,button,input")) return;
      event.preventDefault();
      const title = document.title;
      document.title = "owlet:desktop:mini-drag";
      setTimeout(() => {
        if (document.title === "owlet:desktop:mini-drag") document.title = title;
      }, 160);
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault();
        expand.click();
      }
    });
  }

  function mount() {
    if (at.pathname === "/desktop/mini") {
      // Updated servers render their own view. On an older dashboard, render
      // the bundled view in the same origin, retaining its existing session.
      if (byId("miniExpand")) {
        miniChrome(byId("miniExpand"));
        return;
      }
      if (at.searchParams.get("desktop") !== "1") return;
      const style = document.createElement("style");
      style.textContent = "html{color-scheme:light dark}body{background:Canvas;color:CanvasText;font:14px system-ui} " + miniCss;
      document.head.append(style);
      const view = document.createElement("main");
      view.className = "mini-card";
      view.dataset.legacyMini = "true";
      view.innerHTML = '<header><b>Mini Mode</b><a id="miniExpand">Full dashboard ↗</a></header>' +
        '<p id="miniStatus" role="status">Waiting for a reading…</p><div class="mini-vitals">' +
        '<div><span>Oxygen</span><strong id="miniOxygen">—</strong></div>' +
        '<div><span>Heart rate</span><strong id="miniHeart">—</strong></div>' +
        '<div><span>Battery</span><strong id="miniBattery">—</strong></div></div>' +
        '<div id="miniAlert" data-severity="none" aria-live="polite">No recent notifications</div>' +
        '<small>Supplemental display only. Keep the Owlet base station on.</small>';
      document.body.replaceChildren(view);
      // Only known dashboard paths on this origin are valid return targets.
      const target = at.searchParams.get("return_to") || "/";
      let safeReturn = "/";
      if (target.startsWith("/") && !target.startsWith("//")) {
        try {
          const parsed = new URL(target, at.origin);
          if (parsed.origin === at.origin && dashboardPaths.includes(parsed.pathname)) {
            safeReturn = parsed.pathname + parsed.search + parsed.hash;
          }
        } catch (_) { /* stick with the dashboard root */ }
      }
      byId("miniExpand").href = safeReturn;
      miniChrome(byId("miniExpand"));
      startLegacyMini();
      return;
    }

    const toolbar = byId("profileMenuWrap");
    if (!dashboardPaths.includes(at.pathname) || !toolbar || byId("desktopMiniEntry")) return;
    const original = byId("miniModeButton");
    if (original) original.remove();
    const button = document.createElement("button");
    button.id = "desktopMiniEntry";
    button.type = "button";
    button.title = "Mini Mode: compact, always-on-top view";
    button.setAttribute("aria-label", "Mini Mode");
    button.className = "pp-link-btn";
    button.style.cssText = "display:inline-flex;align-items:center;gap:5px;white-space:nowrap;flex-shrink:0";
    button.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" ' +
      'stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="3"/>' +
      '<rect x="12" y="11" width="6" height="5" rx="1"/></svg><span>Mini</span>';
    button.addEventListener("click", () => {
      const destination = new URL("/desktop/mini", at.origin);
      const scope = new URLSearchParams(location.search);
      const account = scope.get("account") || sessionStorage.getItem("owletViewAccount");
      const device = byId("deviceSelect")?.value || scope.get("device");
      if (account) destination.searchParams.set("account", account);
      if (device) destination.searchParams.set("device", device);
      destination.searchParams.set("desktop", "1");
      destination.searchParams.set("return_to", location.pathname + location.search + location.hash);
      location.assign(destination);
    });
    toolbar.prepend(button);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount, {once: true});
  } else {
    mount();
  }
}
