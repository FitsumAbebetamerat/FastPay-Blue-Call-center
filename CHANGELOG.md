# Changelog: FastPay Blue CC VoIP Phone System

Newest first. Each release lists what changed, how to check it, and what is known not to work yet.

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
