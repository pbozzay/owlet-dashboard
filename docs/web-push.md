# Push notifications (optional, off by default)

The dashboard can send a Web Push notification to phones and browsers you
choose, even when the dashboard is closed. Every subscribed device gets the
device alerts: **low or critical sock battery**, **Base Station lost power**,
and **sock off** or **sock stopped reporting** (scheduled for a 60-second confirmation,
and suppressed while the sock is on its charger).
**Low-oxygen alerts** are a separate switch on each device and stay off until
you turn them on there. All of it is a convenience on top of the Owlet app,
not a replacement for it, and not a medical alarm.

To turn it on, set two variables and restart:

```bash
WEB_PUSH_ENABLED=true
WEB_PUSH_CONTACT=mailto:you@your-domain.com   # or https://your-domain.com (no path)
```

Use a real address: push services read it as the operator's contact, and Apple
answers `403 BadJwtToken` to placeholder domains such as `example.test`.

Then, on each device, open **Settings → Alerts & reports → Push notifications
on this device**, tap **Turn on**, and use **Send test** to check it.

- **iPhone / iPad (iOS 16.4+)**: add the dashboard to the Home Screen first
  (Share → Add to Home Screen) and open it from that icon. The dashboard must
  be served over HTTPS.
- **Low-oxygen alerts (optional, per device)**: under the push row, **Low-oxygen
  alerts on this device → Turn on**. That device then also gets a push when
  Owlet raises its own low-oxygen alert, and when a reading crosses the
  **Low-O₂ alert** level you chose in Settings. A push can be late or never
  arrive (no signal, a Focus mode, the push service), so keep the Owlet app
  and the Base Station alarm as your alarms; silence from the dashboard does
  not mean everything is fine. A new episode is announced at most once every
  5 minutes per sock.
- **Privacy**: notifications carry fixed, generic text ("Sock battery is low.
  Open the dashboard to check.") — never names, readings, or serial numbers.
  Subscriptions belong to the signed-in user; shared read-only links cannot
  subscribe. Signing out on a device also turns its notifications off
  (enforced on the server, so it works even from a stale page).
- **Limits**: delivery depends on Apple's/Google's/Mozilla's push services and
  on the device's notification and Focus settings, so it is best-effort. Each
  device event is announced at most once every 30 minutes per sock, and only while it
  is current (within 5 minutes). If the dashboard itself is down, it cannot
  send anything.
- **Key**: the server creates a VAPID key at `<data dir>/vapid_private.pem`
  (mode 0600) on first use. Keep it with your data backups and out of Git;
  deleting it invalidates every device's subscription. Override the location
  with `WEB_PUSH_VAPID_KEY_FILE`.
- **Turning it off**: set `WEB_PUSH_ENABLED=false` and restart. Nothing else
  changes; the `push_subscriptions` and `push_deliveries` tables are simply
  left unused.
