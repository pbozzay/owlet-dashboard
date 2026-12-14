// Runs inside the desktop WebView only. No native commands or capabilities
// are exposed to the server. Navigation still drives the native window size.
function installOwletMiniEntry(miniCss, startMiniData, windows) {
  const dashboardPaths = ["/", "/night", "/rhythms", "/data"];
  const at = new URL(location.href);
  const sample = at.origin === "http://localhost:8878";
  const playerPath = "/desktop/mini/player";
  const mini = at.pathname === playerPath || at.pathname === "/desktop/mini";
  const byId = id => document.getElementById(id);
  const miniLink = id => {
    const control = byId(id);
    if (control) control.click();
  };
  window.owletDesktopToggleMini = () => miniLink(mini
    ? "miniExpand" : "desktopMiniEntry");

  function miniChrome(expand) {
    document.body.classList.add("desktop-mini-player");
    const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
    const applyTheme = () => {
      let saved = "auto";
      try { saved = localStorage.getItem("owletTheme") || "auto"; } catch (_) {}
      document.documentElement.dataset.theme = saved === "light" || saved === "dark"
        ? saved : systemTheme.matches ? "dark" : "light";
    };
    applyTheme();
    systemTheme.addEventListener("change", applyTheme);
    window.addEventListener("storage", event => {
      if (event.key === "owletTheme" || event.key === null) applyTheme();
    });
    const style = document.createElement("style");
    style.textContent = miniCss;
    document.head.append(style);
    const header = expand.closest("header") || expand.parentElement;
    header.title = "Drag this header to move Mini Mode";
    header.dataset.miniDrag = "true";
    const label = header.querySelector("b");
    if (label) {
      label.id = "miniTitle";
      label.textContent = sample ? "Sample Owlet" : "Owlet";
      const status = byId("miniStatus");
      if (status?.closest("[data-bundled-mini]")) label.insertAdjacentElement("afterend", status);
      const account = at.searchParams.get("account") || sessionStorage.getItem("owletViewAccount");
      fetch("/api/accounts", { cache: "no-store", redirect: "error" }).then(response => {
        if (!response.ok) throw Error("Profile unavailable");
        return response.json();
      }).then(data => {
        const accounts = Array.isArray(data.accounts) ? data.accounts : [];
        const selected = account ? accounts.find(a => String(a.id) === account) :
          accounts.length === 1 ? accounts[0] : null;
        window.owletMiniDashboardPreferences = selected?.dashboard_preferences || {};
        const baby = selected?.dashboard_preferences?.baby_name;
        if (!sample && typeof baby === "string" && baby.trim()) {
          label.textContent = Array.from(baby.trim()).slice(0, 32).join("") + "’s Owlet";
        }
      }).catch(() => {});
    }
    expand.setAttribute("aria-label", "Full dashboard");
    expand.title = "Restore full dashboard (Esc)";
    expand.innerHTML = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" ' +
      'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">' +
      '<path d="M15 4h5v5M20 4l-6 6M9 20H4v-5m0 5 6-6"/></svg><span>Expand</span>';
    const close = document.createElement("button");
    close.type = "button";
    close.id = "miniClose";
    close.className = "mini-icon";
    close.title = "Close Mini Mode";
    close.setAttribute("aria-label", "Close Mini Mode");
    close.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
      '<path d="m6 6 12 12M18 6 6 18" stroke-linecap="round"/></svg>';
    expand.insertAdjacentElement("afterend", close);
    close.addEventListener("click", event => {
      if (!event.isTrusted) return;
      if (windows && window.chrome?.webview) {
        window.chrome.webview.postMessage("owlet:desktop:mini-close");
      } else {
        const title = document.title;
        document.title = "owlet:desktop:mini-close";
        setTimeout(() => {
          if (document.title === "owlet:desktop:mini-close") document.title = title;
        }, 160);
      }
    });
    header.addEventListener("mousedown", event => {
      if (!event.isTrusted || event.button !== 0 || event.target.closest("a,button,input")) return;
      event.preventDefault();
      if (windows && window.chrome?.webview) {
        window.chrome.webview.postMessage("owlet:desktop:mini-drag");
        return;
      }
      const title = document.title;
      document.title = "owlet:desktop:mini-drag";
      setTimeout(() => {
        if (document.title === "owlet:desktop:mini-drag") document.title = title;
      }, 160);
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault();
        if (!window.owletMiniBack?.()) expand.click();
      }
    });
  }

  function mount() {
    if (mini) {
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
      view.dataset.bundledMini = "true";
      view.innerHTML = '<header><b>Owlet</b><span class="mini-tools">' +
        '<button type="button" class="mini-icon" id="miniPin" title="Pin across Windows desktops" aria-label="Pin across Windows desktops">' +
        '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m15 4 5 5-3 1-3 5 1 3-2 2-4-4-4 4-1-1 4-4-4-4 2-2 3 1 5-3z"/></svg></button>' +
        '<button type="button" class="mini-icon" id="miniSettings" title="Mini Mode settings" aria-label="Mini Mode settings">' +
        '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m10 3-.6 2.3a7 7 0 0 0-1.7 1l-2.2-.7-2 3.5L5 10.7a8 8 0 0 0 0 2.6l-1.5 1.6 2 3.5 2.2-.7a7 7 0 0 0 1.7 1L10 21h4l.6-2.3a7 7 0 0 0 1.7-1l2.2.7 2-3.5-1.5-1.6a8 8 0 0 0 0-2.6l1.5-1.6-2-3.5-2.2.7a7 7 0 0 0-1.7-1L14 3z"/><circle cx="12" cy="12" r="3"/></svg></button>' +
        '<a id="miniExpand">Full dashboard ↗</a></span></header>' +
        '<div id="miniOverview"><p id="miniStatus" role="status">Waiting for a reading…</p><div id="miniTiles" class="mini-vitals">' +
        [["oxygen", "Oxygen", "miniOxygen"], ["heart_rate", "Heart rate", "miniHeart"], ["battery", "Battery", "miniBattery"]]
          .map(([key, label, id]) => '<button type="button" data-metric="' + key + '" title="Show live ' + label.toLowerCase() +
            ' graph"><span>' + label + '</span><strong id="' + id + '">—</strong></button>').join("") +
        '</div><div id="miniAlert" data-severity="none" aria-live="polite">No recent notifications</div>' +
        '<div id="miniRule" aria-live="polite" hidden></div></div><section id="miniPanel" hidden></section>';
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
      installOwletMiniControls(windows);
      startMiniData();
      return;
    }

    if (windows && dashboardPaths.includes(at.pathname)) {
      window.chrome?.webview?.postMessage("owlet:desktop:tray-page-ready");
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
      const destination = new URL(playerPath, at.origin);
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
