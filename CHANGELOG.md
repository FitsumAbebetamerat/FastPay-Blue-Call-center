# Changelog: FastPay Blue CC VoIP Phone System

Newest first. Each release lists what changed, how to check it, and what is known not to work yet.

## 9.3.1 — AWS-ready credentials and key rotation (30 Dec 2026)

Everything since the 9.3.0 package (checksum 5e394351…44e0). Built and tested on WSL and the test server. **No credential has been moved to AWS or removed from app.env, and the AWS adapter is not enabled**: that is a separate release, waiting for FastPay's approval.

Update: `sudo fastpay-blue update` from the unpacked package. No database migration. Settings, secrets and data are kept. Saved secrets keep working as they are; run `sudo fastpay-blue rotate-key status` to see which ones the new format would re-seal.

**No rollback past this point without a backup.** From 9.3.1 on, these use formats older packages can't read:

- secrets saved on a page;
- new two-step enrolments;
- new recordings and attachments;
- anything re-sealed by `rotate-key` or `python -m app.rotate --apply`.

Take a backup before updating (`sudo fastpay-blue backup`). To go back, restore that backup.

### Central credential service (AWS-ready)
- **One way in for every credential.** Integrations now ask `app/secrets_service` for credentials by name. This covers the PBX (ARI, AMI, phone secret, telephony token), the database URL, sessions and MFA, recordings, video and TURN, identity verification, screening, AI, speech, SMS, customer API, Fastpay Connect, the messaging channels, mail and single sign-on. None of them reads the environment or the settings object directly any more. A test fails the build if one does.
- **Pieces of the layer:**
  - the provider interface (`SecretsProvider`);
  - the local WSL provider: the process environment, then an optional `CC_SECRETS_FILE` (must be chmod 600), then `.env`;
  - a central `SecretsService`, chosen once and injected; tests swap in a mock.
- **Naming:** `fastcc/<environment>/<domain>/<name>`, e.g. `fastcc/uat/pbx/ari-password`. These are the future AWS Secrets Manager names. A service only reads its own environment's names.
- **Validation:** minimum lengths, formats, and placeholder or development values. An invalid platform key stops start-up in production only (as before); everything else is reported.
- **Safe errors:** messages name the credential, never its value.
- **Access audit:** a count, first and last use, and purpose per credential, plus recent failures. `GET /api/system/secrets` (administrators, audited) lists all 41 catalogued credentials, never a value.
- **Never exposed:**
  - values handed out are scrubbed from log lines, tracebacks, error answers and System issues;
  - a test sets distinctive fake values and opens 135 administrator API pages: no value appears.
- **No credentials written in the code:** the built-in development key and demo password were removed. In development only, missing ones are generated once at random into `storage/secrets/development.env` (chmod 600, ignored by git).
- **AWS Secrets Manager adapter: prepared, not enabled.**
  - It is tested only with a stand-in client.
  - `CC_SECRETS_PROVIDER=aws` is refused.
  - It needs no AWS library and makes no network call.
- **Git:** `.gitignore` now also covers `*.env`, `.env.*`, `*.secrets`, `secrets/`, `*.pem` and `*.p12` (the `.example` templates stay). A new `platform/.env.example` holds placeholders only.
- **Tests:** 357 passed, 1 skipped (14 new). The adapter: 35 passed. Live check on the test server (uat, PostgreSQL): every service running, two-step sign-in, phone, video and channels working; no credential value in any log or API answer.

### Key rotation
- **Key versions:**
  - `CC_SECRET_KEY_PREVIOUS`, `CC_PHONE_SECRET_PREVIOUS` and `CC_RECORDING_KEY_PREVIOUS` (comma separated) are still accepted for reading; new data always uses the current key.
  - Sessions and shared links signed with an earlier key stay valid until they expire.
  - The SMS provider's inbound address keeps working, and survey replies still match.
- **Saved secrets** (channels, mail server, single sign-on) and two-step seeds are now sealed with AES-256-GCM, and each value names its key by an 8-character key id (`m2.` / `v2.`). The 8.x formats are still read. Carrier, WhatsApp SIP and integration secrets keep the PBX's format and are read under any phone-secret version.
- **Recordings and attachments** are now written as `FCCREC2`, with a key id. Older `FCCREC1` files open with any current or earlier recording or platform key.
- **`python -m app.rotate`:**
  - reports, for every tenant, what each saved secret, two-step seed and (with `--recordings`) recording is sealed with: current, earlier key, old format, plain text or unreadable;
  - `--apply` re-seals with the current keys in one transaction and is audited;
  - unreadable values are reported and never changed;
  - `GET /api/system/secrets/sealed` shows administrators the states, never values.
- **`sudo fastpay-blue rotate-key platform|phone|recording|status [--reencrypt]`:**
  - refused on an HA standby; asks you to type ROTATE (or `--yes`);
  - takes a backup first, then stops FastCC, moves the old value to `*_PREVIOUS` and writes a new random one;
  - for phone, writes the same new `PHONE_SECRET` to pbx.env;
  - re-seals, then starts FastCC again, which re-applies the phone system;
  - if re-sealing fails, the old settings are put back.
- **Catalog:** no credential is marked "needs work" any more. The platform key, phone secret, recording key and page-entered secrets are "ready". Page-entered secrets stay in the database, sealed by keys that come from the secrets provider.
- **Fixed during testing:** without systemd (WSL), the backup's lock was inherited by the services started afterwards, so the next backup or rotation said "another backup is running". The rotation's backup now runs in a subshell.
- **Tests:** 362 passed, 1 skipped (5 new rotation tests).
- **Live on the test server (uat, PostgreSQL; fictional data):**
  - the platform key, phone secret and recording key were each rotated;
  - 6 then 2 saved values were re-sealed, with backups taken first;
  - the PBX read the re-sealed carrier password with its new PHONE_SECRET;
  - all 10 services ran, and two-step sign-in worked;
  - no key, current or earlier, appeared in any log.

## 9.3.0 — High availability: two servers, one takes over by itself (30 Dec 2026)

**Channel readiness update (same version, package rebuilt 30 Dec 2026; its checksum changes)**
- **Channel readiness** at the top of System settings › Messaging channels: for each of the six channels, the steps done and the steps left, what to do next, when the last message came in and went out, and failures in the last 24 hours. It also shows the addresses to hand over: the WhatsApp callback URL, the SMS inbound URL, the website snippet and the app-chat interface. It warns when the server has no public https host name (`GET /api/system/channels/readiness`, administrators only).
- **Fetch approved templates from Meta:** reads WhatsApp Manager page by page and keeps only approved templates (name, language, body, number of parameters). Pending and rejected templates are listed so you know what is still waiting (`POST /api/system/channels/whatsapp/templates/sync`, audited).
- **Test buttons for SMS, website chat and app chat.** The SMS test checks the provider set-up without sending a text, so it costs nothing.
- **App chat for customers not yet in FastCC:**
  - messages are accepted instead of refused (404);
  - the app may send `name` and `phone`, and the customer system is asked by phone;
  - agents get one internal note to check identity before discussing the account;
  - the note never reaches the app.
- **Fixed: System settings page script (broken since 9.2.0).** The page's main script declared a variable twice and had a literal `</script>` inside a string, so browsers dropped it. A new test now parses every inline script on every page.
- **Tests:** 343 passed, 1 skipped (row-level security is PostgreSQL only). The channel and e-mail test modules need `aiosmtpd`; they now run instead of being skipped.


**Two servers behind one shared address** (`sudo fastpay-blue ha …`; INSTALL.md › High availability)
- **The shared address:** keepalived (VRRP, unicast between the two servers) moves the address staff, phones, carriers and video use.
- **The database:** PostgreSQL streams every change to the standby (replication slot; optionally synchronous, so no change is lost).
- **Files:** recordings, voicemail, documents, settings, secrets and certificates are copied to the standby every minute (rsync over SSH with a key used only for this).
- **The standby** runs only the database; the application starts there when it takes over.
- **Commands:**
  - `ha setup --primary | --standby`: the standby copies settings, secrets and the database from the primary, and both present the shared address in their phone and video settings;
  - `ha key` and `ha trust`: the two servers trust each other;
  - `ha status`: which server is active, how far behind the standby is, and the last file copy;
  - `ha switchover`: planned, nothing lost;
  - `ha drill`: timed switchover with a written report; this server then rejoins as the standby;
  - `ha rejoin`;
  - `ha apply`, `ha off`.
- **No two active servers:**
  - a failed server never takes the address back by itself;
  - if its database is still a primary while the other server is active, it marks itself "must rejoin" and won't become active until `ha rejoin`;
  - a server that can't reach the network gateway gives up the address;
  - changing settings reloads keepalived instead of restarting it, so the address doesn't move by accident.
- **On the standby,** `start` leaves the application stopped and `update` doesn't migrate the database (that happens on the active server and follows by replication).
- **Monitoring:** Admin › System issues and the Security page (Backups & servers) show:
  - the other server not reachable;
  - the standby behind or not connected;
  - file copies failing;
  - a server that must rejoin.
- **RTO and RPO** are set out in INSTALL.md:
  - **unplanned failover:** about 3-4 s for the address to move, plus 20-60 s for the services to start. The last few seconds of changes can be lost (none when synchronous), plus files from the last minute;
  - **planned handover:** nothing is lost;
  - **calls in progress drop** in both cases.

**Checks done for this release**
- 4 new automated tests (the platform's view of the two servers); the full suite passes (322, 3 skipped).
- **Live database test on the test server,** with two PostgreSQL clusters standing in for the two servers and the installer's own functions:
  - the standby copied the database (3 s) and followed changes (0 s behind);
  - the primary was stopped abruptly, and the standby was promoted with every committed row;
  - when the old primary came back it was refused, both by the health check and when asked to become active;
  - it rejoined as the standby (3 s) and received new changes;
  - it was handed back with nothing lost.
- **Live test of the moving address,** with two network namespaces and the installer's keepalived settings:
  - the first election took 2.5 s;
  - after the active server was killed, the address moved in 3.6 s;
  - when the failed server came back, it didn't take the address back;
  - when the active server lost its gateway, it stepped down and the address moved in 6.3 s.
- **Not tested here:** the SSH file copies and `ha setup`, `switchover` and `drill` between two real machines. This needs two servers; run `ha drill` in dev-UAT before UAT and production.

## 9.2.0 — Data protection, website and app chat, customer mood and repeat complaints (30 Dec 2026)

**Data protection (new page, Compliance)** for compliance officers and administrators. Auditors and security administrators can look.
- **Customers' requests about their data:** a copy, a correction, deletion, stopping marketing, and data to take elsewhere.
  - Any staff member records the request; compliance handles it.
  - The deadline is 30 days (a setting), extendable once with a reason. Alerts go out 5 days before, and every day once it is late.
  - **Steps:** identity checked (and how) → prepared → approved by a **second person** (four eyes) → completed, or refused with a reason.
- **A copy of the data** (JSON, encrypted on the server, released only after approval):
  - it includes profile, contacts, cases and notes, calls (summary and transcript), all conversations, survey answers, consents and the list of documents;
  - it leaves out anti-money-laundering, sanctions, PEP, fraud and screening information, so the customer can't be tipped off. What was left out is recorded in the request's history.
- **Corrections** (name, title, phone, language, country) are prepared by one person and applied by another, and show on the customer's timeline. KYC details still go through a KYC review.
- **Deletion:** what the law lets FastPay erase is erased: survey answers, website and app chats, extra contacts. Marketing stops. Records FastPay must keep (KYC, transfers, cases; 10 years by default) stay, and the request says so. A customer with nothing to keep is anonymised.
- **Stopping marketing:** marketing consents are withdrawn and the number goes on the marketing do-not-call list.
- **Legal holds** on a customer (everything about them), a case, a conversation or a call. Held data is kept whatever the retention rules say, until the hold is released. Recordings of a customer on hold are kept too.
- **Retention for every kind of data**, applied every night:
  - call transcripts and summaries;
  - closed conversations with their files;
  - survey answers;
  - the SMS log;
  - closed cases with notes and files;
  - updates;
  - meetings;
  - quality records;
  - leave and swaps;
  - closed data requests;
  - the sign-in log.

  Recordings and staff messages keep their own rules. The audit log stays append-only. Some kinds have a minimum (cases and data requests: one year).
- **Record of processing:** a starting point for the legal review against Personal Data Protection Proclamation No. 1321/2024, filled in from this system's settings: data, purpose, legal basis, how long it's kept, where it is stored, and who it is shared with. It can be downloaded as CSV. It needs FastPay's lawyers; it isn't legal advice.

**Website chat and app chat (new message channels in the Inbox)**
- **Website:** add one line to FastPay's pages (`<script src="https://<FastCC address>/chat/widget.js" async>`). Visitors chat with agents in the same Inbox as WhatsApp.
  - Only the website addresses listed in System settings › Messaging channels may use it. This is checked on every call, and browsers enforce it.
  - The visitor's chat key stays in their browser; FastCC keeps only its hash.
  - A phone number typed into the form doesn't link the chat to a customer record: the agent verifies the person first.
  - Title, greeting, colour and privacy note can be set.
- **App:** the mobile app's own server sends and fetches messages for a customer it has signed in, with the mobile-app key. The chat is linked to that customer.
- Both appear in the Workspace and Inbox with their own channel filters, and public addresses are rate-limited.

**Customer mood and reason, angry customers, repeat complaints**
- **Mood and reason:** each customer message is read with simple rules that stay on the server, and the Inbox shows the mood (calm, upset, angry) and the reason (transfer status, refund, top-up, balance, KYC, sign-in, fees, complaint).
- **An angry customer** alerts supervisors once per conversation.
- **Repeat complainants:** 3 or more complaints within 30 days (complaint-type cases, low survey scores, angry conversations). Supervisors are told once a month per customer, and their open complaint cases move up to P2 (both can be switched off).
- **Quality & satisfaction › Complaints:** repeat complainants, case types that are rising (last week against the 4 weeks before), cases per type per week, and mood and reasons for the last 7 days.
- The AI assistant (suggested replies and summaries, since 8.x) is unchanged and can still be asked for a fuller reading.

**Checks done for this release**
- 8 new automated tests; the full suite passes (318, 3 skipped). Migration 0023 was rolled back and forward on PostgreSQL.
- PostgreSQL found a status value longer than its column; fixed before release (SQLite doesn't check lengths).
- The app role may delete what retention removes, and can't touch the audit log.
- **On the test server, in real browsers:**
  - a visitor on a (fictional) website page started a chat through the widget;
  - it reached the agent's Inbox, marked "upset" and "transfer status";
  - the agent's reply appeared in the visitor's chat box.
- **A copy request on the test server:** the first compliance officer recorded it, checked identity and prepared the copy. The same person couldn't approve it; a second compliance officer approved it, and the copy downloaded (anti-money-laundering fields left out and listed).

**Not in this release:** a widget translated into other languages, file uploads in website chat, and live transcription of calls for the mood rules (calls keep the after-call summary).

## 9.1.0 — Quality, customer satisfaction surveys, leave and shift swaps (30 Dec 2026)

**Quality & satisfaction (new page, Supervision and reports)** for supervisors, managers and administrators. Auditors can look but not change anything.
- **Evaluation forms** (managers and administrators):
  - sections with weights, each with yes/no or 0-to-N scale questions, their own weights and an optional guide;
  - "not applicable" where allowed;
  - **critical questions**: a "no" makes the whole evaluation 0% and failed;
  - pass mark, and whether the form is for calls, messages or both.
- **Forms keep their versions.** A form that has been used is never changed: saving makes the next version, and old evaluations keep theirs. A starter form ("Customer call") is there on first use, to change to your own standard.
- **Calls to evaluate:** each week, a random choice of each agent's answered calls that nobody has evaluated yet (4 per agent by default), with a link to the recording.
- **Evaluating:**
  - the score updates as you answer;
  - add a note to any answer;
  - save a draft, then submit. Every question must be answered (or marked not applicable) before you can submit.
- **The agent is told,** reads the evaluation on **My schedule & requests › My quality**, and acknowledges it (optionally with a comment) or disputes it within 7 days.
- **Disputes go to a reviewer,** who decides and may change the answers. The agent can't decide their own, and every step stays in the evaluation's history.
- **Coaching:** plan it for an agent, from an evaluation or on its own (topic, what to do, due date). The agent acknowledges it, and the coach marks it done with an outcome.
- **Results:** average, pass rate, critical misses and disputes per agent, side by side with each agent's customer satisfaction.

**Customer satisfaction surveys**
- **When surveys go out:**
  - after a call answered by a person, by SMS;
  - after a closed conversation, on its own channel: WhatsApp, Telegram or e-mail. Conversations nobody from FastPay answered aren't surveyed.
- **How customers answer:** each survey has a personal link to a short page (1-5 and a comment), or the customer just replies "1" to "5". Such a reply is recorded as the answer and doesn't open a new conversation.
- **The mobile app** sends in-app answers with its own key (`POST /api/public/surveys/app`, header `X-App-Key`). The key is made on the page, shown once and stored only as a hash.
- **Rules:**
  - on/off per channel and per source;
  - share of contacts asked;
  - wait after the contact;
  - no second survey to the same person within 7 days;
  - quiet hours (local time);
  - how long the link stays open;
  - the question;
  - the low-score level.
- **A low score (2 or less)** opens a "Customer complaints" follow-up case and alerts supervisors.
- **Answers after a call** also become the call's satisfaction figure, so every existing report includes them.
- **Results:** response rate, CSAT, share of satisfied customers (4-5), ratings by channel and agent, and customers' comments.
- **Privacy:** numbers and addresses are stored masked, and matched only through a keyed hash. The survey page asks customers not to write card numbers or PINs. Survey pages and the app address are rate-limited.

**My schedule & requests (new page, My work)** for all staff.
- **The next three weeks of shifts** with breaks, today's adherence, and leave left. It also shows your quality average and customer satisfaction.
- **Leave:**
  - kinds: annual, sick, unpaid, training, other;
  - notice rules: 3 days ahead; sick leave can start today or be recorded up to 14 days back;
  - the annual allowance is checked, counting working days only.
- **Planners approve or refuse leave** (never their own). They see how many of the same team are already off each day, and the person's balance.
- **Approved leave replaces the shifts.** If it is cancelled, the original shifts come back.
- **Shift swaps:**
  - exchange your shift for a colleague's, or give it away;
  - the colleague agrees first, then a planner approves (this can be switched off);
  - checks: both shifts exist, the days are ahead, nobody gets two shifts on one day, and the minimum rest between shifts (11 hours) holds.
- **Rules** (managers and administrators): annual days, notice, team limit, rest hours, notice for swaps, and planner approval.

**Other changes**
- The Calls page opens one call from a link (`/calls#call=<id>`).
- The installer writes `CC_PUBLIC_URL` (the HTTPS address, for survey links), keeps it in step with the domain, and adds a rate limit for public survey pages.
- Database migration 0022 (6 tables with row-level security).

**Checks done for this release**
- 11 new automated tests; the full suite passes (310, 3 skipped). Migrations 0021-0022 were rolled back and forward on PostgreSQL.
- **On the test server, in real browsers:**
  - a supervisor evaluated a sampled call (score 83.3%, worked out by hand to match);
  - the agent disputed it, and a manager decided the dispute;
  - coaching was planned;
  - an agent asked for annual leave and a supervisor approved it;
  - a give-away swap was accepted by the colleague and approved, and the shift moved to the colleague.
- **A survey answered through nginx:** a 2/5 opened a follow-up case, and a second answer was refused. With SMS not set up, call surveys were recorded as not sent, with the reason.

**Not in this release:** survey answers by voice (IVR) after a call (the 1-5 keypad rating stays as before), automatic leave accrual, and swaps of part of a shift.

## 9.0.0 — Staff messaging, video calls and meetings (29 Dec 2026)

**Messages (new page, My work)** for every staff member.
- **Conversations:** one-to-one, groups (the creator adds people; anyone can leave), and a channel for each team in
  Staff & access, kept up to date by itself.
- **Each message shows the sender's extension.** Delivery and read receipts (✓ sent, ✓✓ delivered, ✓✓ read), unread
  counts on the Messages link on every page, search across your own conversations.
- **Files** (the CRM's allowed types and size) are stored encrypted. Only members of the conversation can download them,
  and each download is audited.
- **Rules** (System and security administrators, on the page's settings):
  - edit within 15 minutes;
  - the sender may delete their own messages, and administrators any message;
  - files up to 10 MB;
  - messages kept 365 days (0 = for ever), removed by the background worker.
- **The extension's "Staff messaging" switch (8.10) now takes effect:** off means the person can neither read nor send,
  and others can't start a conversation with them.

**Video calls and meetings (new pages: Meetings, and a meeting room for each one)**
- **Video call** from any one-to-one conversation. It rings on whatever FastCC page the other person has open, and they
  can join or decline.
- **Meet now, or schedule:** title, time (in your own time zone), length, agenda and invitees. Invitations arrive as a
  staff message with the link.
- **Waiting room** (on by default): the host and moderators come straight in; everyone else waits until a moderator lets
  them in or refuses.
- **Moderators** (chosen when scheduling, or promoted in the meeting) can mute someone's microphone, remove them (they
  can't come back) and end the meeting for everyone.
- **In the meeting:** camera, microphone, screen sharing (with its sound), a speaker highlight, and the agenda.
- **Attendance** comes from the video server's own reports, not the browser: who attended, how often they joined, and
  minutes in the meeting. It can be downloaded as CSV by the host, moderators, managers and auditors.
- **Passes:** FastCC gives each person a pass for one room, valid for 10 minutes to join, and only after the checks
  above. The video server signs its reports with the shared secret, and FastCC accepts them from this machine only.
- **New extension switch, "Video calls and meetings" (on by default):** off means no meetings. Department, reception,
  conference-room and virtual numbers have it off.
- **Rules** (Meetings › Meeting rules):
  - on/off;
  - the waiting room default;
  - screen sharing;
  - people per meeting (50);
  - usual and longest length;
  - how early people can join;
  - how long a video call rings.

**Relay for restrictive networks (TURN):** coturn on the server, with credentials that expire after 12 hours.
- It is used by the browser phone and by meetings.
- It never relays to the server's own loopback, link-local or multicast addresses, and by default not to private networks.
- It uses the web certificate (5349/TLS) and re-reads it on renewal.

**Installer**
- Installs the LiveKit video server (1.9.4, Apache 2.0, checksum pinned for amd64 and arm64; works offline from `vendor/`)
  and coturn (servers), as the services `meet` and `turn`.
- Settings: `/etc/fastpay-blue/media.env`. Secrets go to `app.env` (generated, kept on update). Apply with
  `sudo fastpay-blue media [--show]`.
- nginx passes `/rtc` to the video server. The video server's reports are accepted from this machine only.
- A new web address also updates the relay's name.
- The firewall script opens the video and relay ports from `media.env`.

**Checks done for this release**
- 12 new automated tests; the full suite passes (299, 3 skipped). Database migration 0021 runs on PostgreSQL with row-level security.
- **Two real browsers** (Chromium with test camera and microphone) on the test server (PostgreSQL, Asterisk, LiveKit, coturn):
  - a message was sent and answered, and showed "read";
  - the meeting's waiting room worked, and the host let the agent in;
  - both received each other's video (1280 and 640 wide);
  - screen sharing reached the host;
  - the moderator's mute switched the agent's microphone off;
  - attendance was recorded from the video server's reports;
  - "End for everyone" closed the room for the agent.
- **Relay:** allocation and data with valid credentials (UDP and TLS). Wrong and expired credentials were refused, and
  private and loopback destinations were refused (403). A certificate reload was confirmed in the log.

**Not in this release:** guests from outside FastCC in meetings, recording meetings, and meeting chat (use the
conversation in Messages). Desk phones don't join meetings (they call extensions as before).

## 8.10.0 — Extension management (29 Dec 2026)

**Extensions (new page, Administration)** for system and telephony administrators and managers; supervisors, security administrators and auditors can view it.
- **Every staff phone now has an extension record**, made automatically with the number it already had. The phone system behaves as before until someone changes a setting.
- **New kinds of number** (not 1000-1999, which stay staff phones):
  - **department and reception lines** ring several extensions together, then play FastCC's own "nobody can answer" prompt;
  - **conference rooms**;
  - **virtual numbers** forward to an extension, another line or an outside number;
  - **temporary extensions** switch themselves off after their date.

  Clashes with team lines, ring groups, parking, conference rooms and emergency numbers are refused.
- **Details** for each extension: category (employee, agent, supervisor, management, department, reception, conference room, virtual, temporary), person, department, designation, location, status and notes.

**Services, each on its own switch**
- **Switches:** internal calls, outside calls, voicemail, forwarding and follow-me, call pickup, intercom, presence, recording, video, staff messaging, browser phone and desk phone.
- **Switching one off never removes the extension or the other services.** For example, video off leaves voice, voicemail and messaging working.
- **The switches change the phone system itself:**
  - the endpoint's presence subscription and pickup group;
  - the recording opt-out and intercom refusal;
  - video codecs;
  - voicemail and forwarding settings;
  - outside calls are refused by the dialling rules.
- **Dependencies are checked**, e.g. outside calls need internal calls, and a staff extension with calls needs a phone.

**Limits and security**
- **Limits:** phones signed in at the same time, outside calls (none, this country only, international), voice encryption (required, or optional for old desk phones), the networks a phone may be used from (desk phones: SIP permit and deny; browser phones: checked by FastCC), and approval for new browsers.
- **Devices:** every browser that signs in to an extension is listed. A new one can wait for approval, and any can be removed.
- **Replacing the phone password** for an extension cuts off every phone using the old one within a minute. The phone server and FastCC derive the new password the same way, and no password crosses the network.

**Extra parameters, versions, templates, files**
- **Extra phone-system parameters** from an allowed list (DTMF mode, language, RTP time-outs, session timers, caller-ID privacy, etc.). Each value is checked, and they are added or removed one at a time.
- **Versions:** every change is a version with who, when and why. Any version can be compared with the current one and restored exactly; the restore is itself a new version.
- **Templates:** save one from any extension, then apply it to chosen extensions, a whole category or a department. Each extension is checked on its own, so one refusal doesn't stop the rest. An extension's settings can also be copied to others.
- **Export and import (CSV):** the import checks every line first and changes nothing if any line is wrong. Staff extensions are created in Staff & access, not from a file.

**Checked:**
- 287 automated tests, 11 of them new: every switch's effect on the generated phone-system files, disabling without deleting, outside-call limits, dependency, parameter and network checks, single-parameter removal, compare and exact restore, templates on a category, shared lines and number clashes, all-or-nothing import, device approval and removal, the password replacement (old browser cut off, new password issued), office-network limits, temporary expiry, and who may change what.
- On the live phone server (Asterisk 24): the extension's DTMF mode, language, presence and phone limit applied; the department line rings its people; and after replacing the password, the phone server holds exactly the new password FastCC derives (the old one is gone).

## 8.9.0 — CRM core: Customer 360, case lifecycle, SLAs, search, duplicates and merging (29 Dec 2026)

**Customers & cases (new page, My work)**
- **Search by anything:** name, customer ID, phone (any of the customer's numbers), e-mail, wallet number, account reference, transaction or remittance reference, or case number. Each result says what it matched on.
- **Masking:** names and numbers are partly hidden except for compliance roles. The page reminds staff that a phone number alone doesn't prove identity.
- **Customer 360** has separate sections:
  - **Overview:** personal details, KYC status, expiry, next review and documents (decisions stay in Compliance & KYC), and communication consents.
  - **Contact:** several phones, e-mails, addresses, wallets and accounts, each with a label and a main one.
  - **Wallet & transactions:** read only, from FastPay's customer system. Other parties are masked.
  - **Interactions:** one timeline of calls, conversations, cases, account changes, documents and merges.
  - **Cases**, **Documents**, and **Duplicates**.
- **Relationship officer:** a supervisor, manager or CRM administrator can assign one.
- **FastCC never moves money:** the wallet enquiry is GET-only, and refunds and reversals stay in Requests and FastPay's own approval.

**Cases and tickets**
- **Statuses:** New, Open, Assigned, In progress, Pending customer, Pending third party, Escalated, Resolved, Closed and Reopened. Each status lists the moves allowed from it; the old names still work.
- **Each case records:** ticket number, subject, channel, who opened it, first response, resolution and resolution code, closure date, how many times it was reopened, attachments, and the full history of status changes, assignments and escalations.
- **Rules:**
  - resolving needs a note on how;
  - reopening needs a reason and starts a fresh deadline (after the reopen period, only a supervisor can reopen);
  - compliance case types stay with compliance.
- **Assignment:** agents take cases themselves; supervisors assign them and move them between departments.
- **Queues:** all open, mine, not assigned, past deadline and resolved, with filters.

**SLA and escalation**
- **First-response target** per priority (the time until a person other than the opener acts), as well as the deadline to resolve.
- **Alerts:** a missed first response or a missed deadline adds a note to the case and an update for supervisors and managers (compliance for compliance cases) and for the person working it.
- **CRM settings** (CRM administrators, managers, system administrators):
  - deadlines per priority (first response, resolve, escalation point, working hours or 24/7);
  - each case type's priority and department;
  - the reopen period, resolution codes, document types, and file types and sizes.

**Duplicates and merging**
- **Possible duplicates** are found by the same phone, e-mail, wallet, account, ID document, or name and date of birth, with a match score and reasons.
- **Merging** (compliance, CRM administrators, system administrators) needs a reason. It moves calls, cases, conversations, consents, KYC records, transfers, contacts and documents. The merged record points to the one it went into, so old links still work.
- **Every merge can be undone**, which puts every moved item back. Merges are audited and shown on both customers.

**Documents and attachments**
- **Files on cases and customers** are encrypted on disk (AES-256-GCM) with a fingerprint that is checked on download.
- **Checks:** type and size limits, and the content must match the name (a PDF must be a PDF). Program and web-page files are never allowed.
- **Audit:** downloads and removals are recorded, and removed files are kept for investigations.

**Customer & KYC system** (Integrations): optional read-only paths for the wallet, recent transactions and reference lookup.

**Roles:** KYC officers and CRM administrators can use the CRM within their limits.

**Checked:**
- 276 automated tests, 11 of them new: the lifecycle from new to reopened, old status names, compliance case limits, assignment rules, first-response and deadline alerts (not repeated), masked and full contact details, search by e-mail, wallet, reference and name, duplicates, merge and undo, encrypted files (wrong types and fake PDFs refused), the read-only wallet enquiry against a stand-in FastPay system, and CRM settings rules.
- On the server: migration 0019 rolled back and forward on PostgreSQL, and the page checked on screen with sample customers and a case.

**Needs FastPay:** the real wallet, transaction and reference endpoints of the customer system, set up in Integrations.

## 8.8.0 — Production safety: backups, attack protection, the eleven roles, single sign-on, Security page (29 Dec 2026)

**Backups (server and laptop installs)**
- **Every night at 02:17:** the database, all settings, secrets and keys, and the recordings and voicemail go into one encrypted file (AES-256). The file has a SHA-256 fingerprint, and the database is copied while FastCC keeps running.
- **Settings** are in `/etc/fastpay-blue/backup.env`, with defaults that work: whether backups run, the folder, the time, how many days to keep, whether to include recordings, and a copy elsewhere (`BACKUP_COPY_TO`: a mounted folder or `user@host:/path`).
- **Commands:**
  - `sudo fastpay-blue backup` makes one now;
  - `sudo fastpay-blue backups` lists them and checks each fingerprint;
  - `sudo fastpay-blue restore <file> [--key <file>]` puts one back, on this server or a new one.
- **Restore safety:**
  - it refuses a wrong key, a changed or damaged file, and a backup from the other install type;
  - it keeps a safety copy of the current settings first;
  - it applies newer database migrations afterwards.
- **The key** (`/etc/fastpay-blue/backup.key`) must be kept somewhere else: without it no backup can be opened. The installer says so.
- **In FastCC:** "Last night's backup failed" and "No recent backup" appear in System issues. The Security page shows the last backup and has a **Back up now** button.

**Attack protection (server installs)**
- **fail2ban blocks addresses** after repeated failed SIP sign-ins (Asterisk's security log) or failed FastCC sign-ins (new `auth.log`, never with passwords).
- **Settings** are in `/etc/fastpay-blue/security.env`: attempts, period, how long to block, and addresses never to block. Apply them with `sudo fastpay-blue protect`; `--status` shows who is blocked.
- Each setting applies only to FastCC's own rules. Other rules on the server (ssh) are left alone.

**The eleven roles of the specification**
- **New roles:** Telephony administrator, Security administrator, CRM administrator, KYC officer, Auditor and Management. They join System administrator, Contact centre manager, Supervisor, Agent and Compliance officer (plus Office, phone only).
- **How they work:** each new role acts as one of the existing levels and is narrowed to its own pages and APIs. For example, a telephony administrator manages only the phone system, and a KYC officer sees KYC but not screening hits or alerts.
- **Auditor and Management** can look but not change anything. Their pages say "View only".
- **Only a system administrator** gives or removes administrator-level roles. A security administrator manages everyone else.
- **The "keep one administrator" rule** counts only full system administrators.

**Single sign-on (Microsoft Entra ID, Google Workspace, any OpenID Connect)**
- **Security › Single sign-on** takes the tenant or issuer, client ID, client secret (sealed) and the button text, and shows the redirect address to register.
- **Secure flow:**
  - authorization code with PKCE, state and nonce;
  - the ID token is checked against the provider's published keys (issuer, audience, expiry);
  - nothing from the token is logged except who signed in.
- **Matching:** by the linked provider account, then by e-mail on an active FastCC account. Nobody gets in without an account, unless account creation is switched on for named e-mail domains with a group-to-role mapping.
- **Optional extras:**
  - provider groups or app roles can set FastCC roles at each sign-in (a full administrator is never lowered);
  - the provider's MFA can count as the second step;
  - "passwords for administrators only" makes everyone else use single sign-on, with administrators kept as break-glass.

**Security page (administrators, security and telephony administrators, auditors)**
- **Figures:** failed sign-ins and phone sign-ins, locked accounts, missing two-step sign-in, administrator accounts, single sign-on links, exports, and changes to access and settings.
- **Lists:** open security alerts, failed sign-ins by address, blocked addresses, every administrator-level account, and recent access and setting changes.
- **Audit log:** search and filter, then download it as CSV (the download is itself recorded).
- **Monitoring every 5 minutes**, with editable limits:
  - many failed sign-ins or SIP sign-ins from one address;
  - one person exporting a lot, or opening an unusual number of customer records, in an hour;
  - backups failed or too old.

  Alerts go to administrators and close by themselves.

**Fixes**
- The sign-in page no longer inserts the message text from the address bar as HTML.

**Checked:**
- 265 automated tests, 12 of them new for this release. They include a stand-in OpenID provider that signs real tokens: correct sign-in, an unknown person, a forged state, the wrong audience, a refused code, group roles, account creation and passwords for administrators only.
- On a live server install:
  - backup with an off-site copy; list with fingerprints;
  - a wrong key and a damaged file both refused;
  - data changed after a backup came back as it was, with the site answering and database protections intact;
  - fail2ban blocked a test address for SIP and for web sign-ins;
  - migration 0018 rolled back and forward on PostgreSQL;
  - the Security page and the view-only banner checked on screen.

**Not tested here:** a real Microsoft or Google tenant (it needs FastPay's own).

## 8.7.1 — Free HTTPS with Let's Encrypt, every setting configurable (29 Dec 2026)

**Free HTTPS certificate**
- **One command:** `install --server --domain cc.yourdomain.com --letsencrypt` gets a free certificate from Let's Encrypt. WhatsApp needs a trusted certificate like this: Meta refuses plain http and self-signed certificates.
- **WhatsApp calls:** add `--pbx-domain pbx.yourdomain.com`; one certificate covers both names and is also put in place for the phone server (port 5061).
- **Renews by itself:** checked twice a day, renewed when about a third of its life is left. nginx switches at once without interruption. The phone server reads its certificate only when it starts, so it restarts with the new one only when no call is up, inside a night-time window (or after waiting a week).
- certbot runs in its own Python environment (`/opt/fastpay-blue/certbot`), so changes to Ubuntu's Python libraries can't break renewals.

**Works without a domain, configurable later**
- `install --server` without `--domain` now works: placeholder address `fastcc.local`, a temporary certificate, open by the server's IP meanwhile.
- **Every HTTPS setting in one file:** `/etc/fastpay-blue/https.env`, written with working defaults and a note on each: web address, phone server name, certificate source (Let's Encrypt, your own, temporary), e-mail, Let's Encrypt service (production, staging or another ACME directory), key type, renewal times, phone restart window and longest wait, HSTS.
- **`sudo fastpay-blue https`** applies the file. Options change one thing at a time: `--show`, `--domain`, `--pbx-domain` (`none` removes it), `--letsencrypt`, `--cert/--key`, `--self-signed`, `--staging/--production`, `--acme-server`, `--key-type`, `--hsts`, `--email`.
- Every value is checked first, and nothing changes when a check or the new certificate fails. Examples: an IP address as the domain, a key that doesn't belong to the certificate, a domain not yet pointing here, a placeholder or private name sent to Let's Encrypt. The message says what to correct.
- A new web address updates the phone settings shown to staff (and restarts only the web service, not calls).
- Your own certificate is checked: readable, the key matches, not expired, and the name matches (a warning if not).
- Switching from Let's Encrypt to your own or a temporary certificate stops the renewals, so they can't overwrite it.

**In FastCC:** Admin › System issues raises "The website's certificate needs attention" while the certificate is temporary or ending without renewal, and "has expired" (critical) when it has. Each closes by itself when fixed. The WhatsApp calls check and its help text name the command.

**Fixes**
- `fastpay-blue update` on a server lost the domain when rewriting the nginx settings, and stopped. (Since 8.4.2.)
- After `update`, the server message showed a wrong command.

**Checked:**
- Server install with no domain (placeholder): opened by IP, System issue raised.
- Moving to a real domain with Let's Encrypt (local test server, Pebble), for two names: the certificate was served on 443 and 5061, staff phone settings were updated, and the issue closed.
- Changing the domain and key type: issued again at once.
- Your own certificate, including the wrong key (refused, nothing changed); back to temporary.
- Edits in the file (HSTS off, overnight window); bad values refused.
- A domain that doesn't resolve: refused and the old settings kept.
- Forced renewal: the web switched at once; the phone server waited, then restarted when allowed.
- `update`, and the full test suite.

**Not tested here:** the real Let's Encrypt service, which needs a public domain and server; the first real install will show it.

## 8.7.0 — Professional call recording and analytics (29 Dec 2026)

**Call recording**
- **Stereo:** the customer and FastPay's side (agent, phone menu, AI) are recorded on separate channels, so each voice can be heard, seen and transcribed on its own.
- **"This call may be recorded":** callers hear the notice before the phone menu (on by default; Calls & recordings › Recording settings).
- **Pause for card details:** a button on the agent's phone pauses the recording while a customer reads out a card number or security answer (PCI DSS). The paused part is silent in the recording and marked in the player. A forgotten pause resumes by itself after 3 minutes (1-30, adjustable). Every pause and resume is audited.
- **After each call (within a minute):** compressed to MP3 (about 10 times smaller), encrypted on disk with AES-256-GCM, and fingerprinted with SHA-256. "Check the fingerprint" proves the file hasn't changed since the call.
- **Legal hold:** compliance and administrators can keep a recording past the keep-recordings rule for a complaint, a dispute or an investigation. A reason is required, and placing or lifting a hold is audited.
- **Player:** open any call in Calls & recordings to see:
  - a waveform for each voice, with paused parts shaded;
  - play, back and forward 10 s, and speed from 0.75× to 2×;
  - notes at a moment of the call (coaching, the moment the customer agreed);
  - the transcript, which follows playback, plus download if your role allows it.
- **Transcripts:** each voice is transcribed when a speech service is connected (System settings › Integrations › Speech), and the words said can be searched in Calls & recordings. Without a speech service the call says so.
- The encryption key comes from the platform's secret key, or from CC_RECORDING_KEY if you set one. Keep app.env backed up: without it, encrypted recordings can't be played.

**Analytics (new page, Supervision and reports)**
- **Periods and filters:** today, yesterday, 7 or 30 days, this month, 90 days or any dates, filtered by queue, team and language.
- **Comparison:** every figure is compared with the period before. The arrows say whether a change is good or bad.
- **Overview:**
  - calls offered, service level against target, answered by people, speed of answer, abandon rate, handle time, resolved first time, satisfaction, AI containment and call-backs;
  - calls over time by outcome, and service level and abandon rate over time against the target;
  - when customers call (weekday × hour), how long callers wait before an answer or hanging up, and where calls end up.
- **Queues:** service level against each queue's own target, waits, handle time, and calls per day.
- **People:** calls, handle time, resolved first time, satisfaction, talk time, occupancy (marked above the planning limit), available and break time.
- **Reasons & channels:** why customers call (with the change from the period before), wrap-up codes, and messaging channels (first reply, time to close).
- **Drill down:** select a day, queue or person to open those calls and their recordings.
- **Export:** an Excel workbook of every figure, and a print layout for PDF. Each chart has a table view, and colours are colour-blind safe in light and dark mode.

## 8.6.3 — Check of the core call centre, and what it found (29 Dec 2026)

Checked end to end on the phone server with a simulated carrier: a customer's call through the carrier, the IVR (English, then "agent"), the queue and the agent's browser phone, with two-way audio; an agent's outside call through the carrier; a queue with nobody free; a break pausing the agent in every queue; recordings written for both calls. What was missing or wrong is fixed here.

**Calls & recordings (new page, Supervision and reports).** Recordings were made on the phone server but couldn't be found or played in FastCC. Now:
- Every call keeps its recording and the caller's number. Find calls by date, number, customer, call ID, agent, queue, direction and outcome; play the recording in the page; download it if your role may.
- Who may listen and download is set under Recording settings (supervisors, managers, compliance and administrators listen by default; compliance always can; agents only their own calls, if allowed). Every play and download is in the audit log.
- Keep recordings: the existing "recording retention" setting is now applied. Older recordings are deleted automatically (0 = keep for ever). Set it to your regulator's rule.
- Managers, compliance and administrators see full numbers; others see them shortened.

**Trunk groups.** Outbound calls could only use every carrier that carries a destination, in one order. Now named trunk groups (Phone system › Outbound dialing) share calls three ways: in order (failover), take turns (round robin) or least busy first, still failing over inside the group. Each destination can use a group; "Check a number" shows the group and order.

**Reports.** New "Queues and service level" (offered, answered, abandoned, service level against each queue's target, average and longest wait, handle time) and "Calls by hour of day". The daily report no longer counts outgoing calls and staff test calls as customer calls.

**Fixes.**
- A call the AI couldn't take (no speech service) was counted as "AI, then a person": it now counts as answered by a person.
- The same phone number in two organisations made the second one silently lose its calls: FastCC now refuses it on Phone system › Numbers and reports a clash found in the phone server's set-up under System issues.

## 8.6.2 — New name: FastCC (28 Dec 2026)

**The product is now FastCC, Customer Contact Centre.** "Every Customer. Every Connection. Every Time." Powered by FastPay.
- The sign-in page shows the FastCC panel: headset mark, FastCC, Customer Contact Centre, a white rule, the tagline and "Powered by FastPay", on FastCC navy (#123b70).
- Every page shows the headset mark and FastCC in the side menu; tab titles, emails, report exports and file names say FastCC.
- System settings › Product name and branding has three new lines (Line under the name, Tagline, Powered by) and previews the sign-in panel. Resellers can still set their own name, logo and colours.
- Upgrading: saved branding with the old name moves to FastCC and the navy colour by itself; a reseller's own name and colours are kept.
- Windows: the launchers are now "Install FastCC.bat" and "Start FastCC.bat"; set-up replaces the old desktop shortcut with "FastCC". The service name (fastpay-blue) and install folders don't change, so upgrades work as before.

## 8.6.1 — Problems explained, and Updates for everyone (28 Dec 2026)

**Every problem says what happened and what to do.** When a connected system, a customer's status or a process fails, the person on screen gets a card with: what happened, which system, the likely causes, what to do step by step, who fixes it, and a reference to quote. It works on every page.
- 34 problems are explained: Fastpay Connect (can't reach, sign-in refused, slow, transfer not found), FastPay's customer & KYC system (can't reach, sign-in refused, too slow, unreadable answer), text messages (sign-in, no credit, number can't receive, not sent), AI (no key, rate limit, not answering, budget used up, emergency stop), speech, email server (sign-in, can't reach, message refused), WhatsApp, Telegram, the email inbox, phone carriers (SIP trunk down or registration refused), a silent phone server, refused outside calls, a busy database, customers with expired KYC or a restricted account, and unexpected errors.
- Everyday errors are clearer too: "Your role (agent) can't do this: it needs admin or manager. Ask an administrator if your work needs it." Form mistakes name the field and the limit ("Amount is too large (at most 5000)").
- Unexpected errors never show a bare "Internal Server Error": the person gets a reference, and Admin › System issues has the technical detail for IT.
- When FastPay's customer system is down, the caller check says so on the call, with a reference, and tells the agent to check identity fully.
- Integration tests (System settings › Integrations › Test) now list the likely causes and what to do when a test fails. A test that falls back to FastCC's own records is reported as "Not connected".

**Admin › System issues.** Problems with connected systems are kept as issues: one per problem, with how many times it happened, first and last time, what to do and the technical reason. They close by themselves when the system works again (or press "Mark as fixed"). The control centre shows the count of open issues. No customer data is kept in an issue: phone numbers and email addresses are removed from the technical detail. A catalogue of every explained problem is on the same page.

**Updates (bell in the side menu, every page).** Each person sees what changed for them, with what it means and what to do:
- Connected systems: the people who must act are told when a system stops working, and again when it works.
- Customers: the agent on a call, in a conversation or calling back a customer is told at once when that customer's KYC, account or contact preferences change ("Account restricted: the customer you're helping (C-100231). No transfers or changes are possible. Follow the restricted-account script."). The nightly KYC run sends supervisors and managers a summary. Screening changes go to compliance only (no tipping-off).
- Changes others made: your shift changed; you were added to or removed from a queue; a supervisor paused your calls; a conversation was given to you; a campaign started or paused; a new approved procedure; the AI emergency stop; settings, integrations, phone menu, calling rules and staff changes for supervisors, managers and administrators.
- Tabs: All, Customers, Systems, Changes, Alerts. Important new updates also pop up briefly.
- Workspace and Inbox customer panels show the customer's **Recent changes** (KYC, account, risk, consent, do not call) with what to do.

**Under the hood.** New tables system_issues, customer_events and notice_reads; notices gain category, audience, person, link and details (migration 0015, PostgreSQL row-level security). A health job each minute watches the phone server, the AI emergency stop and the AI budget.

## 8.6.0 (28 December 2026): staff planning, outbound campaigns, AI agent on every channel, agent assist, AI safety limits

**Staff planning** (Supervision and reports › Staff planning; supervisors, managers, administrators)
- **Forecast every 15 minutes:** calls that need a person (answered or abandoned; calls the AI finished alone are left out) from the same weekday of the last 8 weeks, recent weeks weighted more, with each interval's handle time. **Erlang C** gives the agents needed for the service level target (e.g. 80% within 30 s) without passing the highest occupancy; shrinkage gives the people to schedule. Chart of calls, people needed and people scheduled, plus the interval table. Growth % for campaigns and busy days.
- **Schedules:** shift types (start, length, breaks and lunch), a week grid per person (shift, own times, leave, training, day off), **Fill the week from the forecast** (up to five shifts each, where the forecast needs people most), **Copy last week**, and **Place breaks** (moves each break within an hour to where the most people are free). A coverage ribbon shows every 15 minutes green, orange (one short) or red.
- **Adherence:** the schedule against what each person actually did (status changes): adherence %, late starts, early finishes, long and unplanned breaks, absences; and **Right now**, refreshed every 30 s. Agents see their own shift and next break in the Workspace.

**Outbound campaigns** (Supervision and reports › Outbound campaigns)
- Collections, KYC renewals, service follow-ups and marketing; **preview** dialling (agent reads the customer, reason and script, then calls) or **progressive** (the next call starts by itself after wrap-up, one per free agent: no customer ever answers to silence).
- Before a number reaches an agent it passes, in order: **do-not-call list**, **consent** (marketing only with consent given; any campaign stops after consent is withdrawn), **calling hours in the customer's own time zone** (from their country; always 07:00-21:00, never on holidays), **frequency** (calls per week per number, minimum gap) and **attempts**. The reason is kept on every skipped contact.
- Lists from CSV (any extra columns go to the agent and the script, e.g. `{amount_due}`) or, for KYC renewals, straight from customers whose documents expire within N days. Optional text message before calling.
- Outcomes: promise to pay (amount and date), paid, KYC booked, call back at a time, no answer / busy / voicemail (tried again later), wrong number, refused, dispute, **asked not to be called** (on the do-not-call list at once, consent withdrawn). Results per campaign: reached %, promised total, skipped by reason; export to CSV.
- **Do-not-call list and consent register** with who, when and why. A number on the list for everything is also refused for agents' manual calls (emergency calls are never blocked). Supervisors can't start marketing campaigns; managers can.
- Agents work campaigns from a new **Campaigns** tab in the Workspace.

**AI agent on WhatsApp, Telegram, email and text messages**
- When a conversation nobody has picked up gets a message, the AI answers from approved knowledge and, for a customer whose WhatsApp or text number is the one on their account, the approved status of their latest transfer. The first reply says it's an AI and how to reach a person. As soon as staff write, the AI stops in that conversation.
- **Text messages (SMS) are now a conversation channel** in the Inbox and Workspace, in and out (inbound address for the SMS provider shown on the AI page; each tenant has its own).

**AI safety limits** (Administration › AI agent & safety)
- **Emergency stop** for every AI reply on all channels, and an on/off per channel (calls, WhatsApp, Telegram, email, SMS); optionally only outside business hours.
- Always on, checked in code on every reply: never asks for a PIN, password or code; no tipping-off (screening, compliance, investigations); only approved information; never moves money or changes accounts; account details only for the account holder; a person on request, for fraud and for customers in distress.
- Settable: hand over for complaints, legal threats, refunds, account changes; replies per conversation; minimum confidence; replies per hour; a daily AI budget; allowed link sites; banned words. **Try it** shows what the AI would do with a message and whether a reply would pass. **Safety log** of every handover, stopped reply and limit (no customer text stored). The same rules now apply to the AI voice agent.

**Agent assist:** **Suggest a reply** in the Inbox (from approved knowledge and the customer's account, with sources and warnings; the agent edits and sends), **Suggest answers** for the current call in the Workspace, and **Draft the summary** for the wrap-up (fills the note and outcome to check).

**Telnyx preset:** choose the Telnyx SIP region (Middle East, Europe, US, Canada, Australia, Asia) and the host, Telnyx's published signalling addresses and media subnets are filled in, so incoming calls from Telnyx are accepted at once; the note lists what to set in the Telnyx portal.

**Also:** Inbox and Workspace layouts now follow the room the phone sidebar leaves (no squeezed message column); new Admin control centre tiles. Database migration 0014. Tests: 245 passed on PostgreSQL with row-level security, 244 on SQLite.

**Needs from FastPay:** an Anthropic key for real AI (until then the test stand-in, clearly marked, is used), an SMS account for text messages, and the customer & KYC API (8.5).

## 8.5.0 (28 December 2026): caller check before the agent answers, nobody left without an answer, Integrations page

**Caller check (green, amber, red) before the agent answers.** When a call rings, the agent's phone sidebar shows the customer's title and first name ("Mr Abebe"), why they are calling (from the phone menu or the AI, with the transfer reference) and six checks: the number matches one FastPay customer, KYC valid, account active, no screening hold, risk acceptable, caller verified in this call.
- **Green:** every check passed. **Amber:** something to do first (not verified yet, KYC review due, shared number, FastPay's customer system not answering). **Red:** stop — KYC expired or rejected, account blocked or closed, an open sanctions match, critical risk, or the caller failed the identity check. The warning is shown before answering and **Answer stays disabled until the agent ticks "I have read the warning"** (can be switched off). A politically exposed person (PEP) or high risk is amber, not red.
- The full name is shown only after the caller is verified; the date of birth is never shown. Warnings are for staff only: callers are never told about screening (no tipping-off).
- Tested live: a verified customer rang the agent's browser phone green; a customer with rejected KYC and a disabled account rang red with Answer disabled until confirmed.

**Identity check before a person.** Known callers who press 0 for an agent are now asked to prove who they are first: a one-time code sent by text message to their registered number (stops callers who fake a customer's number), or their date of birth. Settings: System settings › Integrations › Caller check rules (off, date of birth, code, code or date of birth). Published phone menus are upgraded automatically at start-up.

**Customer & KYC API.** The caller check asks FastPay's customer system (System settings › Integrations › Customer & KYC check): HTTPS only (TLS 1.2+), OAuth 2.0 client credentials or an API key, optional request signing (HMAC) and mutual TLS, a private CA, field mapping for FastPay's answer, a short in-memory cache. When it is off or doesn't answer, this system's own customer records are used. **FastPay must provide this API**: Fastpay Connect has no customer or KYC endpoint.

**Nobody left without an answer.**
- **Call-backs:** a caller who hangs up after waiting (10 s or more, settable) goes on the call-back list in their turn and gets a text: "Sorry we missed your call. We will call you back within 15 minutes." Agents work the list in the Workspace (Call back, Done, No answer: tried again later, up to 3 attempts). Tested live.
- **Keep my place:** while waiting, callers hear "Press 1 at any time to be called back without losing your place"; pressing 1 puts them on the list and they can hang up.
- **Waiting-line text:** when a caller joins a queue they get a text with their place in line and the expected wait.
- **Supervisor alerts:** a notice when a caller has waited more than 2 minutes, and when call-backs are overdue (repeated every 10 minutes at most).
- "Call-backs due" on the Switchboard, the Wallboard and the Admin control centre; a Call-backs section in the activity report with time to call back and "Customers left without an answer".

**System settings › Integrations.** Every outside connection on one page, each with a status and a **Test** button: Customer & KYC check, Caller check rules, Text messages (Africa's Talking, Twilio, Infobip or any HTTP gateway), Call-backs, Fastpay Connect, AI (Claude key and model) and Speech (Azure or a speech bridge), with links to Phone carriers (SIP), Email (SMTP) and WhatsApp/Telegram. Keys, secrets and certificates are sealed in the database, never sent back to a browser (only "stored" or "not set"), and every change and test is audited. Leave a secret empty to keep it; tick "clear" to remove it. The adapter picks up Fastpay Connect changes within seconds without a restart. Values in app.env still work until the page is saved. New Admin control centre tiles and health checks for all of these. Text message log with masked numbers; one-time codes are never stored.

**System settings › Integrations, one page per connection.** The left menu has an Integrations group with its own page for each: Customer & KYC check, Caller check rules, Text messages (SMS), Call-backs, Fastpay Connect, AI and Speech (a dot shows each one's state). The Integrations overview shows every connection as a tile with its status. Each page has short groups (rare options folded under "Extra security" and "Field names"), choices as clear option cards, on/off switches, the fields that depend on a choice only when they apply (for example Twilio asks for "Account SID" and "Auth token", Africa's Talking for "Username" and "API key"), stored secrets as "Stored · Replace · Remove", a side panel to test the saved settings, and a Save bar that stays on screen and says when there are unsaved changes.

**One look and feel across the whole system.** Every page now uses the same interface:
- **Side menu grouped by purpose** (My work · Supervision and reports · Compliance · Administration), and the sections of the page you are on open underneath it, so you always see where you are. On phones the menu folds behind a Menu button and the page's sections become a row of tabs.
- **The same controls everywhere:** text boxes, drop-downs, buttons, tables, file pickers and focus rings look and behave alike; "… switched on" settings are switches; numbers line up in tables.
- **Save feedback on every settings page:** "Unsaved changes" appears beside Save as soon as something is edited, then "Saved" (or why it was not saved); the browser warns before leaving with unsaved changes.
- Page headings use the menu's group names; the old "AI Remittance Intelligence Platform" title in Admin setup is replaced by the section's name; duplicate links on the activity report removed; the agent's queue tile no longer overlaps; the phone panel starts folded on phones and doesn't open itself there for chat messages.
- Dark mode and reduced motion respected throughout. Checked on all 21 pages at desktop and phone width with no page errors.

**Activity report fixes.** The PDF leaves out the call log (it made a one-day PDF 183 pages; Excel and CSV keep it; tick "Call log in the PDF" to include it). Pause reasons read properly ("Lunch ×2", "No reason given"). Wrap-up codes show their names. Outside calls show the person's name and the carrier's name instead of the username and the phone channel. Agents' own status changes are no longer listed as supervisor actions. A note explains that service level counts calls answered by a person. Staff test calls (from an extension or a listed test number) are left out unless "Include staff test calls" is ticked. Demo calls now have service lines; demo customers have titles.

**Knowledge search in every language.** Questions in Amharic, Tigrinya, Arabic and other scripts now find knowledge articles (before, only a-z and 0-9 counted). Arabic diacritics and letter forms are normalised.

**Upgrade notes.** Database migration 0013 (customer title, call-backs, text message log, test-call flag). The update adds `CC_INTEGRATIONS_DIR` and `FASTPAY_CONFIG_FILE` to app.env and creates the folder (readable by root only). Tests: 233 passed on PostgreSQL with row-level security, 232 on SQLite.

**Not done yet.** Text messages and the code by SMS need an SMS account (off by default: until then the date of birth is used). The AI needs an Anthropic key and speech an Azure key or a bridge; both are entered on the Integrations page. WhatsApp waiting notices come later. The new phone-menu prompts use the generated voice until recordings are uploaded.

## 8.4.8 (24 December 2026): phone sidebar, hold fixed, natural voices

**Hold and resume fixed.** In the browser phone, Resume didn't take the call off hold: the button flipped its own state back, so the second click sent "hold" again and the caller stayed silent. The phone now asks the call itself whether it is on hold. Tested live: no audio on hold, audio back straight after Resume.

**Phone sidebar.** The small floating phone is now a sidebar docked on the right of every page, with everything in one place:
- dial pad (types the number before a call, sends tones during a call) and a Call button
- call controls: Answer, Decline, Mute, Hold / a large orange **Resume call** button, Transfer, Park (choose the slot), Conference, Hang up
- feature buttons: Voicemail, Pick up a ringing call, Parked call, Conference room, your ring groups and the speed dials
- supervisors, managers and administrators: Listen, Whisper and Barge in on an agent's extension
- Do not disturb and Forward all calls (when the manager allows staff self-service), recent calls, microphone and speaker
- the sidebar folds to a slim strip (it remembers), opens by itself when a call rings, and the page and the Appearance button move to make room.

**Natural voices (Piper).** The phone prompts can now be spoken by Piper, an open-source neural voice engine, instead of the robotic espeak-ng voice. `install-asterisk.sh --prompts` (run by every update) installs Piper on the phone server and downloads the voices listed in `infra/asterisk/prompts/voices.json`. Only voices whose licence was checked for commercial use are switched on: English (LJ Speech, public domain) and French (SIWIS, CC BY 4.0). Arabic and Swahili voices are listed but stay off until someone reads their licence; Amharic and Afaan Oromo have no Piper voice yet and keep espeak-ng. Recordings you upload always win. The licence check now fails if a voice without a checked licence is on the server.
- Prompts are also made at 16 kHz, so browser phones (G.722) hear wideband sound instead of telephone-band; the espeak-ng voice is tuned to be less harsh.
- `silence/1` to `silence/10` are generated (they disappeared with the third-party sounds and the IVR logged warnings).

**Also fixed:** saving Do not disturb or forwarding no longer fails for people who chose an interface language.

### Real-time supervision, queues, admin, email and reports (same release)

**Switchboard** (Contact center › Switchboard; supervisors, managers, administrators). Live from the phone system (AMI queue status), or from the platform's records when that isn't reachable:
- every queue: callers waiting with their position and ticking wait, longest wait, calls in progress, agents free, today's calls, answered, abandoned (rate), average wait and service level
- every agent: state (available, on a call, ringing, paused with reason, after-call work, offline), time in state, talk time, idle time, calls and talk today, their queues
- Listen, Whisper (only the agent hears you) and Barge (both hear you) from the supervisor's phone sidebar, each one logged
- add an agent to a queue for now (dynamic) or for good (static); remove with ×
- pause an agent with a reason (Lunch, Break, Paperwork, Training, Meeting, Coaching, Technical problem: editable), resume
- chat with an agent: the agent sees and answers in their phone sidebar; chats are kept, and saved as CSV (one agent or everyone)

**Wallboard** (full screen for the office TV): waiting, longest wait, active calls, available, on calls, paused, calls today, abandonment; a tile per queue (waiting, longest and average wait, calls today, abandon rate, agents available, active calls, service level); a queues table and an agents table. Organisation clock with its GMT offset.

**Queues: every option** (Phone system › Queues › Announcements, music, limits …): join announcement; music on hold per queue (two classes) or ringing instead; announcement on hold and how often; caller position and average wait (and how often); maximum callers; maximum wait; ring strategies ring all, round robin, least calls, random, round robin with memory (and longest idle, in order); wrap-up time; queue priority; VIP customers go first (new VIP list beside the blocklist); failover destination after the longest wait (also for IVR callers if wanted) and straight away when nobody is signed in; caller ID prefix per queue; static and dynamic agents; call recording per queue; service level seconds; whisper to the agent before connecting. Seven new announcement prompts.

**Admin control centre** (Admin & API setup, first tab): system health with links to fix each item (phone server, carriers, numbers, live queue status, email, emergency calling, locked accounts, browser phones), live figures, every setting of the system grouped (people, telephony, supervision, email and messaging, reports, system), latest changes.

**Email server (SMTP)** has its own section in System settings (which now has a section menu): quick setup for Gmail / Google Workspace, Microsoft 365, Yahoo, Zoho, Amazon SES, SendGrid, Mailgun, Brevo, with what each needs (e.g. Gmail app password); From email, From name, SMTP host, port, encryption, username, password (show/hide), pause between each email (seconds), Test connection (signs in without sending) and Send test.

**Call centre activity report** (Reports › Activity report): any period (today, yesterday, 7 or 30 days, this or last month, or dates), queues and agents to include, and sections: summary, queues, agents (calls, talk, first-time resolution, CSAT, pauses with reasons, supervisor chats, spend), hour of day, day by day, the full call log, outside calls and spend, messaging, cases and supervisor actions. Download as Excel (a sheet per section), PDF, CSV or JSON; email it with the files attached; copy a link that opens the same report for supervisors, managers and administrators (14 days); print.

**Everywhere:**
- every Save button on a settings page has a **Cancel** beside it that throws away changes since the last save
- times are labelled **GMT** (e.g. Africa/Addis_Ababa · GMT+03:00), on screen and in exports
- the left-hand section menu now shows all its entries (it was a small scroll box: on Admin only two showed)
- agents can choose a pause reason in the Workspace status menu
- migration 0012: pause reason and time in status on users; supervisor–agent chats (with row-level security)

## 8.4.7 (24 December 2026): tenants, calling policy and spend, emergency calls, exports, languages, licensing

Removes the remaining platform limits in this release: several companies on one installation, outbound calls to any country
under per-tenant/role/department/queue/person rules and budgets, emergency calls that always get through with the caller's
address, branded Excel and PDF exports, languages including right-to-left Arabic, and no third-party prompts or codecs.

**Changed**
- **New name: FastCC** (was FastPay Blue). Every page, email, export, sign-in page and the Windows files (Install / Start / Stop FastCC.bat) use it. Installs still showing the old default name switch at the next start; a name an administrator chose is kept. Command and folder names (`fastpay-blue`) are unchanged so updates keep working.
- **Tenants.** Every table has a tenant; every database query is limited to the signed-in person's tenant (also UPDATE and
  DELETE), writes into another tenant are refused, and nothing is readable before sign-in. PostgreSQL row-level security on
  every tenant table is a second wall (migration 0011). Settings (numbers, carriers, queues, dialing rules, emergency set-up,
  email server, channels, branding, time zone, currency, language, hours, holidays) are per tenant. Files are stored per
  tenant. Jobs and the Telegram reader run once per tenant; each tenant has its own WhatsApp callback (`?tenant=`).
  System settings › Tenants (platform administrator): create a tenant with its first administrator (one-time password), sign-in
  domain (its own branding on the sign-in page), suspend (its people are signed out at once).
- **One phone system, many tenants.** Each tenant's queues, ring groups, contexts, mailboxes, pickup groups and parking lot are
  named apart; phones carry their tenant; staff can only reach their own tenant's extensions, queues, conference rooms,
  listen-in and pick-up. Numbers set the tenant for inbound calls.
- **Calling policy and spend** (Admin & API setup › Calling policy & spend): every outside call is decided by the platform
  before it is dialled (phone system → AGI): destinations or **all countries**, blocked prefixes, allow/block rules per role,
  department, queue and person, limits on the longest call, calls at once and daily/monthly budgets (tenant, role, department,
  queue, person, destination country), rates per prefix in the tenant's currency. The call is cut when its time or budget runs
  out (one-minute warning); at the warning level and when used up, supervisors, managers and administrators get a notice and an
  email; a watchdog cuts live calls that would overrun a budget. If the platform doesn't answer, the call is refused (emergency
  calls excepted). Forwarding and follow-me to outside numbers follow the same rules. Check a call; outside calls with cost.
- **Emergency calling** (Phone system › Emergency calling): locations with dispatchable address, call-back number (the DID
  registered with the carrier) and emergency carriers; which location each person is at. Emergency numbers (112, 911 and each
  location's own, e.g. 991/907/939 in Ethiopia) are matched before anything else, skip every rule, budget and limit, work if the
  platform is down, are sent as the location's own number, carry the call-back number and the civic address as PIDF-LO
  (RFC 6442), and raise an immediate notice and email. **Ready for live carriers?** checklist.
- **Exports**: every report as CSV, branded Excel (logo, colours, headers in the person's language, time zone with UTC offset,
  KPI boxes, filters, frozen header, right-to-left sheets for Arabic) and branded PDF (Noto fonts for Latin, Ethiopic and
  Arabic). New reports: call detail records, cases (tickets) with SLA, outside calls and spend. Scheduled reports can attach
  Excel and/or PDF.
- **SLA countdowns**: live per-second countdowns on Workspace alerts and the SLA calculator, with the deadline in the browser's
  zone, the organisation's zone and UTC.
- **Languages**: English, Arabic (right to left), French, Amharic, Afaan Oromo, Tigrinya, Swahili, Hausa, Yoruba, Igbo, Zulu,
  Wolof. Each person picks their language (My account); the organisation sets the default. Core interface strings ship in all
  languages as **drafts for native review**; System settings › Languages shows coverage and lets you download a language as CSV
  for translators and upload it back. Alert, report, password-reset and missed-call emails in French, Arabic, Swahili and
  Amharic; IVR prompts in French, Arabic and Amharic (drafts).
- **Licensing**: no Asterisk CC BY-SA prompts or opsound hold music any more: every prompt is FastPay Blue's own text spoken by
  espeak-ng on the phone server (studio recordings in the same files are kept), hold music is generated; G.729 is pass-through
  only; no closed-source codecs; phones offer G.722, G.711 a-law/u-law, then Opus. `--license-check` and tests enforce it.
  docs/LICENSING.md lists every component and its licence.
- **Workspace**: supervisors and managers see emergency and budget alerts at once (acknowledge); managers see spend today,
  this month, the hourly burn rate and each budget; the customer panel shows recent payouts.
- Fixed (PostgreSQL): new conversations are written before their first message; internal notes no longer fail (column too short).

**Tested**
- 208 platform tests pass on SQLite and on PostgreSQL 16 as a non-owner account with row-level security (plus a raw-SQL test of
  the database wall). New: every GET endpoint called as each of two tenants never shows the other's data; other tenants' ids
  refused; ORM filter and write guard; per-tenant settings, branding and domain; tenant suspension; calling rules, limits,
  budgets, warning/used-up notices, cut-off; emergency config, dialplan and alert; one phone bundle for two tenants; Excel/PDF
  exports (branding, zone, Amharic/Arabic fonts, right to left, formula injection); licensing rules.
- On the running system (Asterisk 24, stand-in carriers): a +251 call cut exactly when its 0.50 budget ran out (30 s, cost 0.50),
  the next call refused with the reason; 911 from the Addis office went out as 991 on the Ethiopian carrier with the call-back
  number and the civic address in the INVITE (PIDF-LO, Geolocation-Routing: yes), audio both ways, alert at once; a second
  tenant's agent couldn't ring the first tenant's agent, made its own emergency call, and only its own managers were alerted;
  all 309 prompts and the hold music generated; license check clean.

**Known limits**: translations other than English are drafts and cover the core screens (about 6% of all interface text):
use the CSV round trip with native speakers. Voice prompts exist only where espeak-ng has a voice (not Tigrinya, Hausa, Yoruba,
Igbo, Zulu, Wolof) and sound synthetic: record them in a studio for production. IVR voice files are shared by tenants (the
default tenant's flow). No Opus transcoding (no free transcoder is installed): Opus works only end to end. Still not tried with
a live carrier.

## 8.4.6 (24 December 2026): carriers in any country, SLA clock fix, Workspace

Carriers in any country (Ethiopia first) set up from the page, the SLA clock right in every time zone, and one Workspace per role for calls, WhatsApp, Telegram and email.

**Changed**
- **SIP carriers in any country.** Phone system › SIP carriers & trunks takes any number of carriers (up to 500), each with its country, the destinations it carries (e.g. +251; empty = every allowed destination), the number format it wants (+E.164, E.164 without +, national such as 0911234567, or 00 international), an optional technical prefix, host, port, UDP/TCP/TLS, IP or registration sign-in, codec order, most calls at once, in/out, caller ID and signalling IP ranges. Turn on/off, reorder (failover order), remove.
- **Outbound dialing** (new section): home country (how short numbers are read), allowed destination countries with the carriers that take each one in failover order, blocked prefixes (never dialled), and the most outside calls at once (toll-fraud limit). **Check a number** shows which carrier would take it, the digits it would send and that carrier's state, or why it would be refused. Replaces the fixed US/Canada rule.
- **Test call** on each carrier: the phone system dials a number through that carrier only and reports the result in plain words with the SIP answer and cause (e.g. "Answered (SIP 200 OK). Sent as 0911234567", "SIP 404 Not Found; cause 1: unallocated number"). Blocked or not-allowed numbers are refused. **Test connection** (OPTIONS ping, registration state and round-trip time) as before.
- **Incoming numbers from any country**: whatever a carrier sends (0116180000 from an Ethiopian carrier, 251116180000, +251116180000) becomes +E.164, so Numbers, the blocklist and customer matching always work. Numbers gain a **service line** and **language**; service lines appear in call records and reports.
- **Carrier settings move from pbx.env into the database.** On the first sync after updating, the phone server sends its old `CC_TRUNK_*` carriers to the platform once (password sealed), only if no carriers exist yet. Changes reach the phone system within a minute with a reload that keeps calls up; a bad config is rolled back.
- **SLA clock fixed.** Deadlines are worked out on UTC instants in the business calendar's time zone (or the server's zone if none is set), so the browser's zone no longer changes the answer. Overnight shifts (e.g. 22:00–06:00), daylight-saving gaps, weekends and holidays are handled. The Admin & API setup calculator asks the server and shows each deadline in your browser's zone, the business calendar's zone and UTC, with offsets. A stale default zone (Africa/Nairobi) is cleared to the system zone.
- **Workspace** (new home page for agents, supervisors and managers): one page with Voice, WhatsApp, Telegram, Email and All messages, with counts.
  - **Agents**: softphone and dial box, the current call with caller and customer, recent calls, wrap-up with disposition codes, note, resolved, link to a customer and an optional case; customer and transfer lookup; knowledge base; the full Inbox with quick replies.
  - **Supervisors** add **Team**: calls now with Listen / Whisper / Barge in and **Move to** an agent or queue (waiting or ringing calls), agents with status, phone and load per channel (pause/resume), SLA alerts (breached before at-risk) for calls, conversations and cases with reassignment, unassigned counts.
  - **Managers** add **Operations**: calls, answer rate, service level, handle time by service line; messaging per channel (first-reply median and within-target); case SLA; carrier health; queue membership, ring and wait settings, first-reply targets and routing settings.
  - Dispositions and first-reply targets are set by administrators and managers.
- Phone server: Asterisk manager interface (AMI) turned on for one restricted user (`call` permission only, app server address only, port 5038 in the firewall) so supervisors can move calls. The installer creates its password in both env files. Live board rows for calls that ended without a hang-up event are cleared every 2 minutes.
- Database: migration 0010 (calls.service_line). Laptop installs add the column by themselves.

**Tested**
- 15 new tests (193 platform tests pass): number formats in and out, destinations and blocked prefixes, generated dialplan, test call without a phone system, pbx.env import, 500 carriers; SLA over weekends, holidays, daylight saving (both directions), overnight shifts and different server zones; the preview API; Workspace by role, wrap-up and case, SLA alerts and reassignment, Operations figures, moving calls through a stand-in AMI and who may move what.
- On the running system with real Asterisk 24 and two stand-in carriers (one "Ethio Telecom" in national format, one TLS with SRTP): Check a number for +251 and +44; test calls answered through each carrier and refused with SIP 404; an Ethiopian inbound call (0116180000) became +251116180000, took its service line and rang the agent's Workspace (242/242 voice packets); the supervisor listened in; a waiting queue call was moved to an agent (292/292); the agent dialled +251 91 123 4567 from the Workspace and the carrier got 0911234567 (391/391). The SLA calculator gave the same UTC deadlines in browsers set to Tokyo, Los Angeles and Addis Ababa.

**Known limits**: not yet tried with a real Ethio Telecom or other live carrier. Emergency numbers are not routed specially yet: don't open live outbound calling before that is set up. Supervisors' "Move to" works for waiting and ringing calls; an answered call is moved by the agent's own transfer.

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
