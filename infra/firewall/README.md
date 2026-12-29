# Firewalls: app server and FastCC (Asterisk)

Every network connection the contact center uses, and who may make it. Anything not in these tables is refused.

## Inbound

| Server | Port | From | What |
|---|---|---|---|
| App | 22/tcp | `ADMIN_CIDRS` only | SSH |
| App | 80, 443/tcp | `STAFF_CIDRS` | Web app (nginx). Staff still need password + two-step sign-in |
| App | 443/tcp | `VENDOR_CIDRS` | Identity-verification vendor sending results (also HMAC-signed) |
| App | 4573/tcp | `PBX_IP` only | FastAGI: the IVR, called by Asterisk |
| App | 9093/tcp | `PBX_IP` only | AI voice agent (AudioSocket audio from Asterisk) |
| App | 443/tcp | `PBX_IP` | FastCC fetching the staff phone list every 5 minutes |
| PBX | 22/tcp | `ADMIN_CIDRS` only | SSH |
| PBX | 5061/tcp (SIP over TLS) | `CARRIER_SIGNALLING` and `AGENT_CIDRS` | Calls from the SIP carriers; agents' phones |
| PBX | 10000-20000/udp (RTP) | `CARRIER_MEDIA` and `AGENT_CIDRS` | Voice, including browser phones (encrypted DTLS-SRTP) |
| PBX | 7881/tcp, 7882/udp (video meetings, 9.0) | `AGENT_CIDRS` | Meeting audio, video and screen sharing (encrypted); ports from `/etc/fastpay-blue/media.env` |
| PBX | 3478/udp+tcp, 5349/tcp, 49160-49999/udp (relay, 9.0) | any | TURN for staff on networks that block direct media; only with short-lived FastCC credentials |
| PBX | 8088/tcp (ARI + phone WebSocket) | `APP_IP` only | Click-to-call, queue pause, live board, and browser phones (through nginx on the app server) |
| PBX | 5060 (plain SIP), 5038 (AMI) | nobody | Closed |

Inside the app server, Docker keeps the database, adapter and platform on internal networks; only nginx (80/443), the IVR (4573) and the AI voice agent (9093), both bound to `CC_AGI_BIND`, are published.

## Outbound (with `EGRESS_STRICT=yes`)

| Server | To | Why |
|---|---|---|
| App | any :443 | Fastpay Connect (`gateway.fastpayet.com`), Claude API, OS and image updates |
| App | `PBX_IP`:8088 | ARI |
| Both | :53, :123 | DNS, time |
| PBX | `CARRIER_SIGNALLING`:5061, `CARRIER_MEDIA` udp | SIP and voice to the carriers |
| PBX | `APP_IP`:4573, 9093 | IVR and AI voice agent |
| Both | `EXTRA_EGRESS_TCP` | e.g. 587 once report e-mail is connected |

Port 443 is open to any address because the services behind it (Fastpay Connect, Claude) don't publish fixed IP lists. To lock HTTPS down to named sites, add an egress proxy (for example Squid with a domain allow-list) and point the adapter at it.

## Install (on each server)

```bash
sudo apt install nftables fail2ban
cd /opt/fastpay-cc/fastpay-callcenter/infra/firewall
cp firewall.conf.example firewall.conf && nano firewall.conf      # ROLE=app or ROLE=pbx, addresses, carrier ranges
sudo ./apply-firewall.sh --check firewall.conf                     # builds and checks the rules, changes nothing
sudo ./apply-firewall.sh firewall.conf                             # applies; open a NEW SSH session and type yes within 60 s, or it rolls back
sudo ./apply-firewall.sh --persist firewall.conf                   # keep after reboot (fastpay-firewall.service, starts after Docker)
sudo cp fail2ban/jail.d-fastpay.conf /etc/fail2ban/jail.d/fastpay.conf && sudo systemctl restart fail2ban
```

Also on the app server: set `CC_AGI_BIND` in `infra/.env` to the app server's private address (not `0.0.0.0`), and narrow the `allow` line for the phone-server paths in `infra/nginx/nginx.conf` to `PBX_IP`.
On the PBX: fill in `[acl-sip]` in `infra/asterisk/pjsip.conf` with the same carrier and agent ranges (a second barrier inside Asterisk), and add `security => security` to Asterisk's `logger.conf` for fail2ban.

Don't enable the stock `nftables.service` on the app server: its default config starts with `flush ruleset`, which deletes Docker's rules.

## SIP scanners

New SIP connections from one address faster than `SIP_FLOOD_PER_MINUTE` (default 30 a minute) put that address in a one-hour block list (`nft list set inet fastpay sip_banned`). fail2ban adds longer, growing bans for failed SIP registrations. Carriers keep one TLS connection open, so they stay well under the limit.

## Tested

The generated rules pass `nft -c` for both roles, with and without outbound limits. They were also loaded into isolated test networks (network namespaces) and checked with real connections:

- PBX: SSH from the admin address only; SIP/TLS from the carrier range only; ARI from the app server only; 5060, 5038 and 4573 closed; an address that flooded SIP was banned for an hour.
- App server, with Docker-style port forwarding: 80/443 from staff ranges only; 4573 from the PBX only; SSH from the admin address only; unpublished ports closed; containers could reach :443 and the PBX's ARI, but not other ports (e.g. 25).

Not yet tested on the real servers: run `--check` and then the guarded apply on a test server first, and keep a console (out-of-band) login handy the first time.
