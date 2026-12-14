# Push notifications (optional, off by default)

The dashboard can send a Web Push notification to phones and browsers you
choose, even when the dashboard is closed. Every subscribed device gets the
device alerts: **low or critical sock battery** and **Base Station lost
power**. Oxygen and heart-rate alerts are not sent as pushes. It is a
convenience on top of the Owlet app, not a replacement for it, and not a
medical alarm.

To turn it on, set two variables and restart:

```bash
WEB_PUSH_ENABLED=true
WEB_PUSH_CONTACT=mailto:you@your-domain.com   # or https://your-domain.com (no path)
```

Use a real address: push services read it as the operator's contact, and Apple
answers `403 BadJwtToken` to placeholder domains such as `example.test`.

Then, on each device, open **Settings → Alerts & reports → Push notifications
on this device**, tap **Turn on**, and use **Send test** to check it.

Once push is on, choose **Sock battery (low or critical)** and **Base Station
power loss** in Settings. Both start checked, and changes apply only to this
device. **Send test** works even with both choices turned off.
When the Home Screen app sends a setup test, **Configure notifications** opens
these choices directly.

- **iPhone / iPad (iOS 16.4+)**: add the dashboard to the Home Screen first
  (Share → Add to Home Screen) and open it from that icon. The dashboard must
  be served over HTTPS.
- **Privacy**: notifications carry fixed, generic text ("Sock battery is low.
  Open the dashboard to check.") — never names, readings, or serial numbers.
  Subscriptions belong to the signed-in user; shared read-only links cannot
  subscribe. Signing out on a device also turns its notifications off
  (enforced on the server, so it works even from a stale page).
- **Limits**: delivery depends on Apple's/Google's/Mozilla's push services and
  on the device's notification and Focus settings, so it is best-effort: a
  push can be late or never arrive, and silence from the dashboard does not
  mean everything is fine. Each event is announced at most once every 30
  minutes per sock, and only while it is current (within 5 minutes). If the
  dashboard itself is down, it cannot send anything.
- **Key**: the server creates a VAPID key at `<data dir>/vapid_private.pem`
  (mode 0600) on first use. Keep it with your data backups and out of Git;
  deleting it invalidates every device's subscription. Override the location
  with `WEB_PUSH_VAPID_KEY_FILE`.
- **Turning it off**: set `WEB_PUSH_ENABLED=false` and restart. Nothing else
  changes; the `push_subscriptions` and `push_deliveries` tables are simply
  left unused.
