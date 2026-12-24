# Changelog: FastPay Blue CC VoIP Phone System

Newest first. Each release lists what changed, how to check it, and what is known not to work yet.

## 8.4.5 (24 December 2026): voice on WhatsApp and Telegram

Voice and text on both channels: voice messages both ways on WhatsApp and Telegram, WhatsApp voice calls both ways through the phone system, and files from agents.

**Changed**
- **Voice messages, both ways.** Customers' WhatsApp and Telegram voice notes play in the Inbox with their length. Agents press **Voice**, speak, listen back, and send: the recording (WebM from Chrome and Edge, Ogg from Firefox, MP4 from Safari) is converted on the server to Ogg Opus mono, so it arrives as a real voice message (play button, waveform, speed control): WhatsApp `audio` with `voice: true` after a media upload, Telegram `sendVoice` with its length. Up to 15 minutes.
- **Files from agents** on every channel: photos (shown as photos), PDFs and other documents (WhatsApp `document` with the file name, Telegram `sendDocument`), video and audio, with the reply text as the caption; email replies carry the files as attachments. Up to 16 MB.
- **WhatsApp voice calls into the phone system** (Meta Calling API over SIP): customers press the call button in WhatsApp; Meta calls the phone system over TLS (port 5061) and signs in with the business number and Meta's SIP password; media is SRTP (SDES) with G.711. The call then follows the WhatsApp number's route on Phone system › Numbers (the IVR if it isn't listed): queues, agents' browser phones, recording, reports, screen pop.
- **Agents call customers back on WhatsApp** with **Call** in the conversation. The browser phone dials a one-use code (2 minutes, that agent's phone only); the customer's number never reaches the page, and only Inbox customers can be called. **Ask to call** sends Meta's call-permission request; the customer's answer shows in the conversation.
- Every WhatsApp call, answered or missed, in or out, appears in the customer's WhatsApp conversation with its length and who took it; a missed call opens the conversation as unread, and a call from the customer reopens WhatsApp's 24-hour window.
- **System settings › Messaging channels › WhatsApp voice calls**: business number, phone system address, SIP password; **Turn on calls at Meta** (sets SIP to this phone system, SDES and G.711 at Meta, and fetches the SIP password), **Get password from Meta**, **Check calls** (the certificate test Meta does, Meta's settings, the password, Meta's address ranges on the phone server) and **Turn off at Meta**.
- Phone server: downloads Meta's address ranges (AS32934, from RIPEstat, once a day, last good list kept) and lets them through the SIP access list and the firewall only while WhatsApp calls are on. SIP endpoint identification now also matches by the sign-in name (WhatsApp).
- Fixed: starting a **New message** opened the wrong conversation (the answer gave the message's id). Messages keep their order when a provider's time has whole seconds. Calls sent straight to a person (a number routed to an extension, no queue) now count as answered in reports instead of abandoned.
- Installer: adds ffmpeg (voice messages) on install and update.

**Tested**
- 4 new tests (178 platform tests pass): voice notes in from both channels; voice out from Chrome, Firefox and Safari recordings, checked as Ogg Opus mono of the right length; files out on all three channels; WhatsApp calls setup at Meta, the sealed password, the generated phone-system config and access list, one-use call codes, call permission request and reply, call logging (answered, missed, outgoing, answered without a queue).
- On the running system with real Asterisk 24, a stand-in for Meta's SIP server and the browser phone: a WhatsApp call came in over TLS with digest sign-in and SRTP, rang the agent on the Inbox page and connected (342/338 voice packets, none lost); the agent recorded a voice message in the browser and it went out as a WhatsApp voice message (Ogg Opus, mono, 4 s); the agent pressed Call and reached the customer on WhatsApp (440/440 packets); a Telegram customer's voice note played in the Inbox and the agent's recorded answer went out with sendVoice.

**Known limits**: not yet connected to the real Meta or Telegram (the stand-ins follow their published APIs). Meta allows calling only on numbers that can message 2,000+ customers a day; calls from the business are not allowed from US or Canadian business numbers and need the customer's permission. WhatsApp calls need a public host name with a certificate from a public CA on the phone server. Telegram bots can't make or take calls (Telegram's rule): Telegram has voice messages only. Downloading Meta's address ranges couldn't be tried from here (no internet access to RIPEstat).

## 8.4.4 (24 December 2026): WhatsApp, Telegram and email in one Inbox

Customers can now write to the contact center on WhatsApp, Telegram and email, and agents answer everything from one **Inbox**, next to their calls.

**Changed**
- New **Inbox** page (agents, supervisors, managers, administrators): conversations by channel with unread counts; **Mine**, **Unassigned**, **All open** (supervisors and up) and **Closed**; filter by channel; search. Agents see unassigned conversations and their own; they **take** one (or it becomes theirs when they reply) and can hand it back. Supervisors assign to anyone, showing each person's open conversations. New messages appear within 5 seconds.
- In a conversation: reply, **internal notes** customers don't see, **quick replies**, photos and files from the customer (shown or downloaded), delivery ticks (sent, delivered, read for WhatsApp), plain-language errors with **Try again**, close and reopen. A new message after closing starts a new conversation that goes back to the same agent within 7 days.
- **Customer link**: WhatsApp numbers are matched to the customer record automatically; Telegram and email are linked by the agent (search by customer ID or phone). The customer card (KYC, account, risk) and **earlier conversations** show beside the thread, and agents create a **case** from the conversation. Agents see masked phone numbers and addresses, as elsewhere.
- **WhatsApp** (Meta WhatsApp Business Platform, Cloud API): signed webhook (`/api/channels/whatsapp/webhook`, checked with the app secret), text, photos, documents, voice notes, locations and button replies in; text and **approved templates** out. Meta's **24-hour rule** is enforced: after 24 hours without a customer message, only a template can be sent, with its values filled in. Agents can start a WhatsApp conversation with a template.
- **Telegram** (bot from @BotFather): the jobs service reads new messages within seconds (no public address needed); private chats only; text, photos, files, voice and shared contacts in; text out.
- **Email inbox**: a shared mailbox (e.g. support@) read over IMAP (TLS) every 30 seconds; unread mail becomes conversations, replies are threaded (In-Reply-To and a `[#ref]` in the subject), quoted earlier text is removed, attachments kept, bounces and auto-replies ignored. Replies go out through System settings > Email from the shared address. Agents can start a new email conversation.
- **System settings > Messaging channels** (administrators): WhatsApp (phone number ID, account ID, access token, app secret, callback URL and verify token to paste into Meta, approved templates), Telegram (bot token), email inbox (address, IMAP server, sign-in by password or the same sign-in as System email, folder), an optional **automatic first reply** and the **quick replies**. **Test connection** for each. Tokens and passwords stored encrypted, never shown again.
- Outgoing messages are tried at once and retried after 1, 5, 15 and 60 minutes if the provider can't be reached; refusals that won't get better (blocked bot, number not on WhatsApp, expired token) stop at once with a sentence the agent understands. Every message sent, assignment and status change is in the audit log.
- Database: migration 0009 (conversations, channel_messages). Laptop installs create the tables by themselves on start.

**Tested**
- 5 new tests against stand-in WhatsApp, Telegram and IMAP servers and a real SMTP server: setup and secrets, forged webhook refused, verify handshake, duplicate deliveries stored once, photo download, 24-hour rule and templates, read receipts, undeliverable number, Telegram reading and replying, blocked bot, close and new conversation, threaded email reply and the customer's answer, case and customer link, retries with the provider down, automatic first reply, who may see what. 174 platform tests pass; migrations 0001-0009 run up and down on PostgreSQL 16.
- On the running system with the background services: WhatsApp, Telegram and email messages arrived in the Inbox; replies, a template after 24 hours, read receipts, a case from an email and the automatic first reply all worked in the browser.

**Known limits**: not yet connected to the real Meta, Telegram or a real mailbox (the stand-ins follow their published APIs). WhatsApp needs the system on a public https address, so it can't receive messages on a laptop. Agents can't send files yet (customers can). One WhatsApp number, one Telegram bot and one shared mailbox per system. SMS and web chat are not included.

## 8.4.3 (24 December 2026): email, working end to end

The email part of the 8.9 plan, brought forward. Billing and the public API (also 8.9) are still to come.

**Changed**
- **System settings > Email** (administrators): mail server, port, STARTTLS or TLS, username and password, or **OAuth 2.0** for Microsoft 365 and Google Workspace (client ID, client secret, refresh token; XOAUTH2); sender name and address, reply-to, the system's web address for links, alert recipients, and which emails to send. Passwords and tokens are stored encrypted and never shown again. Sending a password without encryption is refused.
- **Send test email** shows the mail server's answer in plain words (wrong password, certificate, port, unreachable).
- **Outbox with retries**: every email is queued and sent within 30 seconds; if the mail server is down it is retried after 1, 5, 15, 60 and 240 minutes; refusals that won't get better (wrong password, bad address) stop at once. **Delivery log** (last 50) with status, attempts, errors, attachments and **Retry now**.
- **Editable templates** for test, voicemail, missed call, alert, scheduled report, password reset and password changed, with placeholders, checks for unknown placeholders, **Preview** with sample values and **Back to default**. Emails go out as plain text plus a simple branded HTML version.
- **Voicemail by email with the recording attached**: Asterisk hands the message to the platform (`fastpay-vm-mail`), which sends the branded email; the phone server needs no mail server. Goes to the person's voicemail address or, if empty, their work email.
- **Missed-call emails** for people who switch them on (Extensions, or My phone with self-service).
- **Alert emails**: high and critical compliance alerts, and SIP trunk down / working again.
- **Scheduled reports are emailed** with the CSV attached (the run says where it went).
- **Password reset by email**: "Forgot your password?" on the sign-in page. The same answer whether or not an account exists; one-use links valid 30 minutes; only a hash is stored; 3 an hour per person and 10 per address; links use the configured web address, never the request's; a new password signs the person out everywhere and sends a "password changed" email. Two-step sign-in still applies.
- **Staff work email** on Staff & access (add or change per person; each address belongs to one person).
- Database: migration 0008 (users.email, email_outbox, password_resets). Laptop (SQLite) installs add the new column by themselves on start, keeping their data.
- nginx: the sign-in rate limit now covers /forgot and /reset too.

**Tested**
- 9 new tests against a real SMTP server (STARTTLS, sign-in): test email, wrong password, retries with the server down, voicemail with attachment, missed call, report CSV, password reset end to end, XOAUTH2 (Microsoft token request), templates. 169 platform + 35 adapter tests pass.
- On the running system: a call from the test carrier to an agent nobody answered produced a missed-call email and a voicemail email with Asterisk's 35-second recording attached (GSM WAV, plays); the test carrier going down and coming back produced "down" and "working again" alert emails.

**Known limits**: not yet tried with a real Microsoft 365 or Google account (the OAuth exchange is tested against a simulated token server); the platform doesn't receive email; one sender address for the whole system.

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
