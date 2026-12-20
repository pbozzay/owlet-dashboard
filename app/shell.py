"""Shared app shell: theme resolution, top bar / bottom tabs, living dot, footer.

Every authenticated view renders through render_shell() so navigation, theming,
and the freshness dot behave identically across the app.
"""

from __future__ import annotations

import html
from hashlib import sha256
from pathlib import Path

# Pair the rendered shell with the matching stylesheet even when a browser,
# proxy, or older service worker still has the previous URL cached.
THEME_VERSION = sha256((Path(__file__).parent / "static" / "theme.css").read_bytes()).hexdigest()[:12]

TABS = [
    ("now", "Today", "/", "•"),
    ("night", "Tonight", "/night", "☾"),
    ("rhythms", "Rhythms", "/rhythms", "▦"),
    ("data", "Data", "/data", "≡"),
]

# Runs before first paint so the page never flashes the wrong theme.
THEME_RESOLVER = """<script>
(function () {
  try {
    var saved = localStorage.getItem('owletTheme');
    var mode = saved && saved !== 'auto'
      ? saved
      : (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    document.documentElement.dataset.theme = mode;
  } catch (e) { document.documentElement.dataset.theme = 'light'; }
})();
</script>"""

# Its own script: the share page has no shell but draws the same oxygen levels.
OXYGEN_LEVELS_JS = """<script>
(function () {
  // ---- oxygen severity tiers, shared by every page ------------------------
  // One resolver so the card tint, the charts, the heatmap, the night report
  // and the copy can never disagree about what "low" means. Amber below warn,
  // red below critical; critical is clamped under warn so the tiers can't
  // invert. Defaults match what the app shipped with (90 / 86).
  window.OWLET_O2_DEFAULTS = { warn: 90, critical: 86, min: 70, max: 99 };
  window.owletO2 = function (prefs) {
    var d = window.OWLET_O2_DEFAULTS;
    prefs = prefs || {};
    function bound(value, fallback) {
      var n = Number(value);
      return (isFinite(n) && n >= d.min && n <= d.max) ? Math.round(n) : fallback;
    }
    var warn = bound(prefs.o2_warn_threshold, d.warn);
    var critical = bound(prefs.o2_critical_threshold, d.critical);
    if (critical >= warn) critical = warn - 1;
    return { warn: warn, critical: critical };
  };
})();
</script>"""

SHELL_JS = """<script>
(function () {
  // ---- baby pronouns, shared by every page's narrative copy ---------------
  // she / he / they. Defaults to "she" so copy reads as it always has until
  // the parent picks otherwise in Settings → Baby.
  window.OWLET_PRONOUNS = {
    she:  { subj: 'she',  obj: 'her',  poss: 'her',   subjIs: "she's",   does: 'does' },
    he:   { subj: 'he',   obj: 'him',  poss: 'his',   subjIs: "he's",    does: 'does' },
    they: { subj: 'they', obj: 'them', poss: 'their', subjIs: "they're", does: 'do' }
  };
  window.owletPronouns = function (prefs) {
    var key = prefs && prefs.baby_pronouns;
    return window.OWLET_PRONOUNS[key] || window.OWLET_PRONOUNS.she;
  };

  // ---- theme: auto | light | dark, segmented control in the profile menu ----
  function currentSetting() { return localStorage.getItem('owletTheme') || 'auto'; }
  function applyTheme(setting) {
    var mode = setting !== 'auto'
      ? setting
      : (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    var changed = document.documentElement.dataset.theme !== mode;
    document.documentElement.dataset.theme = mode;
    document.querySelectorAll('[data-theme-set]').forEach(function (button) {
      button.classList.toggle('active', button.dataset.themeSet === setting);
    });
    // Only pages that need a hard restyle (chart re-init) hook this; fire it
    // solely on real mode flips so theme sync never causes reload loops.
    if (changed && typeof window.__onThemeChange === 'function') window.__onThemeChange(mode);
  }
  applyTheme(currentSetting());
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function () {
    applyTheme(currentSetting());
  });
  function persistThemePreference(next, accountId) {
    // keepalive: applyTheme() reloads chart pages immediately, and without it
    // the PATCH gets cancelled mid-flight — the server preference never
    // updates and the shell syncs the old theme right back after reload.
    return fetch('/api/accounts/' + accountId, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ dashboard_preferences: { theme: next } }),
      keepalive: true
    }).catch(function () {});
  }
  document.querySelectorAll('[data-theme-set]').forEach(function (button) {
    button.addEventListener('click', function () {
      var next = button.dataset.themeSet;
      localStorage.setItem('owletTheme', next);
      var account = shellAccounts[0];
      if (account) {
        persistThemePreference(next, account.id);
        applyTheme(next);
      } else {
        fetch('/api/accounts').then(function (r) { return r.json(); }).then(function (data) {
          var found = (data.accounts || [])[0];
          if (found) return persistThemePreference(next, found.id);
        }).catch(function () {}).then(function () { applyTheme(next); });
      }
    });
  });

  // ---- profile dropdown (the transplanted account & settings menu) ----
  var byId = function (id) { return document.getElementById(id); };
  var profileButton = byId('profileMenuToggle');
  var profileMenu = byId('profileMenu');
  function closeProfile() {
    if (!profileMenu) return;
    profileMenu.hidden = true;
    if (profileButton) profileButton.setAttribute('aria-expanded', 'false');
  }
  if (profileButton && profileMenu) {
    profileButton.addEventListener('click', function (event) {
      event.stopPropagation();
      if (typeof closeBell === 'function') closeBell();
      if (typeof closeBatt === 'function') closeBatt();
      profileMenu.hidden = !profileMenu.hidden;
      profileButton.setAttribute('aria-expanded', String(!profileMenu.hidden));
    });
    document.addEventListener('click', function (event) {
      if (!profileMenu.hidden && !profileMenu.contains(event.target)) closeProfile();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeProfile();
    });
  }

  // ---- app version badge (so you can see which build you're on) ----
  (function () {
    var el = byId('appVersion');
    if (!el) return;
    function show(v, label) {
      if (!v) return;
      el.textContent = label + ' v' + String(v).replace(/^v/, '');
      el.hidden = false;
    }
    if (window.__OWLET_APP_VERSION__) {
      // Desktop app: the Tauri shell injected its own version. This is the value
      // the auto-updater compares, so it confirms whether an update has landed.
      show(window.__OWLET_APP_VERSION__, 'Desktop app');
    } else {
      // Hosted / PWA: fall back to the server's reported package version.
      fetch('/api/health').then(function (r) { return r.json(); }).then(function (h) {
        if (h && h.version) show(h.version, 'Server');
      }).catch(function () {});
    }
  })();

  // ---- settings modal ----
  var settingsBackdrop = byId('settingsBackdrop');
  function openSettingsModal(preferredPane) {
    if (!settingsBackdrop) return;
    closeProfile();
    settingsBackdrop.hidden = false;
    document.body.style.overflow = 'hidden';
    showSettingsPane(typeof preferredPane === 'string'
      ? preferredPane : (localStorage.getItem('owletSettingsPane') || 'baby'));
    populateTimezones();
    loadDevicePanel();
    loadSigninEmail();
  }
  function loadSigninEmail() {
    var input = byId('loginEmailSetting');
    // re-fetch until a value actually lands — a latched empty field would
    // make every save look like an email change
    if (!input || input.dataset.saved) return;
    fetch('/api/me').then(function (r) { return r.json(); }).then(function (data) {
      if (data.email) {
        input.dataset.saved = data.email;
        if (document.activeElement !== input && !input.value) input.value = data.email;
      }
    }).catch(function () {});
  }
  if (byId('saveSignin')) byId('saveSignin').addEventListener('click', function () {
    var hint = byId('signinHint');
    var current = byId('currentPasswordSetting').value;
    var email = byId('loginEmailSetting').value.trim();
    var savedEmail = byId('loginEmailSetting').dataset.saved || '';
    var newPassword = byId('newPasswordSetting').value;
    var wantsEmail = email && email.toLowerCase() !== savedEmail.toLowerCase();
    var wantsPassword = newPassword.length > 0;
    var say = function (text, bad) {
      hint.textContent = text;
      hint.style.color = bad ? 'var(--bad)' : 'var(--good)';
    };
    if (!wantsEmail && !wantsPassword) { say('Nothing to change — edit the email or set a new password first.', true); return; }
    if (!current) { say('Enter your current password to confirm the change.', true); return; }
    var post = function (url, body) {
      return fetch(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          if (!r.ok) throw new Error(data.detail || ('Failed (' + r.status + ')'));
          return data;
        });
      });
    };
    var steps = Promise.resolve();
    if (wantsEmail) steps = steps.then(function () {
      return post('/auth/change-email', { current_password: current, email: email })
        .then(function (data) { byId('loginEmailSetting').dataset.saved = data.email; });
    });
    if (wantsPassword) steps = steps.then(function () {
      return post('/auth/change-password', { current_password: current, new_password: newPassword });
    });
    byId('saveSignin').disabled = true;
    steps.then(function () {
      byId('currentPasswordSetting').value = '';
      byId('newPasswordSetting').value = '';
      say(wantsPassword
        ? 'Saved. Other devices were signed out — use the new password there.'
        : 'Saved. Use the new email next time you sign in.', false);
      loadShellAccounts();
    }).catch(function (error) {
      say(error.message, true);
    }).then(function () { byId('saveSignin').disabled = false; });
  });
  function closeSettingsModal() {
    if (!settingsBackdrop || settingsBackdrop.hidden) return;
    settingsBackdrop.hidden = true;
    document.body.style.overflow = '';
  }
  if (byId('openSettings')) byId('openSettings').addEventListener('click', openSettingsModal);
  if (byId('settingsClose')) byId('settingsClose').addEventListener('click', closeSettingsModal);
  function showSettingsPane(name) {
    var known = false;
    document.querySelectorAll('.set-pane').forEach(function (pane) {
      if (pane.dataset.pane === name) known = true;
    });
    if (!known) name = 'baby';
    document.querySelectorAll('.set-rail [data-pane]').forEach(function (tab) {
      var active = tab.dataset.pane === name;
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', String(active));
      if (active && tab.scrollIntoView) tab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
    document.querySelectorAll('.set-pane').forEach(function (pane) {
      pane.classList.toggle('active', pane.dataset.pane === name);
    });
    localStorage.setItem('owletSettingsPane', name);
  }
  document.querySelectorAll('.set-rail [data-pane]').forEach(function (tab) {
    tab.addEventListener('click', function () { showSettingsPane(tab.dataset.pane); });
  });
  if (settingsBackdrop) {
    settingsBackdrop.addEventListener('click', function (event) {
      if (event.target === settingsBackdrop) closeSettingsModal();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeSettingsModal();
    });
  }
  var timezonesReady = false;
  function populateTimezones() {
    var select = byId('timezoneSetting');
    if (!select || timezonesReady) return;
    timezonesReady = true;
    var zones = [];
    try { zones = Intl.supportedValuesOf('timeZone'); } catch (error) {
      zones = ['America/New_York', 'America/Chicago', 'America/Denver', 'America/Los_Angeles',
               'America/Anchorage', 'Pacific/Honolulu', 'Europe/London', 'Europe/Paris',
               'Europe/Berlin', 'Australia/Sydney', 'Asia/Tokyo'];
    }
    var guess = '';
    try { guess = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (error) {}
    var current = select.dataset.pendingValue || '';
    zones.forEach(function (zone) {
      var option = document.createElement('option');
      option.value = zone;
      option.textContent = zone.replace(/_/g, ' ') + (zone === guess ? ' (device)' : '');
      select.appendChild(option);
    });
    if (current) select.value = current;
  }

  // ---- device panel: static facts + signal-quality day graph ----
  var devicePanelLoaded = false;
  var sigRollups = [];
  var sigDayOffset = 0;
  function loadDevicePanel() {
    if (devicePanelLoaded) return;
    devicePanelLoaded = true;
    window.owletFetch('/api/device-info').then(function (r) { return r.json(); }).then(function (data) {
      var facts = byId('deviceFacts');
      if (!facts) return;
      var info = data.info;
      if (!info) { facts.innerHTML = '<small class="pp-hint">No device details yet — they appear after the first poll.</small>'; return; }
      var version = function (value) {
        if (value == null) return '—';
        if (typeof value === 'string' && value.charAt(0) === '{') {
          try {
            var parsed = JSON.parse(value);
            value = parsed.app || parsed.version || parsed.fw || value;
          } catch (error) {}
        }
        return String(value);
      };
      var rows = [
        ['Serial', info.device_serial || '—'],
        ['Hardware', version(info.hardware_version)],
        ['Sock firmware', version(info.sock_firmware)],
        ['Base firmware', version(info.base_firmware)],
        ['Sock radio', info.sock_mac || '—'],
        ['Base radio', info.base_mac || '—'],
        ['Captured', info.captured_at ? new Date(info.captured_at + (String(info.captured_at).includes('Z') || String(info.captured_at).includes('+') ? '' : 'Z')).toLocaleDateString() : '—']
      ];
      facts.innerHTML = rows.map(function (row) {
        return '<div class="dev-row"><span>' + row[0] + '</span><b>' + escapeHtml(String(row[1])) + '</b></div>';
      }).join('');
    }).catch(function () {});
    window.owletFetch('/api/rollups?bucket=5m&hours=192&limit=100000').then(function (r) { return r.json(); })
      .then(function (data) {
        sigRollups = (data.rollups || []).filter(function (row) { return row.avg_signal_strength != null; });
        renderSignalDay();
      }).catch(function () {});
  }
  function renderSignalDay() {
    var svg = byId('sigChart');
    if (!svg) return;
    var dayStart = new Date(); dayStart.setHours(0, 0, 0, 0);
    dayStart = dayStart.getTime() - sigDayOffset * 86400000;
    var dayEnd = dayStart + 86400000;
    var points = sigRollups.filter(function (row) {
      var t = Date.parse(row.bucket_start);
      return t >= dayStart && t < dayEnd;
    });
    var label = sigDayOffset === 0 ? 'Today'
      : sigDayOffset === 1 ? 'Yesterday'
      : new Date(dayStart).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
    if (byId('sigDay')) byId('sigDay').textContent = label;
    if (byId('sigPrev')) byId('sigPrev').disabled = sigDayOffset >= 7;
    if (byId('sigNext')) byId('sigNext').disabled = sigDayOffset <= 0;
    var latest = sigRollups.length ? sigRollups[sigRollups.length - 1].avg_signal_strength : null;
    if (byId('sigNow')) byId('sigNow').textContent = latest != null ? Math.round(latest) + ' / 100' : '—';
    if (!points.length) {
      svg.innerHTML = '<text x="160" y="40" text-anchor="middle" class="sig-empty">no signal data this day</text>';
      return;
    }
    var W = 320, H = 72;
    var x = function (t) { return ((t - dayStart) / 86400000) * W; };
    var y = function (v) { return H - 4 - (Math.max(0, Math.min(100, v)) / 100) * (H - 8); };
    var segments = [], run = [];
    var last = null;
    points.forEach(function (row) {
      var t = Date.parse(row.bucket_start);
      if (last != null && t - last > 15 * 60 * 1000) { if (run.length > 1) segments.push(run); run = []; }
      run.push(x(t).toFixed(1) + ',' + y(row.avg_signal_strength).toFixed(1));
      last = t;
    });
    if (run.length > 1) segments.push(run);
    svg.innerHTML = segments.map(function (seg) {
      return '<polyline points="' + seg.join(' ') + '" class="sig-line"/>';
    }).join('') || '<text x="160" y="40" text-anchor="middle" class="sig-empty">not enough points</text>';
  }
  if (byId('sigPrev')) byId('sigPrev').addEventListener('click', function () {
    sigDayOffset = Math.min(7, sigDayOffset + 1); renderSignalDay();
  });
  if (byId('sigNext')) byId('sigNext').addEventListener('click', function () {
    sigDayOffset = Math.max(0, sigDayOffset - 1); renderSignalDay();
  });

  var shellAccounts = [];
  var viewAccountId = new URLSearchParams(window.location.search).get('account') || sessionStorage.getItem('owletViewAccount') || '';
  var accountReady = fetch('/api/accounts').then(function(r) { return r.json(); }).then(function(data) {
    var accounts = data.accounts || [];
    if (!accounts.some(function(a) { return String(a.id) === viewAccountId; })) viewAccountId = accounts.length ? String(accounts[0].id) : '';
    if (viewAccountId) {
      sessionStorage.setItem('owletViewAccount', viewAccountId);
      document.querySelectorAll('a[href]').forEach(function(link) {
        var url = new URL(link.getAttribute('href'), window.location.origin);
        if (url.origin === window.location.origin && ['/', '/night', '/rhythms', '/data'].indexOf(url.pathname) >= 0) { url.searchParams.set('account', viewAccountId); link.href = url.pathname + url.search; }
      });
    }
    return accounts;
  }).catch(function() { return []; });
  window.owletSelectedFrom = function(accounts) {
    return accounts.find(function(a) { return String(a.id) === viewAccountId; }) || accounts[0];
  };
  window.owletFetch = async function(input, options) {
    await accountReady;
    var url = new URL(input, window.location.origin);
    options = Object.assign({}, options || {});
    if (viewAccountId && ['/api/readings', '/api/rollups', '/api/events', '/api/widget', '/api/devices', '/api/oxygen-challenges', '/api/device-info', '/api/readings/window', '/api/notifications', '/api/notifications/read'].indexOf(url.pathname) >= 0) {
      url.searchParams.set('account', viewAccountId);
      if (url.pathname === '/api/events' && options.method === 'POST') {
        var body = JSON.parse(options.body); body.account_id = Number(viewAccountId); options.body = JSON.stringify(body);
      }
    }
    return fetch(url.pathname + url.search, options);
  };
  var historyGloballyEnabled = true;
  fetch('/api/history-settings').then(function(r) { return r.json(); }).then(function(data) {
    historyGloballyEnabled = data.enabled;
    renderShellMenu([]);
  }).catch(function() {});
  function shellSelectedAccount() {
    var select = byId('accountSelect');
    var id = select && select.value;
    return shellAccounts.find(function (a) { return String(a.id) === String(id); }) || shellAccounts[0] || null;
  }
  // Preferences of the account currently in view — feeds the shared oxygen
  // tier resolver so the focus modal matches the page behind it.
  function shellPrefs() {
    var account = shellSelectedAccount();
    return (account && account.dashboard_preferences) || null;
  }
  function renderShellMenu(devices) {
    var account = shellSelectedAccount();
    var device = (devices || [])[0];
    var name = account ? (account.display_name || account.email || 'Owlet profile') : 'Owlet profile';
    var babyName = account && account.dashboard_preferences && account.dashboard_preferences.baby_name;
    var deviceName = babyName || (device ? (device.baby_name || device.name || 'Owlet sock') : 'Owlet sock');
    var initials = name.replace(/[^A-Za-z0-9]/g, '').slice(0, 2).toUpperCase() || 'O';
    ['profileAvatar', 'profileMenuAvatar'].forEach(function (id) {
      var node = byId(id); if (node) node.textContent = initials;
    });
    if (byId('profileAccountName')) byId('profileAccountName').textContent = name;
    if (byId('profileMenuTitle')) byId('profileMenuTitle').textContent = name;
    if (byId('profileDeviceName')) byId('profileDeviceName').textContent = deviceName;
    if (byId('profileMenuSubtitle')) byId('profileMenuSubtitle').textContent = deviceName;
    if (byId('pollIntervalSetting')) byId('pollIntervalSetting').value = String((account && account.poll_interval_seconds) || 5);
    if (byId('babyNameSetting') && document.activeElement !== byId('babyNameSetting')) {
      byId('babyNameSetting').value = babyName || '';
    }
    if (byId('o2AlertSetting')) {
      var threshold = account && account.dashboard_preferences && account.dashboard_preferences.o2_alert_threshold;
      byId('o2AlertSetting').value = threshold ? String(threshold) : '';
    }
    if (byId('o2WarnSetting') && document.activeElement !== byId('o2WarnSetting')
        && document.activeElement !== byId('o2CritSetting')) {
      var tiers = window.owletO2(account && account.dashboard_preferences);
      byId('o2WarnSetting').value = String(tiers.warn);
      byId('o2CritSetting').value = String(tiers.critical);
    }
    var prefs = (account && account.dashboard_preferences) || {};
    if (byId('historyBackfillSetting')) {
      byId('historyBackfillSetting').value = prefs.history_backfill_enabled === false ? 'off' : 'on';
      byId('historyBackfillSetting').disabled = !historyGloballyEnabled;
      var status = prefs.history_backfill_status || {};
      var messages = {empty: 'No history available from Owlet.', current: 'Live readings already cover the available history.', failed: 'Could not check Owlet history. Will retry.', imported: String(status.minutes || 0) + ' minutes imported or refreshed.'};
      byId('historyBackfillStatus').textContent = !historyGloballyEnabled ? 'Disabled by the server setting.' : prefs.history_backfill_enabled === false ? 'Off. Previously imported history is kept.' : (messages[status.state] || 'Waiting to check Owlet history.') + (status.checked_at ? ' Last checked: ' + new Date(status.checked_at).toLocaleString() : '');
    }
    var profileSelect = byId('babyProfileSetting');
    if (profileSelect) {
      profileSelect.replaceChildren(new Option('Choose a baby profile', ''));
      (prefs.owlet_profiles || []).forEach(function (profile, index) {
        profileSelect.add(new Option(profile.baby_name || 'Baby profile ' + (index + 1), profile.id));
      });
      profileSelect.value = prefs.owlet_profile_id || '';
    }
    if (byId('babyDetailsSource')) {
      var overridden = (account && account.baby_overrides) || [];
      byId('babyDetailsSource').textContent = prefs.owlet_profile_id
        ? (overridden.length ? 'Using your edits where set; other details come from Owlet.' : 'Using details from the selected Owlet profile.')
        : 'Refresh and choose an Owlet profile, or enter details below.';
    }
    if (byId('birthDateSetting') && document.activeElement !== byId('birthDateSetting')) {
      byId('birthDateSetting').value = prefs.birth_date || '';
      var hint = byId('birthDateHint');
      if (hint && prefs.birth_date) hint.textContent = babyAgeText(prefs.birth_date) + ' old.';
    }
    if (byId('nightStartSetting')) byId('nightStartSetting').value = prefs.night_start || '19:00';
    if (byId('nightEndSetting')) byId('nightEndSetting').value = prefs.night_end || '07:00';
    if (byId('readinessSetting')) byId('readinessSetting').value = prefs.readiness_report_time || '';
    if (byId('movementSourceSetting')) byId('movementSourceSetting').value = prefs.movement_source || 'raw';
    if (byId('o2DisplaySetting')) byId('o2DisplaySetting').value = prefs.o2_display || 'raw';
    if (byId('feedTrackingSetting')) byId('feedTrackingSetting').value = prefs.feed_tracking === false ? 'off' : 'on';
    if (byId('babyPronounsSetting')) byId('babyPronounsSetting').value = window.owletPronouns(prefs).subj;
    var tzSelect = byId('timezoneSetting');
    if (tzSelect) {
      tzSelect.dataset.pendingValue = prefs.timezone || '';
      if (timezonesReady) tzSelect.value = prefs.timezone || '';
    }
  }
  function loadShellAccounts() {
    return Promise.all([
      fetch('/api/accounts').then(function (r) {
        if (r.status === 401) { window.location.href = '/login'; throw new Error('unauthenticated'); }
        return r.json();
      }),
      window.owletFetch('/api/devices').then(function (r) { return r.json(); })
    ]).then(function (results) {
      shellAccounts = results[0].accounts || [];
      var account = shellAccounts[0];
      if (account && account.poll_interval_seconds) pollInterval = account.poll_interval_seconds;
      // DST shifts and travel would silently skew the server-side prep report,
      // so keep the stored offset current whenever a report time is set.
      var accountPrefs = (account && account.dashboard_preferences) || {};
      var tzNow = -new Date().getTimezoneOffset();
      if (accountPrefs.readiness_report_time && accountPrefs.tz_offset_minutes !== tzNow) {
        patchSelectedAccount({ dashboard_preferences: { tz_offset_minutes: tzNow } });
      }
      var saved = account && account.dashboard_preferences && account.dashboard_preferences.theme;
      if (saved && saved !== currentSetting()) { localStorage.setItem('owletTheme', saved); applyTheme(saved); }
      // Pages with their own account-switching logic (the Data workbench) own
      // the select's contents; everywhere else the shell fills it.
      var select = byId('accountSelect');
      if (select && !window.__pageOwnsAccountSelect) {
        var current = viewAccountId || select.value;
        select.innerHTML = shellAccounts.map(function (a) {
          return '<option value="' + a.id + '">' + (a.display_name || a.email) + '</option>';
        }).join('');
        if (current && shellAccounts.some(function (a) { return String(a.id) === current; })) select.value = current;
      }
      renderShellMenu(results[1].devices || []);
    }).catch(function () {});
  }
  function patchSelectedAccount(body) {
    var account = shellSelectedAccount();
    if (!account) return Promise.resolve(null);
    return fetch('/api/accounts/' + account.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (r) { return r.json(); }).then(function (data) {
      if (data.account) {
        var index = shellAccounts.findIndex(function (a) { return String(a.id) === String(data.account.id); });
        if (index >= 0) shellAccounts[index] = data.account;
      }
      document.dispatchEvent(new CustomEvent('owlet:prefs-changed', { detail: data.account || null }));
      return data.account;
    }).catch(function () { return null; });
  }
  if (byId('pollIntervalSetting')) byId('pollIntervalSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ poll_interval_seconds: Number(event.target.value) }).then(function (account) {
      if (account && account.poll_interval_seconds) pollInterval = account.poll_interval_seconds;
    });
  });
  if (byId('historyBackfillSetting')) byId('historyBackfillSetting').addEventListener('change', function(event) {
    patchSelectedAccount({dashboard_preferences: {history_backfill_enabled: event.target.value === 'on'}}).then(function(account) {
      if (account) loadShellAccounts();
      else byId('historyBackfillStatus').textContent = 'Could not save. Please try again.';
    });
  });
  function refreshBabyView(account) {
    if (account) window.location.reload();
    else byId('babyDetailsSource').textContent = 'Could not save your settings. Please try again.';
  }
  if (byId('babyProfileSetting')) byId('babyProfileSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ owlet_profile_id: event.target.value || null }).then(refreshBabyView);
  });
  if (byId('useOwletBabyDetails')) byId('useOwletBabyDetails').addEventListener('click', function () {
    patchSelectedAccount({ use_owlet_baby_details: true }).then(refreshBabyView);
  });
  if (byId('refreshBabyProfiles')) byId('refreshBabyProfiles').addEventListener('click', function () {
    var account = shellSelectedAccount();
    if (!account) return;
    var button = byId('refreshBabyProfiles'); button.disabled = true;
    fetch('/api/accounts/' + account.id + '/profiles/refresh', { method: 'POST' })
      .then(function (response) {
        return response.json().then(function (data) {
          if (!response.ok) throw new Error(data.detail || 'Could not refresh profiles.');
          refreshBabyView(data.account);
        });
      }).catch(function (error) { byId('babyDetailsSource').textContent = error.message; })
      .finally(function () { button.disabled = false; });
  });
  if (byId('babyNameSetting')) byId('babyNameSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { baby_name: event.target.value.trim() } })
      .then(function () { loadShellAccounts(); });
  });
  function babyAgeText(iso) {
    var birth = new Date(iso + 'T00:00:00');
    if (isNaN(birth)) return '';
    var days = Math.floor((Date.now() - birth) / 86400000);
    if (days < 0) return '';
    if (days < 14) return days + (days === 1 ? ' day' : ' days');
    if (days < 8 * 7) { var w = Math.floor(days / 7); return w + (w === 1 ? ' week' : ' weeks'); }
    var months = Math.floor(days / 30.44);
    if (months < 24) return months + (months === 1 ? ' month' : ' months');
    var years = Math.floor(days / 365.25);
    return years + (years === 1 ? ' year' : ' years');
  }
  if (byId('birthDateSetting')) byId('birthDateSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { birth_date: event.target.value || null } })
      .then(function () { loadShellAccounts(); });
  });
  // The desktop app exposes Tauri's invoke bridge (withGlobalTauri); a plain
  // browser has none, so we fall back to the web Notification API there.
  function tauriInvoke() {
    var t = window.__TAURI__;
    return (t && t.core && typeof t.core.invoke === 'function') ? t.core.invoke : null;
  }
  function ensureNotifyPermission() {
    if (window.__OWLET_SAMPLE_DATA__) return Promise.resolve('denied');
    // Windows has no per-app prompt: the native command works straight away,
    // so treat the desktop app as already granted.
    if (tauriInvoke()) return Promise.resolve('granted');
    if ('Notification' in window && Notification.permission !== 'granted') {
      return Notification.requestPermission().catch(function () { return 'denied'; });
    }
    return Promise.resolve('Notification' in window ? Notification.permission : 'denied');
  }
  function pingDevice(title, body, tag) {
    if (window.__OWLET_SAMPLE_DATA__) return;
    var invoke = tauriInvoke();
    if (invoke) {
      try { Promise.resolve(invoke('show_native_toast', { title: title, body: body })).catch(function () {}); }
      catch (error) { /* bridge missing at runtime */ }
      return;
    }
    if ('Notification' in window && Notification.permission === 'granted') {
      try { new Notification(title, { body: body, tag: tag }); } catch (error) { /* SW-only platforms */ }
    }
  }
  function updateNotifHint() {
    var hint = byId('o2AlertHint');
    if (!hint) return;
    if (window.__OWLET_SAMPLE_DATA__) {
      hint.textContent = 'Sample alerts stay inside this window.';
      return;
    }
    if (tauriInvoke()) {
      hint.textContent = 'Crossing below rings the bell, shows a toast, and raises a Windows notification while the app is open.';
    } else if (!('Notification' in window)) {
      hint.textContent = 'This browser cannot show system notifications; alerts still ring the bell and toast in-app.';
    } else if (Notification.permission === 'granted') {
      hint.textContent = 'Crossing below rings the bell, shows a toast, and pings this device while the dashboard is open in any tab.';
    } else if (Notification.permission === 'denied') {
      hint.textContent = 'Notifications are blocked for this site — allow them in your browser settings to get device pings. In-app toasts still work.';
    } else {
      hint.textContent = 'Enabling an alert will ask permission to ping this device; the bell and in-app toasts work either way.';
    }
  }
  updateNotifHint();
  // Web Push (opt-in on the server). Permission is only ever requested from the
  // button tap, which iOS requires anyway. State lives in the browser's own
  // PushManager; the server just mirrors it.
  function isInstalledWebApp() {
    return navigator.standalone === true ||
      (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
  }
  function isAppleMobileBrowser() {
    return /iPhone|iPad|iPod/.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  }
  function isMobileBrowser() {
    return isAppleMobileBrowser() || /Android/.test(navigator.userAgent) ||
      (navigator.userAgentData && (navigator.userAgentData.mobile ||
        navigator.userAgentData.platform === 'Android'));
  }
  function isInstalledMobileWebApp() {
    return isInstalledWebApp() && isMobileBrowser();
  }
  (function setUpPush() {
    var row = byId('pushRow'), hint = byId('pushHint');
    var toggle = byId('pushToggle'), test = byId('pushTest');
    if (!row || !toggle || !test || tauriInvoke() || window.__OWLET_APP_VERSION__ ||
        window.__OWLET_SAMPLE_DATA__ || !window.isSecureContext || !supported() ||
        (isMobileBrowser() && !isInstalledMobileWebApp())) return;
    var publicKey = null, savedChoices = null;
    var choices = byId('pushChoices'), choiceStatus = byId('pushChoiceStatus');
    var choiceInputs = {
      battery: byId('pushBatteryChoice'), base_power: byId('pushPowerChoice'),
      oxygen: byId('pushOxygenChoice'), monitoring: byId('pushMonitoringChoice')
    };
    var choiceNames = Object.keys(choiceInputs);
    var hasPolicyUI = choices && choiceNames.every(function (name) { return choiceInputs[name]; });
    var guide = byId('pushGuide'), guideHint = byId('pushGuideHint');
    var guideAction = byId('pushGuideAction'), guideSkip = byId('pushGuideSkip');
    var guideKey = 'owlet-push-guide-dismissed', guideOn = false, guideDismissed = false, guideTested = false;
    function say(text) {
      if (hint) hint.textContent = text;
      if (guide && !guide.hidden) guideHint.textContent = text;
    }
    function dismissGuide() {
      guideDismissed = true;
      if (guide) guide.hidden = true;
      try { localStorage.setItem(guideKey, '1'); } catch (_) {}
    }
    function maybeOfferGuide(subscribed) {
      if (!guide || subscribed || guideDismissed || Notification.permission === 'denied') return;
      if (!isInstalledMobileWebApp()) return;
      try { if (localStorage.getItem(guideKey) === '1') return; } catch (_) {}
      guide.hidden = false;
    }
    function keyBytes(base64url) {
      var pad = '='.repeat((4 - (base64url.length % 4)) % 4);
      var raw = atob((base64url + pad).replace(/-/g, '+').replace(/_/g, '/'));
      var out = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
      return out;
    }
    function post(path, body) {
      return fetch(path, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
      }).then(function (r) {
        if (r.ok) return r.json();
        return r.json().catch(function () { return {}; }).then(function (data) {
          var error = new Error(data.detail || (r.status === 502
            ? 'The push service did not accept the notification. Try again later.'
            : 'Request failed (HTTP ' + r.status + ')'));
          error.status = r.status;
          throw error;
        });
      });
    }
    function registration() {
      return navigator.serviceWorker.register('/sw.js').then(function () { return navigator.serviceWorker.ready; });
    }
    function current() {
      return registration().then(function (reg) { return reg.pushManager.getSubscription(); });
    }
    function showChoices(saved) {
      if (!hasPolicyUI) return;
      savedChoices = saved && choiceNames.every(function (name) {
        return typeof saved[name] === 'boolean';
      }) ? saved : null;
      choices.hidden = !savedChoices;
      choices.disabled = !savedChoices;
      if (savedChoices) choiceNames.forEach(function (name) {
        choiceInputs[name].checked = savedChoices[name];
      });
    }
    function show(subscribed) {
      if (!subscribed) { showChoices(null); guideTested = false; }
      toggle.textContent = subscribed ? 'Turn off' : 'Turn on';
      toggle.classList.toggle('active', !!subscribed);
      test.hidden = !subscribed;
      guideOn = !!subscribed;
      if (guideAction) guideAction.textContent = guideTested ? 'Configure notifications' :
        (guideOn ? 'Send test' : 'Enable alerts');
      if (guideSkip) guideSkip.textContent = guideOn ? 'Done' : 'Not now';
      say(subscribed
        ? 'On for this device. Alerts use generic text with no readings; open the dashboard for details.'
        : 'Get device alerts such as low sock battery even when the dashboard is closed.');
    }
    function supported() {
      return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
    }
    // The server no longer has this device (the push service retired the
    // subscription, or it was removed elsewhere). Drop the browser copy too,
    // so the row never claims to be on when nothing would arrive.
    function forgetIfGone(error) {
      if (!error || (error.status !== 404 && error.status !== 410)) return Promise.resolve(false);
      return current().then(function (sub) { return sub ? sub.unsubscribe() : null; })
        .catch(function () {})
        .then(function () {
          show(null);
          say('This device is no longer subscribed. Turn it on again to keep getting alerts.');
          return true;
        });
    }
    // Signing out may hand this browser to someone else, so stop this device's
    // pushes first (server while the session is still valid, then the browser).
    // Bounded: sign-out goes ahead after 2.5 s whatever happens.
    Array.prototype.forEach.call(document.querySelectorAll('form.pp-signout'), function (form) {
      form.addEventListener('submit', function (event) {
        if (form.getAttribute('data-push-cleared') || !supported()) return;
        event.preventDefault();
        var done = false;
        function finish() {
          if (done) return;
          done = true;
          form.setAttribute('data-push-cleared', '1');
          form.submit();
        }
        setTimeout(finish, 2500);
        // Only look at an existing registration: signing out must not install
        // a service worker just to find there is nothing to remove.
        navigator.serviceWorker.getRegistration().then(function (reg) {
          return reg ? reg.pushManager.getSubscription() : null;
        }).then(function (sub) {
          if (!sub) return null;
          return post('/api/push/unsubscribe', { endpoint: sub.endpoint })
            .catch(function () {})
            .then(function () { return sub.unsubscribe(); });
        }).catch(function () {}).then(finish);
      });
    });
    fetch('/api/push/config', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : { enabled: false }; })
      .then(function (config) {
        if (!config.enabled || !config.public_key) return;
        publicKey = config.public_key;
        row.hidden = false;
        if (Notification.permission === 'denied') {
          toggle.disabled = true;
          say('Notifications are blocked for this site. Allow them in your browser or system settings, then reload.');
          return;
        }
        // Know whether this click will enable or disable before accepting it.
        // Requesting notification permission must start from the user gesture.
        toggle.disabled = true;
        current().then(function (sub) {
          show(sub);
          maybeOfferGuide(sub);
          if (sub) post('/api/push/subscribe', sub.toJSON()).then(showChoices).catch(function () {
            say('Could not load the saved alert choices. Reload to try again.');
          });
        }).catch(function () { show(null); }).finally(function () {
          toggle.disabled = Notification.permission === 'denied';
        });
      }).catch(function () {});
    function enablePush() {
      return Notification.requestPermission().then(function (permission) {
        if (permission !== 'granted') {
          say('Permission was not granted, so nothing was turned on.');
          return null;
        }
        return registration().then(function (reg) {
          return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(publicKey) });
        }).then(function (created) {
          return post('/api/push/subscribe', created.toJSON()).then(function (saved) {
            show(created);
            showChoices(saved);
          }, function (error) {
            // Don't leave a browser subscription the server refused.
            return created.unsubscribe().then(function () { throw error; });
          });
        });
      });
    }
    toggle.addEventListener('click', function () {
      toggle.disabled = true;
      var change = guideOn ? current().then(function (sub) {
        if (!sub) { show(null); return null; }
        var endpoint = sub.endpoint;
        return sub.unsubscribe().then(function () {
          return post('/api/push/unsubscribe', { endpoint: endpoint });
        }).then(function () {
          dismissGuide();
          show(null);
        });
      }) : enablePush();
      change.catch(function (error) {
        say('Could not change push notifications: ' + (error && error.message ? error.message : 'unknown error'));
      }).finally(function () { toggle.disabled = Notification.permission === 'denied'; });
    });
    function sendTest(fromGuide) {
      test.disabled = true;
      if (guideAction) guideAction.disabled = true;
      return current().then(function (sub) {
        if (!sub) { show(null); return null; }
        return post('/api/push/test', { endpoint: sub.endpoint }).then(function () {
          say('Test sent. It should arrive within a few seconds, even with the dashboard closed.');
          if (fromGuide === true && guideAction) {
            guideTested = true;
            guideAction.textContent = 'Configure notifications';
          }
        });
      }).catch(function (error) {
        return forgetIfGone(error).then(function (gone) {
          if (!gone) say('Test failed: ' + (error && error.message ? error.message : 'unknown error'));
        });
      }).finally(function () {
        test.disabled = false;
        if (guideAction) guideAction.disabled = false;
      });
    }
    test.addEventListener('click', sendTest);
    if (hasPolicyUI) {
      choices.addEventListener('change', function (event) {
        if (!savedChoices || choices.disabled) return;
        var name = choiceNames.find(function (key) { return choiceInputs[key] === event.target; });
        if (!name) return;
        var previous = savedChoices;
        var next = {};
        next[name] = choiceInputs[name].checked;
        choices.disabled = true;
        toggle.disabled = true;
        if (choiceStatus) choiceStatus.textContent = 'Saving alert choices...';
        current().then(function (sub) {
          if (!sub) { show(null); return null; }
          next.endpoint = sub.endpoint;
          return post('/api/push/preferences', next).then(function (saved) {
            showChoices(saved);
            if (choiceStatus) choiceStatus.textContent = 'Alert choices saved.';
          });
        }).catch(function (error) {
          return forgetIfGone(error).then(function (gone) {
            if (gone) return;
            showChoices(previous);
            if (choiceStatus) choiceStatus.textContent = 'Could not save. Please try again.';
          });
        }).finally(function () {
          choices.disabled = !savedChoices;
          toggle.disabled = Notification.permission === 'denied';
        });
      });
    }
    if (guideAction && guideSkip) {
      guideSkip.addEventListener('click', dismissGuide);
      guideAction.addEventListener('click', function () {
        if (guideTested) {
          dismissGuide();
          openSettingsModal('alerts');
          var target = savedChoices ? choiceInputs.battery : toggle;
          if (target && target.focus) target.focus();
          return;
        }
        if (guideOn) { sendTest(true); return; }
        guideAction.disabled = true;
        toggle.disabled = true;
        // Keep the permission request directly in the user's tap on iOS.
        enablePush().catch(function (error) {
          say('Could not turn on notifications: ' + (error.message || 'unknown error'));
        }).finally(function () {
          toggle.disabled = guideAction.disabled = Notification.permission === 'denied';
          if (toggle.disabled) say('Notifications are blocked. You can allow them in system settings.');
        });
      });
    }
  })();
  // Two colour tiers. Rather than rejecting an inverted pair we nudge the red
  // bound below the amber one — the user sees what was saved and moves on.
  function saveO2Tiers() {
    var warnEl = byId('o2WarnSetting');
    var critEl = byId('o2CritSetting');
    if (!warnEl || !critEl) return;
    var limits = window.OWLET_O2_DEFAULTS;
    var hint = byId('o2TierHint');
    var warn = Math.round(Number(warnEl.value));
    var critical = Math.round(Number(critEl.value));
    var sane = function (n) { return isFinite(n) && n >= limits.min && n <= limits.max; };
    if (!sane(warn) || !sane(critical)) {
      if (hint) hint.textContent = 'Enter whole numbers between ' + limits.min + ' and ' + limits.max + '%.';
      return;
    }
    if (critical >= warn) {
      critical = warn - 1;
      critEl.value = String(critical);
    }
    if (hint) hint.textContent = 'Oxygen: amber below ' + warn + '%, red below ' + critical + '%.';
    patchSelectedAccount({ dashboard_preferences: {
      o2_warn_threshold: warn, o2_critical_threshold: critical
    } });
  }
  ['o2WarnSetting', 'o2CritSetting'].forEach(function (id) {
    if (byId(id)) byId(id).addEventListener('change', saveO2Tiers);
  });
  if (byId('o2AlertSetting')) byId('o2AlertSetting').addEventListener('change', function (event) {
    var value = event.target.value;
    patchSelectedAccount({ dashboard_preferences: { o2_alert_threshold: value ? Number(value) : null } });
    if (value) {
      ensureNotifyPermission().then(updateNotifHint).catch(updateNotifHint);
    } else {
      updateNotifHint();
    }
  });
  ['nightStartSetting', 'nightEndSetting'].forEach(function (id) {
    var input = byId(id);
    if (!input) return;
    input.addEventListener('change', function (event) {
      if (!event.target.value) { renderShellMenu([]); return; }
      var key = id === 'nightStartSetting' ? 'night_start' : 'night_end';
      var patch = { tz_offset_minutes: -new Date().getTimezoneOffset() };
      patch[key] = event.target.value;
      patchSelectedAccount({ dashboard_preferences: patch });
    });
  });
  if (byId('readinessSetting')) byId('readinessSetting').addEventListener('change', function (event) {
    var value = event.target.value;
    patchSelectedAccount({ dashboard_preferences: {
      readiness_report_time: value || null,
      tz_offset_minutes: -new Date().getTimezoneOffset()
    } });
    if (value) { ensureNotifyPermission().catch(function () {}); }
  });
  if (byId('movementSourceSetting')) byId('movementSourceSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { movement_source: event.target.value } });
  });
  if (byId('o2DisplaySetting')) byId('o2DisplaySetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { o2_display: event.target.value } });
  });
  if (byId('feedTrackingSetting')) byId('feedTrackingSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { feed_tracking: event.target.value === 'on' } });
  });
  if (byId('babyPronounsSetting')) byId('babyPronounsSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: { baby_pronouns: event.target.value } });
  });
  if (byId('timezoneSetting')) byId('timezoneSetting').addEventListener('change', function (event) {
    patchSelectedAccount({ dashboard_preferences: {
      timezone: event.target.value || null,
      tz_offset_minutes: -new Date().getTimezoneOffset()
    } });
  });
  if (byId('accountSelect')) byId('accountSelect').addEventListener('change', function () {
    viewAccountId = byId('accountSelect').value;
    sessionStorage.setItem('owletViewAccount', viewAccountId);
    if (!window.__pageOwnsAccountSelect) {
      var url = new URL(window.location.href); url.searchParams.set('account', viewAccountId);
      window.location.assign(url.pathname + url.search);
    } else renderShellMenu([]);
  });
  if (byId('addAccount')) byId('addAccount').addEventListener('click', function () {
    var email = prompt('Owlet email');
    if (!email) return;
    var password = prompt('Owlet password (verified once with Owlet)');
    if (!password) return;
    var region = prompt('Owlet region', 'world') || 'world';
    var displayName = prompt('Display name', email) || email;
    fetch('/api/accounts', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: email, password: password, region: region, display_name: displayName })
    }).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not link Owlet account.');
        return data;
      });
    }).then(function (data) {
      var event = new CustomEvent('owlet:account-added', { detail: data.account || null, cancelable: true });
      var handled = !document.dispatchEvent(event);
      if (!handled) window.location.reload();
    }).catch(function (error) {
      alert(error.message || 'Could not reach the dashboard. Check your connection and try again.');
    });
  });

  if (byId('unlinkAccount')) byId('unlinkAccount').addEventListener('click', function () {
    var account = shellSelectedAccount();
    if (!account) { alert('No account selected.'); return; }
    var label = account.email || account.display_name || 'this account';
    var typed = prompt('This unlinks ' + label + ' and permanently deletes its stored '
      + 'history. This cannot be undone.\\n\\nType the account email to confirm:');
    if (typed == null) return;
    if (typed.trim().toLowerCase() !== String(account.email || '').trim().toLowerCase()) {
      alert('That didn\\u2019t match — nothing was removed.');
      return;
    }
    var btn = byId('unlinkAccount');
    btn.disabled = true; btn.textContent = 'Unlinking…';
    fetch('/api/accounts/' + account.id, { method: 'DELETE' })
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
      .then(function () {
        // no accounts left -> home bounces to onboarding; otherwise refresh
        return fetch('/api/accounts').then(function (r) { return r.json(); }).then(function (data) {
          if (!(data.accounts || []).length) { window.location.href = '/'; return; }
          window.location.reload();
        });
      })
      .catch(function () {
        btn.disabled = false; btn.textContent = 'Unlink…';
        alert('Could not unlink the account — try again.');
      });
  });

  // ---- get the app (PWA install + desktop download) ----
  var deferredInstall = null;
  var installOffer = byId('installOffer'), installOfferButton = byId('installOfferButton');
  var installOfferHint = byId('installOfferHint');
  var installOfferKey = 'owlet-mobile-install-tip-seen', installOfferDismissed = false;
  var appleMobile = isAppleMobileBrowser();
  var android = /Android/.test(navigator.userAgent);
  var canInstallWebApp = window.isSecureContext && 'serviceWorker' in navigator &&
    !tauriInvoke() && !window.__OWLET_SAMPLE_DATA__ && !isInstalledWebApp();
  function rememberInstallOffer() {
    installOfferDismissed = true;
    try { localStorage.setItem(installOfferKey, '1'); } catch (_) {}
  }
  function maybeShowInstallOffer() {
    if (!installOffer || !canInstallWebApp || installOfferDismissed ||
        (!appleMobile && !android) || typeof installOffer.showModal !== 'function') return;
    try { if (localStorage.getItem(installOfferKey) === '1') return; } catch (_) {}
    installOfferHint.textContent = appleMobile
      ? 'In Safari, tap Share, then Add to Home Screen. Turn on Open as Web App if shown, then tap Add.'
      : 'In Chrome, open the browser menu and choose Install app or Add to Home screen.';
    installOfferButton.hidden = !deferredInstall;
    installOffer.showModal();
    rememberInstallOffer();
  }
  function dismissInstallOffer() {
    rememberInstallOffer();
    if (installOffer && installOffer.open) installOffer.close();
  }
  function promptWebInstall() {
    if (!deferredInstall) { openInstallModal(); return; }
    var event = deferredInstall;
    deferredInstall = null;
    closeInstallModal();
    if (installOffer && installOffer.open) installOffer.close();
    Promise.resolve(event.prompt()).catch(openInstallModal);
  }
  if (canInstallWebApp) {
    window.addEventListener('beforeinstallprompt', function (event) {
      event.preventDefault();
      deferredInstall = event;
      if (installOffer && installOffer.open) installOfferButton.hidden = false;
      maybeShowInstallOffer();
    });
    window.addEventListener('appinstalled', dismissInstallOffer);
    maybeShowInstallOffer();
  }
  if (installOfferButton) installOfferButton.addEventListener('click', promptWebInstall);
  if (byId('installOfferSkip')) byId('installOfferSkip').addEventListener('click', dismissInstallOffer);
  if (window.isSecureContext && 'serviceWorker' in navigator && !tauriInvoke() &&
      !window.__OWLET_SAMPLE_DATA__) {
    navigator.serviceWorker.register('/sw.js').catch(function () {});
  }
  var installBackdrop = byId('installBackdrop');
  function openInstallModal() {
    if (!installBackdrop) return;
    closeProfile();
    // The one-tap prompt only exists where the browser offered it; elsewhere
    // the written steps are the way in.
    var btn = byId('installPwaBtn');
    if (btn) btn.hidden = !deferredInstall;
    installBackdrop.hidden = false;
    document.body.style.overflow = 'hidden';
  }
  function closeInstallModal() {
    if (!installBackdrop || installBackdrop.hidden) return;
    installBackdrop.hidden = true;
    document.body.style.overflow = '';
  }
  if (byId('installApp')) byId('installApp').addEventListener('click', openInstallModal);
  if (byId('installClose')) byId('installClose').addEventListener('click', closeInstallModal);
  if (installBackdrop) {
    installBackdrop.addEventListener('click', function (event) {
      if (event.target === installBackdrop) closeInstallModal();
    });
  }
  if (byId('installPwaBtn')) byId('installPwaBtn').addEventListener('click', promptWebInstall);

  // ---- notifications: shell bell, unread badge, toasts ----
  var bellButton = byId('shellBell');
  var bellPop = byId('bellPop');
  var unreadCount = 0;
  window.owletEscapeHtml = escapeHtml;
  function escapeHtml(text) {
    return String(text == null ? '' : text).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function notificationTime(iso) {
    var date = new Date(iso);
    var h = date.getHours();
    var minutes = String(date.getMinutes()).padStart(2, '0');
    var ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12;
    var label = h + ':' + minutes + ' ' + ap;
    if (date.toDateString() !== new Date().toDateString()) {
      label = (date.getMonth() + 1) + '/' + date.getDate() + ' ' + label;
    }
    return label;
  }
  function focusLink(notification) {
    return '/data?focus=' + encodeURIComponent(notification.recorded_at) + '&span=30'
      + '&label=' + encodeURIComponent(notification.title || 'Event');
  }
  function paintBell() {
    var badge = byId('shellBellCount');
    if (!badge) return;
    badge.hidden = unreadCount <= 0;
    badge.textContent = unreadCount > 99 ? '99+' : String(unreadCount);
  }
  function closeBell() {
    if (!bellPop) return;
    bellPop.hidden = true;
    if (bellButton) bellButton.setAttribute('aria-expanded', 'false');
  }
  function openBell() {
    closeProfile(); closeBatt();
    bellPop.hidden = false;
    bellButton.setAttribute('aria-expanded', 'true');
    byId('bellList').innerHTML = '<div class="bell-empty">Loading…</div>';
    window.owletFetch('/api/notifications?hours=168&limit=25')
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var items = data.items || [];
        byId('bellList').innerHTML = items.length
          ? items.map(function (n) {
              return '<a class="bell-item ' + (n.severity || 'info') + (n.read_at ? '' : ' unread') + '"'
                + ' href="' + focusLink(n) + '">'
                + '<b>' + escapeHtml(n.title) + '</b>'
                + '<span>' + notificationTime(n.recorded_at) + ' · ' + escapeHtml(n.message) + '</span>'
                + '</a>';
            }).join('')
          : '<div class="bell-empty">Nothing yet — alerts from the sock land here.</div>';
        // Opening the panel is reading it.
        if (unreadCount > 0) window.owletFetch('/api/notifications/read', { method: 'POST' }).catch(function () {});
        unreadCount = 0;
        paintBell();
      })
      .catch(function () {
        byId('bellList').innerHTML = '<div class="bell-empty">Could not load notifications.</div>';
      });
  }
  if (bellButton && bellPop) {
    bellButton.addEventListener('click', function (event) {
      event.stopPropagation();
      if (bellPop.hidden) openBell(); else closeBell();
    });
    document.addEventListener('click', function (event) {
      if (!bellPop.hidden && !bellPop.contains(event.target) && !bellButton.contains(event.target)) closeBell();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeBell();
    });
  }

  // ---- battery: top-bar glyph + charge/drain detail popover ----
  var battButton = byId('shellBattery');
  var battPop = byId('battPop');
  var battLevel = null;
  var battMinutes = null;   // the sock's own runtime estimate (btt)
  function paintBattery() {
    if (!battButton) return;
    var pct = byId('shellBattPct'), fill = byId('shellBattFill');
    if (battLevel == null) {
      pct.textContent = '—';
      fill.style.width = '0%';
      battButton.className = 'shell-batt';
      return;
    }
    var level = Math.round(battLevel);
    pct.textContent = level + '%';
    fill.style.width = Math.max(6, Math.min(100, level)) + '%';
    battButton.className = 'shell-batt ' + (level <= 20 ? 'low' : level <= 50 ? 'mid' : 'good');
    battButton.title = 'Battery ' + level + '%';
  }
  function closeBatt() {
    if (!battPop) return;
    battPop.hidden = true;
    if (battButton) battButton.setAttribute('aria-expanded', 'false');
  }
  function openBatt() {
    closeProfile(); closeBell();
    battPop.hidden = false;
    battButton.setAttribute('aria-expanded', 'true');
    loadBattWear(battWearGroup);
    byId('battBody').innerHTML = '<div class="bell-empty">Reading the last few hours…</div>';
    window.owletFetch('/api/rollups?bucket=5m&hours=6&limit=200')
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var series = (data.rollups || [])
          .map(function (row) { return { t: Date.parse(row.bucket_start), y: row.avg_battery }; })
          .filter(function (pt) { return pt.y != null; });
        if (series.length < 3) {
          byId('battBody').innerHTML = '<div class="bell-empty">Not enough recent readings to measure a trend.</div>';
          return;
        }
        // slope over the most recent ~45 minutes
        var tail = series.slice(-9);
        var hours = (tail[tail.length - 1].t - tail[0].t) / 3600000;
        var rate = hours > 0 ? (tail[tail.length - 1].y - tail[0].y) / hours : 0;
        var state = rate > 1 ? 'charging' : rate < -0.5 ? 'draining' : 'holding steady';
        var lines = [
          '<div class="batt-row"><span>Charge now</span><b>' + (battLevel != null ? Math.round(battLevel) + '%' : '—') + '</b></div>',
          '<div class="batt-row"><span>State</span><b>' + state + '</b></div>',
          '<div class="batt-row"><span>Rate</span><b>' + (rate > 0 ? '+' : '') + rate.toFixed(1) + '%/h</b></div>',
        ];
        if (battMinutes != null && battMinutes > 0 && state !== 'charging') {
          var h = Math.floor(battMinutes / 60), m = Math.round(battMinutes % 60);
          lines.push('<div class="batt-row"><span>Sock\\u2019s own estimate</span><b>~' + (h ? h + 'h ' + m + 'm' : m + 'm') + ' left</b></div>');
        }
        if (state === 'charging' && battLevel != null && rate > 0) {
          lines.push('<div class="batt-row"><span>Full in</span><b>~' + Math.max(1, Math.round(((100 - battLevel) / rate) * 60)) + ' min</b></div>');
        } else if (state === 'draining' && battLevel != null && rate < 0) {
          lines.push('<div class="batt-row"><span>Empty in</span><b>~' + (battLevel / -rate).toFixed(1) + ' h</b></div>');
        }
        byId('battBody').innerHTML = lines.join('')
          + '<p class="batt-note">Rate is measured over the last 45 minutes of readings.</p>';
      })
      .catch(function () {
        byId('battBody').innerHTML = '<div class="bell-empty">Could not load battery history.</div>';
      });
  }
  // ---- wear history: discharge rate grouped by day / week / month ----
  var battWearCache = {};
  var battWearGroup = 'day';
  function battGroupInfo(t, group) {
    if (group === 'day') {
      var d = new Date(t.getFullYear(), t.getMonth(), t.getDate());
      return { key: String(d.getTime()), label: 'SMTWTFS'[t.getDay()], order: d.getTime() };
    }
    if (group === 'week') {
      var monday = new Date(t.getFullYear(), t.getMonth(), t.getDate() - ((t.getDay() + 6) % 7));
      return { key: String(monday.getTime()), label: (monday.getMonth() + 1) + '/' + monday.getDate(), order: monday.getTime() };
    }
    var first = new Date(t.getFullYear(), t.getMonth(), 1);
    return { key: String(first.getTime()), label: first.toLocaleDateString([], { month: 'short' }), order: first.getTime() };
  }
  function renderBattWear(rollups, group) {
    var byKey = new Map();
    var prev = null;
    rollups.forEach(function (row) {
      if (row.avg_battery == null) { prev = null; return; }
      var t = new Date(row.bucket_start);
      if (prev && row.avg_battery < prev.level) {
        var info = battGroupInfo(t, group);
        var rec = byKey.get(info.key) || { drop: 0, hours: 0, label: info.label, order: info.order };
        rec.drop += prev.level - row.avg_battery;
        rec.hours += (t - prev.t) / 3600000;
        byKey.set(info.key, rec);
      }
      prev = { level: row.avg_battery, t: t };
    });
    var keep = group === 'day' ? 14 : group === 'week' ? 12 : 6;
    var list = Array.from(byKey.values())
      .filter(function (d) { return d.hours >= 2; })
      .sort(function (a, b) { return a.order - b.order; })
      .slice(-keep)
      .map(function (d) { return { label: d.label, rate: d.drop / d.hours }; });
    var wear = byId('battWear'), note = byId('battWearNote');
    if (!list.length) {
      wear.innerHTML = '<div class="bell-empty">Not enough draining time in this window yet.</div>';
      note.textContent = '';
      return;
    }
    var maxRate = Math.max.apply(null, list.map(function (d) { return d.rate; }));
    wear.innerHTML = list.map(function (d) {
      return '<div class="bwb"><b>' + d.rate.toFixed(1) + '</b>'
        + '<i style="height:' + Math.max(5, (d.rate / maxRate) * 56).toFixed(0) + 'px"></i>'
        + '<span>' + d.label + '</span></div>';
    }).join('');
    var mean = list.reduce(function (a, d) { return a + d.rate; }, 0) / list.length;
    note.textContent = 'Averaging ' + mean.toFixed(1) + '%/h while draining across '
      + list.length + ' ' + group + (list.length === 1 ? '' : 's')
      + '. A rising trend means the battery is aging.';
  }
  function loadBattWear(group) {
    battWearGroup = group;
    if (byId('battSeg')) byId('battSeg').querySelectorAll('button').forEach(function (button) {
      button.classList.toggle('active', button.dataset.group === group);
    });
    var hours = group === 'day' ? 336 : group === 'week' ? 2016 : 4380;
    if (battWearCache[group]) { renderBattWear(battWearCache[group], group); return; }
    byId('battWear').innerHTML = '<div class="bell-empty">Reading history…</div>';
    window.owletFetch('/api/rollups?bucket=30m&hours=' + hours + '&limit=100000')
      .then(function (r) { return r.json(); })
      .then(function (data) {
        battWearCache[group] = data.rollups || [];
        if (battWearGroup === group) renderBattWear(battWearCache[group], group);
      })
      .catch(function () {
        byId('battWear').innerHTML = '<div class="bell-empty">Could not load history.</div>';
      });
  }
  if (byId('battSeg')) byId('battSeg').addEventListener('click', function (event) {
    var group = event.target.dataset && event.target.dataset.group;
    if (group) loadBattWear(group);
  });

  if (battButton && battPop) {
    battButton.addEventListener('click', function (event) {
      event.stopPropagation();
      if (battPop.hidden) openBatt(); else closeBatt();
    });
    document.addEventListener('click', function (event) {
      if (!battPop.hidden && !battPop.contains(event.target) && !battButton.contains(event.target)) closeBatt();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeBatt();
    });
  }

  // ---- focus modal: fast zoom on one moment; intercepts /data?focus= links ----
  var focusState = null;   // { center: ms, span: minutes, rows: [] }
  function closeFocus() {
    var backdrop = byId('focusBackdrop');
    if (backdrop) backdrop.hidden = true;
    focusState = null;
  }
  function focusOffline(row) {
    return !!(row.sock_disconnected || row.sock_off
      || (row.heart_rate != null && row.heart_rate <= 0)
      || (row.oxygen_saturation != null && row.oxygen_saturation <= 0));
  }
  function focusO2Zone(value) {
    var o2 = window.owletO2(shellPrefs());
    if (value == null || value <= 0) return 'var(--faint)';   // sock off the foot
    return value < o2.critical ? 'var(--bad)' : value < o2.warn ? 'var(--warn)' : 'var(--accent)';
  }
  function focusChartSvg(pts, t0, t1, height, zoneOf, isO2) {
    if (pts.length < 2) return null;
    var min = Infinity, max = -Infinity;
    pts.forEach(function (p) { if (p.y < min) min = p.y; if (p.y > max) max = p.y; });
    var loShown = min, hiShown = max;
    if (isO2) { min = Math.min(min, 91); max = Math.max(max, 99); }
    var pad = Math.max(0.5, (max - min) * 0.1); min -= pad; max += pad;
    var xOf = function (tv) { return ((tv - t0) / (t1 - t0)) * 360; };
    var yOf = function (v) { return (height - 2) - ((v - min) / (max - min)) * (height - 6); };
    var thresholds = '';
    if (isO2) {
      [window.owletO2(shellPrefs()).warn, window.owletO2(shellPrefs()).critical].forEach(function (v) {
        if (v > min && v < max) thresholds += '<line class="threshold" x1="0" x2="360" y1="' + yOf(v).toFixed(1) + '" y2="' + yOf(v).toFixed(1) + '"/>';
      });
    }
    var zone = zoneOf || function () { return 'var(--accent)'; };
    var segs = [], run = { color: zone(pts[0].y), coords: [xOf(pts[0].x).toFixed(1) + ',' + yOf(pts[0].y).toFixed(1)] };
    for (var i = 1; i < pts.length; i++) {
      var gap = pts[i].x - pts[i - 1].x > 90000;
      var color = zone(pts[i].y);
      var coord = xOf(pts[i].x).toFixed(1) + ',' + yOf(pts[i].y).toFixed(1);
      if (gap) { segs.push(run); run = { color: color, coords: [coord] }; continue; }
      run.coords.push(coord);
      if (color !== run.color) { segs.push(run); run = { color: color, coords: [coord] }; }
    }
    segs.push(run);
    var lines = segs.filter(function (s) { return s.coords.length > 1; })
      .map(function (s) { return '<polyline points="' + s.coords.join(' ') + '" style="stroke:' + s.color + '"/>'; })
      .join('');
    return {
      svg: '<svg viewBox="0 0 360 ' + height + '" preserveAspectRatio="none" aria-hidden="true">' + thresholds + lines + '</svg>',
      min: loShown, max: hiShown,
    };
  }
  function focusClock(ms) {
    var d = new Date(ms);
    var h = d.getHours(); var m = String(d.getMinutes()).padStart(2, '0');
    var ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12;
    return h + ':' + m + ' ' + ap;
  }
  function renderFocusCharts() {
    var rows = focusState.rows;
    var t0 = focusState.center - focusState.span * 30000;
    var t1 = focusState.center + focusState.span * 30000;
    var valid = rows.filter(function (r) { return !focusOffline(r); });
    var o2pts = valid.filter(function (r) { return r.oxygen_saturation > 0; })
      .map(function (r) { return { x: Date.parse(r.recorded_at), y: r.oxygen_saturation }; });
    var hrpts = valid.filter(function (r) { return r.heart_rate > 0; })
      .map(function (r) { return { x: Date.parse(r.recorded_at), y: r.heart_rate }; });
    var o2 = focusChartSvg(o2pts, t0, t1, 130, focusO2Zone, true);
    var hr = focusChartSvg(hrpts, t0, t1, 84, null, false);
    var html = '';
    if (o2) html += '<div class="focus-chart">' + o2.svg
      + '<span class="fc-label">Oxygen</span>'
      + '<span class="fc-ylab" style="top:3px">' + Math.round(o2.max) + '</span>'
      + '<span class="fc-ylab" style="bottom:3px">' + Math.round(o2.min) + '</span></div>';
    if (hr) html += '<div class="focus-chart">' + hr.svg
      + '<span class="fc-label">Heart rate</span>'
      + '<span class="fc-ylab" style="top:3px">' + Math.round(hr.max) + '</span>'
      + '<span class="fc-ylab" style="bottom:3px">' + Math.round(hr.min) + '</span></div>';
    if (!html) html = '<div class="focus-empty">No readings in this window — the sock or collector was off.</div>';
    else {
      // Dip-type labels snap the marker onto the lowest raw reading near the
      // center, so it sits exactly on the event regardless of the bucket
      // resolution the link came from.
      var markerFrac = 0.5;
      if (/dip|below|low/i.test(focusState.label || '')) {
        var lowest = null;
        o2pts.forEach(function (p) {
          if (Math.abs(p.x - focusState.center) <= 5 * 60000 && (lowest === null || p.y < lowest.y)) lowest = p;
        });
        if (lowest && lowest.y < window.owletO2(shellPrefs()).warn + 2) markerFrac = (lowest.x - t0) / (t1 - t0);
      }
      html += '<div class="focus-marker" style="left:' + (markerFrac * 100).toFixed(2) + '%"><span>'
        + escapeHtml(focusState.label || 'this moment') + '</span></div>';
    }
    html += '<div class="focus-xline" id="focusX" hidden></div>';
    byId('focusCharts').innerHTML = html;
    var axis = '<span>' + focusClock(t0) + '</span><span>' + focusClock(focusState.center) + '</span><span>' + focusClock(t1) + '</span>';
    var existing = document.getElementById('focusAxis');
    if (!existing) byId('focusCharts').insertAdjacentHTML('afterend', '<div class="focus-axis" id="focusAxis"></div>');
    document.getElementById('focusAxis').innerHTML = axis;
  }
  function renderFocus() {
    if (!focusState) return;
    byId('focusSeg').querySelectorAll('button').forEach(function (button) {
      button.classList.toggle('active', Number(button.dataset.span) === focusState.span);
    });
    var when = new Date(focusState.center);
    var whenText = focusClock(focusState.center) + ' · '
      + when.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
    byId('focusTitle').textContent = focusState.label
      ? focusState.label + ' — ' + whenText
      : 'Around ' + whenText;
    byId('focusReadout').textContent = 'touch the chart to read a moment';
    var iso = when.toISOString();
    byId('focusDataLink').href = '/data?focus=' + encodeURIComponent(iso) + '&span=' + focusState.span;
    byId('focusCharts').innerHTML = '<div class="focus-empty">Loading…</div>';
    var requested = focusState;
    window.owletFetch('/api/readings/window?around=' + encodeURIComponent(iso) + '&span=' + focusState.span)
      .then(function (r) { return r.json(); })
      .then(function (rows) {
        if (focusState !== requested) return;   // closed or changed meanwhile
        focusState.rows = rows || [];
        renderFocusCharts();
      })
      .catch(function () {
        if (focusState === requested) byId('focusCharts').innerHTML = '<div class="focus-empty">Could not load this window.</div>';
      });
  }
  function openFocus(centerMs, spanMin, label) {
    focusState = { center: centerMs, span: spanMin, label: label || '', rows: [] };
    byId('focusBackdrop').hidden = false;
    renderFocus();
  }
  if (byId('focusBackdrop')) {
    byId('focusClose').addEventListener('click', closeFocus);
    byId('focusBackdrop').addEventListener('click', function (event) {
      if (event.target === byId('focusBackdrop')) closeFocus();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeFocus();
    });
    byId('focusSeg').addEventListener('click', function (event) {
      var span = event.target.dataset && event.target.dataset.span;
      if (!span || !focusState) return;
      focusState.span = Number(span);
      renderFocus();
    });
    byId('focusCharts').addEventListener('pointermove', focusScrub);
    byId('focusCharts').addEventListener('pointerdown', focusScrub);
    // Any focus deep-link anywhere in the app opens the modal instead of the
    // full workbench; modified clicks and the modal's own link pass through.
    document.addEventListener('click', function (event) {
      if (event.defaultPrevented || event.button !== 0
        || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var anchor = event.target.closest && event.target.closest('a[href^="/data?focus="]');
      if (!anchor || anchor.closest('#focusBackdrop') || anchor.hasAttribute('data-workbench')) return;
      var url = new URL(anchor.getAttribute('href'), window.location.origin);
      var center = Date.parse(url.searchParams.get('focus'));
      if (!Number.isFinite(center)) return;
      event.preventDefault();
      var span = Number(url.searchParams.get('span')) || 45;
      openFocus(center, Math.min(360, Math.max(15, span)), url.searchParams.get('label') || '');
    });
  }
  function focusScrub(event) {
    if (!focusState || !focusState.rows.length) return;
    var charts = byId('focusCharts');
    var rect = charts.getBoundingClientRect();
    var frac = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    var t0 = focusState.center - focusState.span * 30000;
    var t = t0 + frac * focusState.span * 60000;
    var best = null, bestDist = Infinity;
    focusState.rows.forEach(function (row) {
      var dist = Math.abs(Date.parse(row.recorded_at) - t);
      if (dist < bestDist) { bestDist = dist; best = row; }
    });
    var x = byId('focusX');
    if (x) { x.hidden = false; x.style.left = (frac * 100) + '%'; }
    if (!best || bestDist > 90000 || focusOffline(best)) {
      byId('focusReadout').textContent = 'no reading at ' + focusClock(t);
      return;
    }
    byId('focusReadout').textContent = 'O₂ ' + Math.round(best.oxygen_saturation) + '% · '
      + Math.round(best.heart_rate) + ' bpm · ' + focusClock(Date.parse(best.recorded_at));
  }

  var TOAST_FRESH_MS = 15 * 60 * 1000;
  function showToast(notification) {
    var rack = byId('toastRack');
    if (!rack) return;
    var toast = document.createElement('a');
    toast.className = 'toast card ' + (notification.severity || 'info');
    toast.href = focusLink(notification);
    toast.innerHTML = '<b>' + escapeHtml(notification.title) + '</b>'
      + '<span>' + notificationTime(notification.recorded_at) + ' · tap to inspect</span>';
    rack.appendChild(toast);
    while (rack.children.length > 3) rack.removeChild(rack.firstChild);
    setTimeout(function () { toast.classList.add('leaving'); }, 6000);
    setTimeout(function () { toast.remove(); }, 6500);
  }
  function maybeToast(widget) {
    var latest = widget && widget.latest_notification;
    if (!latest || !latest.id || latest.read_at) return;
    var age = Date.now() - Date.parse(latest.recorded_at);
    if (!(age >= 0) || age > TOAST_FRESH_MS) return;
    // localStorage so a page switch doesn't replay the same alert
    var lastToasted = Number(localStorage.getItem('owletLastToastId') || 0);
    if (latest.id <= lastToasted) return;
    localStorage.setItem('owletLastToastId', String(latest.id));
    var wantsPing = latest.severity === 'critical' || latest.event_type === 'night_readiness'
      || (tauriInvoke() && latest.event_type === 'battery_threshold_10');
    if (wantsPing) {
      pingDevice(
        latest.title,
        (latest.message || '') + ' · ' + notificationTime(latest.recorded_at),
        'owlet-' + latest.id
      );
    }
    if (bellPop && !bellPop.hidden) return;   // already looking at the list
    showToast(latest);
  }

  // ---- living dot: freshness of the newest reading ----
  var pollInterval = 5;
  var lastReadingAt = null;
  var sockReporting = true;
  function paintDot() {
    var dot = document.getElementById('shellDot');
    if (!dot) return;
    if (lastReadingAt === null) {
      dot.style.backgroundColor = '';
      dot.title = 'No readings yet';
      return;
    }
    var totalMs = pollInterval * 1000;
    var age = Date.now() - lastReadingAt;
    var intervals = age / totalMs;
    var mix = function (from, to, fade) { return Math.round(from + (to - from) * fade); };
    // The collector is alive but the sock itself has nothing to say
    // (off, charging, out of range) — amber, not green.
    if (!sockReporting && intervals <= 4) {
      dot.style.backgroundColor = 'rgb(245,158,11)';
      dot.title = 'Sock not reporting — it may be off or charging · click to refresh';
      return;
    }
    if (intervals <= 1.5) {
      var f = intervals / 1.5;
      dot.style.backgroundColor = 'rgb(' + mix(16, 148, f) + ',' + mix(220, 163, f) + ',' + mix(96, 184, f) + ')';
      dot.title = 'Live — data ' + Math.round(age / 1000) + 's old · click to refresh';
    } else {
      var g = Math.min(1, (intervals - 1.5) / 2.5);
      dot.style.backgroundColor = 'rgb(' + mix(148, 239, g) + ',' + mix(163, 68, g) + ',' + mix(184, 68, g) + ')';
      dot.title = 'No new data for ' + Math.round(age / 1000) + 's · click to refresh';
    }
  }
  function paintStatus() {
    var status = byId('status');
    if (!status) return;
    var fresh = lastReadingAt !== null && (Date.now() - lastReadingAt) < pollInterval * 3000;
    var dotClass = lastReadingAt === null ? '' : (fresh ? (sockReporting ? 'good' : 'warn') : 'offline');
    var label = lastReadingAt === null
      ? 'Waiting for first reading…'
      : (fresh
        ? (sockReporting ? 'Collecting live' : 'Collector live — sock not reporting')
        : 'No new data for ' + Math.round((Date.now() - lastReadingAt) / 1000) + 's');
    if (desktopMode && fresh) label += ' — only while this PC is awake';
    status.innerHTML = '<span class="status-dot ' + dotClass + '"></span>' + label;
  }
  function pollFreshness() {
    window.owletFetch('/api/widget?hours=1').then(function (r) { return r.json(); }).then(function (widget) {
      if (widget.updated_at) lastReadingAt = Date.parse(widget.updated_at);
      sockReporting = widget.sock_reporting !== false;
      if (typeof widget.battery === 'number') { battLevel = widget.battery; paintBattery(); }
      battMinutes = typeof widget.battery_minutes === 'number' ? widget.battery_minutes : battMinutes;
      if (typeof widget.unread_notifications === 'number' && (bellPop == null || bellPop.hidden)) {
        unreadCount = widget.unread_notifications;
        paintBell();
      }
      maybeToast(widget);
      paintDot();
      paintStatus();
    }).catch(function () {});
  }
  loadShellAccounts();
  pollFreshness();
  setInterval(pollFreshness, 10000);
  setInterval(paintDot, 1000);

  // The native shell changes this same window's geometry when /desktop/mini
  // loads. No native commands are granted to the connected server.
  var miniTemplate = byId('miniModeButtonTemplate');
  if (miniTemplate && window.__OWLET_MINI_MODE__ && !byId('desktopMiniEntry')) {
    var miniButton = miniTemplate.content.firstElementChild.cloneNode(true);
    miniTemplate.before(miniButton);
    window.owletOpenMiniMode = async function () {
      await accountReady;
      var url = new URL('/desktop/mini', window.location.origin);
      var query = new URLSearchParams(window.location.search);
      var device = byId('deviceSelect')?.value || query.get('device');
      if (viewAccountId) url.searchParams.set('account', viewAccountId);
      if (device) url.searchParams.set('device', device);
      url.searchParams.set('return_to', window.location.pathname + window.location.search);
      window.location.assign(url);
    };
    miniButton.addEventListener('click', window.owletOpenMiniMode);
  }

  // ---- desktop-mode notice: collection stops when this PC sleeps ----------
  var desktopMode = false;
  fetch('/api/health').then(function (r) { return r.json(); }).then(function (health) {
    desktopMode = !!health.desktop_mode;
    if (!desktopMode) return;
    // No login in desktop mode, so signing out, installing the app, and
    // credential settings are meaningless — hide them rather than offer a
    // door to nowhere. Give the profile menu a real exit instead: a way back
    // to the launcher to switch servers or re-pick local collection.
    document.querySelectorAll('.pp-signout').forEach(function (el) { el.hidden = true; });
    document.querySelectorAll('.pp-install').forEach(function (el) { el.hidden = true; });
    var switchBtn = document.getElementById('switchServer');
    if (switchBtn) {
      switchBtn.hidden = false;
      switchBtn.addEventListener('click', function () {
        // the launcher is always served by the local sidecar, even in remote mode
        window.location.href = 'http://127.0.0.1:8877/desktop';
      });
    }
    // Log out = disconnect the Owlet login but keep the history. There's no
    // online session here, so this is the local equivalent of signing out;
    // re-linking the same login later restores everything.
    var logoutBtn = document.getElementById('logoutOwlet');
    if (logoutBtn) {
      logoutBtn.hidden = false;
      logoutBtn.addEventListener('click', function () {
        var account = shellSelectedAccount();
        if (!account) { window.location.href = '/'; return; }
        var label = account.email || account.display_name || 'your Owlet login';
        if (!confirm('Log out of ' + label + '? Collection stops, but all of your '
          + 'history is kept — sign back in anytime to pick up where you left off.')) return;
        logoutBtn.disabled = true; logoutBtn.textContent = 'Logging out…';
        fetch('/api/accounts/' + account.id + '/disconnect', { method: 'POST' })
          .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); })
          // Reset the local/remote choice so we land on the launcher, not the
          // local link page — logging out should let you re-pick how to connect.
          .then(function () { return fetch('/desktop/reset', { method: 'POST' }).catch(function () {}); })
          .then(function () { window.location.href = 'http://127.0.0.1:8877/desktop'; })
          .catch(function () {
            logoutBtn.disabled = false; logoutBtn.textContent = 'Log out';
            alert('Could not log out — try again.');
          });
      });
    }
    var signinTab = document.querySelector('.set-rail [data-pane="signin"]');
    if (signinTab) signinTab.hidden = true;
    if (localStorage.getItem('owletSettingsPane') === 'signin') {
      localStorage.setItem('owletSettingsPane', 'baby');
    }
    if (localStorage.getItem('owletDesktopNoticeAck') === '1') return;
    var main = document.querySelector('.shell-main');
    if (!main) return;
    var notice = document.createElement('div');
    notice.className = 'desktop-notice';
    notice.innerHTML = '<b>Desktop app:</b> readings are collected only while this window is '
      + 'open and the PC is awake — a closed laptop or sleeping PC leaves gaps that are later '
      + 'filled only with 10-minute averages from Owlet. If you already run the Docker server '
      + 'version, use its web '
      + 'page instead of this app: two collectors on one Owlet login sign each other out '
      + 'and BOTH end up with gaps. '
      + '<button type="button" id="desktopNoticeAck">Got it</button>';
    main.parentNode.insertBefore(notice, main);
    document.getElementById('desktopNoticeAck').addEventListener('click', function () {
      localStorage.setItem('owletDesktopNoticeAck', '1');
      notice.remove();
    });
  }).catch(function () {});

  // Warm the other tabs into the service-worker cache so the first switch
  // paints instantly too.
  setTimeout(function () {
    if (!('serviceWorker' in navigator) || !navigator.serviceWorker.controller) return;
    ['/', '/night', '/rhythms', '/data'].forEach(function (path) {
      if (window.location.pathname !== path) fetch(path, { credentials: 'same-origin' }).catch(function () {});
    });
  }, 2500);
  var dot = document.getElementById('shellDot');
  if (dot) dot.addEventListener('click', function () { window.location.reload(); });
})();
</script>"""


def render_shell(
    *, view: str, title: str, head: str = "", body: str, scripts: str = "", wide: bool = False
) -> str:
    tabs_top = "".join(
        f'<a href="{href}" class="{"active" if key == view else ""}">{label}</a>'
        for key, label, href, _icon in TABS
    )
    tabs_bottom = "".join(
        f'<a href="{href}" class="{"active" if key == view else ""}">'
        f"<span>{icon}</span>{label}</a>"
        for key, label, href, icon in TABS
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="theme-color" content="#122033" />
  <meta name="mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-title" content="Owlet" />
  <title>{html.escape(title)} · Owlet Dashboard</title>
  <link rel="manifest" href="/manifest.webmanifest" />
  <link rel="icon" href="/favicon.ico" sizes="any" />
  <link rel="icon" type="image/svg+xml" href="/logo.svg" />
  <link rel="icon" type="image/png" sizes="32x32" href="/icon-32.png" />
  <link rel="apple-touch-icon" sizes="180x180" href="/icon-180.png" />
  {THEME_RESOLVER}
  <link rel="stylesheet" href="/theme.css?v={THEME_VERSION}" />
  {head}
</head>
<body class="themed">
  <header class="shell-top">
    <a class="shell-brand" href="/">Owlet Dashboard<span id="shellDot" class="shell-dot"
      role="button" tabindex="0" aria-label="Data freshness — click to refresh"></span></a>
    <nav class="shell-tabs" aria-label="Views">{tabs_top}</nav>
    <span class="shell-side" id="profileMenuWrap">
      <template id="miniModeButtonTemplate"><button id="miniModeButton" class="pp-link-btn" type="button" title="Show the compact, always-on-top view">Mini Mode</button></template>
      <span class="bell-wrap">
        <button id="shellBell" class="shell-bell" type="button" aria-haspopup="true"
          aria-expanded="false" title="Notifications" aria-label="Notifications">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" />
            <path d="M13.7 21a2 2 0 0 1-3.4 0" />
          </svg>
          <span id="shellBellCount" class="bell-badge" hidden></span>
        </button>
        <div id="bellPop" class="bell-pop card" role="menu" aria-label="Notifications" hidden>
          <div class="bp-head"><b>Notifications</b><span class="bp-meta">newest first · opening marks read</span></div>
          <div id="bellList" class="bell-list"></div>
        </div>
      </span>
      <span class="batt-wrap">
        <button id="shellBattery" class="shell-batt" type="button" aria-haspopup="true"
          aria-expanded="false" title="Battery">
          <span class="batt-shell" aria-hidden="true"><span id="shellBattFill" class="batt-fill"></span></span>
          <span id="shellBattPct" class="batt-pct">—</span>
        </button>
        <div id="battPop" class="bell-pop card" role="menu" aria-label="Battery" hidden>
          <div class="bp-head"><b>Battery</b><span class="bp-meta" id="battMeta"></span></div>
          <div id="battBody" class="batt-body"></div>
          <div class="batt-wear-box">
            <div class="bp-head"><b>Wear history</b>
              <span class="bp-meta">%/h while draining</span></div>
            <div class="pp-seg" id="battSeg" role="group" aria-label="Wear grouping">
              <button type="button" data-group="day" class="active">Days</button>
              <button type="button" data-group="week">Weeks</button>
              <button type="button" data-group="month">Months</button>
            </div>
            <div id="battWear" class="bw-bars"></div>
            <p id="battWearNote" class="batt-note"></p>
          </div>
        </div>
      </span>
      <button id="profileMenuToggle" class="profile-chip" type="button" aria-haspopup="menu"
        aria-expanded="false" title="Account and dashboard settings">
        <span id="profileAvatar" class="pc-avatar" aria-hidden="true">·</span>
        <span class="pc-labels">
          <span id="profileAccountName" class="pc-name">Owlet profile</span>
          <span id="profileDeviceName" class="pc-device">Owlet sock</span>
        </span>
        <span class="pc-caret" aria-hidden="true">▾</span>
      </button>
      <div id="profileMenu" class="profile-pop card" role="menu"
        aria-label="Account and dashboard settings" hidden>
        <div class="pp-id">
          <span id="profileMenuAvatar" class="pp-avatar" aria-hidden="true">·</span>
          <div><b id="profileMenuTitle">…</b><small id="profileMenuSubtitle"></small></div>
        </div>
        <div class="pp-section" id="accountCluster">
          <span class="pp-label">Owlet account</span>
          <div class="pp-row">
            <select id="accountSelect"><option value="">Default</option></select>
            <button id="addAccount" class="pp-link-btn" type="button"
              title="Link another Owlet account">Link</button>
          </div>
        </div>
        <button id="openSettings" class="pp-settings-btn" type="button">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
            stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
          Settings
        </button>
        <div class="pp-actions">
          <button id="installApp" class="pp-install" type="button"
            title="Install Owlet as an app">Install app</button>
          <form method="post" action="/auth/logout" class="pp-signout" style="margin:0">
            <button type="submit">Sign out</button>
          </form>
          <button id="logoutOwlet" class="pp-switch" type="button" hidden
            title="Sign out of your Owlet login — your history is kept">Log out</button>
          <button id="switchServer" class="pp-switch" type="button" hidden
            title="Connect to a different server, or collect on this PC">Switch server…</button>
        </div>
        <div class="pp-status" id="status"><span class="status-dot"></span>Checking collector…</div>
        <div class="pp-version" id="appVersion" hidden></div>
      </div>
    </span>
  </header>
  <main class="shell-main{' wide' if wide else ''}">
    <dialog id="installOffer" class="mobile-install-tip" aria-labelledby="installOfferTitle"
      aria-describedby="installOfferHint">
      <h2 id="installOfferTitle">Install Owlet to get notifications</h2>
      <p id="installOfferHint"></p>
      <p>Open Owlet from your Home Screen, sign in, then tap <b>Enable alerts</b>
        if your server supports them.</p>
      <div class="pp-seg">
        <button type="button" id="installOfferButton" hidden>Install web app</button>
        <button type="button" id="installOfferSkip" autofocus>Got it</button>
      </div>
    </dialog>
    <section id="pushGuide" class="push-guide" aria-labelledby="pushGuideTitle" hidden>
      <span class="push-guide-icon" aria-hidden="true">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M10 21a2 2 0 0 0 4 0"/>
        </svg>
      </span>
      <div class="set-lab push-guide-copy">
        <b id="pushGuideTitle">Get Owlet alerts on this device</b>
        <small id="pushGuideHint" aria-live="polite">Get battery and base station alerts even when
          the dashboard is closed.</small>
      </div>
      <div class="push-guide-actions">
        <button class="push-guide-action" type="button" id="pushGuideAction">Enable alerts</button>
        <button type="button" id="pushGuideSkip">Not now</button>
      </div>
    </section>
{body}
  </main>
  <footer class="shell-footer">Retrospective trend viewing only — not a medical monitor or alert
    replacement. Unofficial; not affiliated with Owlet Baby Care.</footer>
  <nav class="shell-bottom" aria-label="Views">{tabs_bottom}</nav>
  <div id="focusBackdrop" class="focus-backdrop" hidden>
    <div class="focus-sheet card" role="dialog" aria-modal="true" aria-label="Zoomed data">
      <header>
        <div><b id="focusTitle">—</b><small id="focusReadout" class="focus-readout">touch the chart to read a moment</small></div>
        <button id="focusClose" type="button" aria-label="Close">✕</button>
      </header>
      <div class="pp-seg" id="focusSeg" role="group" aria-label="Window">
        <button type="button" data-span="15">15m</button>
        <button type="button" data-span="45">45m</button>
        <button type="button" data-span="120">2h</button>
        <button type="button" data-span="360">6h</button>
      </div>
      <div class="focus-charts" id="focusCharts"></div>
      <a id="focusDataLink" class="focus-link" href="/data">Open in the Data workbench →</a>
    </div>
  </div>
  <div id="settingsBackdrop" class="focus-backdrop" hidden>
    <div class="settings-sheet card" role="dialog" aria-modal="true" aria-label="Settings">
      <header>
        <div><b>Settings</b><small class="focus-readout">saved to your profile, on every device</small></div>
        <button id="settingsClose" type="button" aria-label="Close">✕</button>
      </header>
      <div class="settings-body">
        <nav class="set-rail" role="tablist" aria-label="Settings sections">
          <button type="button" role="tab" data-pane="baby" class="active">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.6l-1-1a5.5 5.5 0 0 0-7.8 7.8l1 1L12 21.2l7.8-7.8 1-1a5.5 5.5 0 0 0 0-7.8z"/></svg>
            <span>Baby</span>
          </button>
          <button type="button" role="tab" data-pane="alerts">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.5 21a2 2 0 0 1-3 0"/></svg>
            <span>Alerts &amp; reports</span>
          </button>
          <button type="button" role="tab" data-pane="display">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
            <span>Display</span>
          </button>
          <button type="button" role="tab" data-pane="signin">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 2l-2 2m-7.6 7.6a5.5 5.5 0 1 1-7.8 7.8 5.5 5.5 0 0 1 7.8-7.8zm0 0L15.5 7.5m3 3L21 8m-3.5-3.5L19 6"/></svg>
            <span>Sign-in</span>
          </button>
          <button type="button" role="tab" data-pane="device">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12.5a7 7 0 0 1 14 0"/><path d="M8.5 12.5a3.5 3.5 0 0 1 7 0"/><circle cx="12" cy="16" r="1.6"/><path d="M12 17.6V21"/></svg>
            <span>Device</span>
          </button>
        </nav>
        <div class="set-panes">
          <section class="set-pane active" data-pane="baby">
            <h3>Baby</h3>
            <p class="set-lede">Who the dashboard watches over, and when the night runs.</p>
            <div class="set-row">
              <div class="set-lab"><b>Owlet baby profile</b><small id="babyDetailsSource">Import details or enter them below.</small></div>
              <select id="babyProfileSetting"><option value="">Choose a baby profile</option></select>
            </div>
            <div class="set-row">
              <button type="button" id="refreshBabyProfiles">Refresh from Owlet</button>
              <button type="button" id="useOwletBabyDetails">Use Owlet details instead of my edits</button>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Name</b><small>Replaces “the baby” across every page.</small></div>
              <input id="babyNameSetting" type="text" maxlength="40" placeholder="e.g. Hazel"
                autocomplete="off" />
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Pronouns</b><small>Used in the written insights on Today and
                Rhythms.</small></div>
              <select id="babyPronounsSetting">
                <option value="she">She / her</option>
                <option value="he">He / him</option>
                <option value="they">They / them</option>
              </select>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Date of birth</b><small id="birthDateHint">Imported from Owlet when available. You can change it here.</small></div>
              <input id="birthDateSetting" type="date" autocomplete="off" />
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Night runs from</b><small>Tonight and Rhythms count this span as
                the night; everything else is the day.</small></div>
              <div class="pp-row pp-clock-row">
                <input id="nightStartSetting" type="time" value="19:00" />
                <span class="pp-to">to</span>
                <input id="nightEndSetting" type="time" value="07:00" />
              </div>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Feed tracking</b><small>Log bottles, nursing, and solids — feeds
                the Today chip, the evening report, and feed insights on Rhythms.</small></div>
              <select id="feedTrackingSetting">
                <option value="on">On</option>
                <option value="off">Off</option>
              </select>
            </div>
          </section>
          <section class="set-pane" data-pane="alerts">
            <h3>Alerts &amp; reports</h3>
            <p class="set-lede">What the dashboard should tap you on the shoulder about.</p>
            <div class="set-row">
              <div class="set-lab"><b>Low-O₂ alert</b><small id="o2AlertHint">Crossing below rings the
                bell, shows a toast, and — if you allow notifications — pings your device.</small></div>
              <select id="o2AlertSetting">
                <option value="">Off</option>
                <option value="92">Below 92%</option>
                <option value="90">Below 90%</option>
                <option value="88">Below 88%</option>
                <option value="86">Below 86%</option>
              </select>
            </div>
            <div class="set-row" id="pushRow" hidden>
              <div class="set-lab"><b>Push notifications on this device</b><small id="pushHint">Get
                device alerts such as low sock battery even when the dashboard is closed.</small></div>
              <div class="pp-seg" role="group" aria-label="Push notifications">
                <button type="button" id="pushToggle">Turn on</button>
                <button type="button" id="pushTest" hidden>Send test</button>
              </div>
              <fieldset id="pushChoices" class="push-choices" hidden disabled>
                <legend>Send me phone alerts for</legend>
                <label><input type="checkbox" id="pushBatteryChoice"> Sock battery (low or critical)</label>
                <label><input type="checkbox" id="pushPowerChoice"> Base Station power loss</label>
                <label><input type="checkbox" id="pushOxygenChoice"> Owlet low or critical oxygen</label>
                <label><input type="checkbox" id="pushMonitoringChoice"> Monitoring interrupted</label>
                <small id="pushChoiceStatus" aria-live="polite"></small>
                <small>These choices apply to this device only. Repeats are limited to every 2 minutes
                  for oxygen and 5 minutes for interruptions. Keep Owlet's own alerts on; push can be late or missed.</small>
              </fieldset>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Oxygen colour thresholds</b><small id="o2TierHint">Where an oxygen
                reading turns amber, then red — across every chart, report and number in the
                app.</small></div>
              <div class="set-tiers">
                <label><span class="tier-swatch warn"></span>Oxygen amber below
                  <input id="o2WarnSetting" type="number" min="70" max="99" step="1" inputmode="numeric" />%</label>
                <label><span class="tier-swatch bad"></span>Oxygen red below
                  <input id="o2CritSetting" type="number" min="70" max="99" step="1" inputmode="numeric" />%</label>
              </div>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Evening prep report</b><small>A daily nudge before bedtime — awake
                time, naps, and feeds so far.</small></div>
              <select id="readinessSetting">
                <option value="">Off</option>
                <option value="17:30">5:30 PM</option>
                <option value="18:00">6:00 PM</option>
                <option value="18:30">6:30 PM</option>
                <option value="18:45">6:45 PM</option>
                <option value="19:00">7:00 PM</option>
                <option value="19:30">7:30 PM</option>
                <option value="20:00">8:00 PM</option>
              </select>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Timezone</b><small>Sets when the report fires. Auto follows
                whatever device last opened the dashboard.</small></div>
              <select id="timezoneSetting"><option value="">Auto (this device)</option></select>
            </div>
          </section>
          <section class="set-pane" data-pane="display">
            <h3>Display</h3>
            <p class="set-lede">How the dashboard looks and how the charts read.</p>
            <div class="set-row">
              <div class="set-lab"><b>Theme</b><small>Auto follows this device's light/dark setting.</small></div>
              <div class="pp-seg" role="group" aria-label="Theme">
                <button type="button" data-theme-set="auto">Auto</button>
                <button type="button" data-theme-set="light">Light</button>
                <button type="button" data-theme-set="dark">Dark</button>
              </div>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Update every</b><small>How often the live view refreshes.</small></div>
              <select id="pollIntervalSetting">
                <option value="5">5 sec</option>
                <option value="10">10 sec</option>
                <option value="30">30 sec</option>
                <option value="60">1 min</option>
                <option value="300">5 min</option>
              </select>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Movement chart</b><small>The activity level is the sock's own
                normalized 0–100 scale — steadier night to night.</small></div>
              <select id="movementSourceSetting">
                <option value="raw">Raw sensor wiggle</option>
                <option value="bucket">Owlet activity level</option>
              </select>
            </div>
            <div class="set-row">
              <div class="set-lab"><b>Oxygen chart</b><small>Smoothing calms the line; dips still show
                at full depth in counts and reports.</small></div>
              <select id="o2DisplaySetting">
                <option value="raw">Every reading</option>
                <option value="smoothed">Smoothed average</option>
              </select>
            </div>
          </section>
          <section class="set-pane" data-pane="signin">
            <h3>Sign-in</h3>
            <p class="set-lede">The email and password for this dashboard login.</p>
            <div class="set-row">
              <div class="set-lab"><b>Email</b><small>What you type on the sign-in page.</small></div>
              <input id="loginEmailSetting" type="email" autocomplete="username" />
            </div>
            <div class="set-row">
              <div class="set-lab"><b>New password</b><small>Leave blank to keep the current one.</small></div>
              <input id="newPasswordSetting" type="password" minlength="8" maxlength="128"
                autocomplete="new-password" placeholder="••••••••" />
            </div>
            <div class="set-row set-row-confirm">
              <div class="set-lab"><b>Current password</b><small>Required to save either change.
                Changing the password signs out every other device.</small></div>
              <input id="currentPasswordSetting" type="password" autocomplete="current-password" />
            </div>
            <div class="set-save-row">
              <small class="set-feedback" id="signinHint"></small>
              <button id="saveSignin" class="pp-link-btn" type="button">Save sign-in changes</button>
            </div>
          </section>
          <section class="set-pane" data-pane="device">
            <h3>Device</h3>
            <div class="set-row">
              <div class="set-lab"><b>Fill gaps from Owlet history</b><small>Historical vitals use 10-minute averages. Turning this off keeps existing history.</small></div>
              <select id="historyBackfillSetting" aria-label="Fill gaps from Owlet history"><option value="on">On</option><option value="off">Off</option></select>
            </div>
            <p class="set-lede" id="historyBackfillStatus">Waiting to check Owlet history.</p>
            <p class="set-lede">The sock and base as Owlet reports them — captured once, refreshed
              when firmware or settings change.</p>
            <div class="dev-facts" id="deviceFacts"><small class="pp-hint">Loading device details…</small></div>
            <div class="dev-signal">
              <div class="dev-sig-head"><span class="pp-label">Signal quality</span><b id="sigNow">—</b></div>
              <div class="dev-sig-nav">
                <button id="sigPrev" type="button" aria-label="Previous day">‹</button>
                <span id="sigDay">Today</span>
                <button id="sigNext" type="button" aria-label="Next day" disabled>›</button>
              </div>
              <svg id="sigChart" viewBox="0 0 320 72" preserveAspectRatio="none" aria-label="Signal strength through the day"></svg>
              <div class="dev-sig-axis"><span>12 AM</span><span>6 AM</span><span>12 PM</span><span>6 PM</span><span>12 AM</span></div>
            </div>
            <div class="set-danger">
              <div class="set-lab"><b>Unlink this Owlet account</b><small id="unlinkHint">Stops collecting
                and permanently deletes this account's stored history. Can't be undone.</small></div>
              <button id="unlinkAccount" class="set-danger-btn" type="button">Unlink…</button>
            </div>
          </section>
        </div>
      </div>
    </div>
  </div>
  <div id="installBackdrop" class="focus-backdrop" hidden>
    <div class="install-sheet card" role="dialog" aria-modal="true" aria-label="Get the app">
      <header>
        <div><b>Get the app</b><small class="focus-readout">two ways to run Owlet Dashboard</small></div>
        <button id="installClose" type="button" aria-label="Close">✕</button>
      </header>
      <div class="install-body">
        <section class="install-opt">
          <h3>Install this page as an app</h3>
          <p>Opens in its own window, no browser bars. It's still this same
            instance — your data stays wherever this page is hosted.</p>
          <button id="installPwaBtn" class="install-cta" type="button" hidden>Install web app</button>
          <p class="install-hint">
            <b>iPhone / iPad (Safari):</b> Share → <b>Add to Home Screen</b>. Turn on <b>Open as Web App</b> if shown, then tap Add.<br>
            <b>Android (Chrome):</b> menu ⋮ → <b>Install app</b> / Add to Home Screen.<br>
            <b>Desktop Chrome / Edge:</b> the install icon at the right of the address
            bar, or menu → <b>Install Owlet Dashboard</b>.
          </p>
        </section>
        <section class="install-opt">
          <h3>Or get the Windows desktop app</h3>
          <p>Download the installer from the releases page:</p>
          <a class="install-cta" href="https://github.com/pbozzay/owlet-dashboard/releases/latest"
            target="_blank" rel="noopener noreferrer">Open the releases page →</a>
          <p class="install-hint"><b>You pick how it runs on first launch:</b></p>
          <ul class="install-modes">
            <li><b>Collect on this PC</b> — the app gathers readings itself, but only
              while it's open and the PC is awake, so expect gaps when it sleeps.</li>
            <li><b>Connect to your server</b> — point it at an always-on instance
              (Docker / Unraid) running Owlet Dashboard. The desktop app becomes a
              viewer with <b>complete data continuity</b> — nothing is lost when this
              PC sleeps. This is the best experience.</li>
          </ul>
        </section>
      </div>
    </div>
  </div>
  <div id="toastRack" class="toast-rack" aria-live="polite"></div>
  {OXYGEN_LEVELS_JS}
  {SHELL_JS}
  {scripts}
</body>
</html>"""
