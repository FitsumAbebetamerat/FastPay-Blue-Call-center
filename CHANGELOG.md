# Changelog: FastPay Blue CC VoIP Phone System

Newest first. Each release lists what changed, how to check it, and what is known not to work yet.

## 8.4.2 (24 December 2026): SIP trunks from the admin page; voice first

**Changed**
- **Phone system > SIP trunks** (administrators): add any number of carriers from the browser. Ready-made starting points for Twilio, Telnyx and any SIP carrier. Per trunk: host, port, TLS/TCP/UDP, outbound proxy; sign-in by registration, by username and password, or by IP address; auth username, realm, expiry; caller ID (E.164), most calls at once, incoming/outgoing on or off; encrypted (SRTP) or plain voice; codec order (Opus, G.722, G.711 u-law/a-law, G.729 pass-through); keypad tones (RFC 4733, SIP INFO, in-band); carrier signalling and media IP ranges.
- **Failover**: outgoing calls try the trunks in the order shown (arrows to change it); a trunk that is down, congested or full is skipped automatically. Incoming calls count against each trunk's limit.
- **Test connection** button: name lookup, network and TLS certificate, and a real SIP request to the carrier, with a sentence per step. **Live status** on every trunk (registered, reachable, response time), reported by the phone server every minute.
- **Passwords**: stored encrypted with a key derived from the PBX's shared secret, never shown again, never in the generated files or logs in clear; only the phone server decrypts them.
- **Get calls working**: a 4-step checklist (trunk, numbers, extensions, test call) is the first tab for administrators.
- Security: the SIP access list (who may send SIP to the server) is now generated from the trunks plus the staff networks; the host firewall picks up trunk ranges automatically. The old `CARRIER*` lines in `pbx.env` are no longer used.
- Installer: `update` now rewrites the nginx rules and `stop` also ends leftover processes (an old web process could keep serving the previous version).

**Tested on Asterisk 24 against a second Asterisk acting as the carrier** (TLS + SRTP with registration, and UDP with username/password):
- A customer call through the carrier reached the IVR, the English queue and an agent's browser, which rang with the caller's name; two-way audio, 0 packets lost.
- An agent's call to +1 202 555 0123 went out through the first trunk with that trunk's caller ID; two-way audio, 0 lost.
- With the first trunk broken, the next call went out through the second automatically; two-way audio, 0 lost.
- A password containing ";" worked (escaped for Asterisk).

**Tests:** 160 platform (6 new: admin-only access, validation, password never returned, generated config and order, status, PBX-side decryption) + 35 adapter, all passing.

**Known limits:** not yet tried with a live Twilio or Telnyx account; outgoing calls are still limited to US and Canada numbers (Caribbean and premium codes blocked) until the fraud and spending engine (8.5); no emergency number handling yet (8.6), so don't take live outbound traffic before then; network readiness check (bandwidth, jitter, loss) and per-country E.164 dial rules are not built yet; IPv6 carriers not supported.

## 8.4.1 (23 December 2026): appearance for every user

**Changed**
- **Appearance** button at the top right of every page, including sign-in: theme (**Match device**, **Light**, **Dark**), **text size** (Standard, Large, Larger) and **High contrast** (stronger text and borders, underlined links). The choice is saved on the device for that person, applies before the page is drawn (no flash) and follows to every page and open tab. "Match device" follows the computer or phone's own light/dark setting.
- Dark mode fixes: the floating browser phone panel now follows dark mode (it stayed light before); tinted boxes such as the agent's "Next best action" no longer stay light (an 8.4 regression); green and amber status tags readable on dark; brand-blue text lightened in dark mode (contrast 2.6 to 4.0).
- Keyboard and accessibility: visible focus outline on every control, Escape closes the menu and returns focus, animations off when the device asks for reduced motion.

**Check it:** open any page, click **Appearance** at the top right, choose Dark. Sign out and in again: it stays dark. Try Large text and High contrast.

**Tests:** 154 platform (1 new: appearance on every page, applied in the page head) + 35 adapter, all passing. Checked in a browser in light, dark, device-dark, high contrast, large text and a 420-pixel-wide phone screen.

**Known limits:** the setting is per device, not per account (a person signing in on another computer chooses again); the browser's own date boxes (From/To) show dates in the computer's format.

## 8.4.0 (23 December 2026): Phase 2, name, time zone, 24-hour clock

**Changed**
- Product name **FastPay Blue CC VoIP Phone System** in every page title and header, the sign-in page and CSV file names. No "FastPAY" left in any page.
- Branding in settings (white-label): product name, short name, company, logo (PNG/SVG/JPEG/WebP, 200 KB, scripts refused in SVG), brand colour. New page **System settings** (administrators).
- Time zone setting (full IANA list, e.g. Africa/Addis_Ababa, Africa/Nairobi; daylight saving from the zone rules). Times stay stored in UTC and are converted for display in pages, reports, report exports, dashboards, live boards, call logs, sign-in history, scheduled reports, forecasts, business hours, holidays and SLA deadlines.
- 24-hour times everywhere (17:45), including time pickers (Opens/Closes, working day) and report columns, which now name the zone, e.g. "Time (Africa/Addis_Ababa)".
- Report date ranges and "per day" figures use local days, not UTC days.
- Phone system pages (Extensions, Numbers, Queues, Ring and hunt groups, Hours and holidays, Features, Blocklist and speed dials) are for **admin and manager only**, in the menu, the page and every API route (403 for everyone else). Supervisors no longer change their team's phones there.
- Inter font served by the system itself (no calls to Google; works offline).
- Upgrade safety: on first start, an existing install keeps the time zone its business hours already used (Africa/Nairobi if never changed) until an administrator sets one. New installs start on UTC; the demo data uses Africa/Addis_Ababa.

**Check it**
1. Sign in as admin, open System settings, pick Africa/Addis_Ababa, Save. The clock shows local 24-hour time.
2. Reports & analytics: time columns show "(Africa/Addis_Ababa)" and 24-hour times.
3. Sign in as supervisor and open /pbx: "You don't have access".

**Tests:** 153 platform (9 new: name on every page, branding validation, zone setting access, 24-hour formatter, report times, DST days, business hours zone, upgrade zone) + 35 adapter, all passing.

**Known limits**
- CSV exports carry the brand in the file name only; branded Excel and PDF exports come with Phase 6.
- The Admin & API setup page's SLA calculator still works out deadlines in the browser's own zone (display is in the system zone). It is replaced by the server's SLA engine in Phase 6.
- Emails: no email is sent by the platform yet (SMTP is Phase 7); Asterisk voicemail emails are unchanged.
- Amharic/Ethiopic text uses the system font until Phase 8 adds an Ethiopic font.
- One system time zone per install; per-tenant zones arrive with the tenant layer (Phase 3).
