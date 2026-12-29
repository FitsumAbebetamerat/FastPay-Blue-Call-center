"""Runtime settings kept in the database and edited by administrators.

Every number here is a STARTING VALUE, not a legal threshold. Compliance must set them for each
jurisdiction the company operates in (the spec: never assume one country's thresholds apply everywhere).
"""
from __future__ import annotations

import copy
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import tenant_of
from .models import TENANT, Setting

DEFAULTS: dict[str, dict] = {
    "sso": {},                 # 8.8 single sign-on (app/sso.py holds the defaults)
    "security_monitor": {},    # 8.8 alert limits (app/secmon.py)
    # 9.0 staff messaging and meetings
    "messaging": {"retention_days": 365, "edit_minutes": 15, "delete_own": True, "max_file_mb": 10, "department_channels": True},
    # 9.1 quality, satisfaction surveys, leave and swaps
    "quality": {"dispute_days": 7, "agents_see_evaluator": True, "sample_per_agent_week": 4, "coaching_below": 80},
    "surveys": {"enabled": False, "after_calls": True, "after_conversations": True, "sms": True, "whatsapp": True, "telegram": True, "email": True,
                "sample_percent": 100, "delay_minutes": 5, "cooldown_days": 7, "expires_hours": 72, "quiet_from": 21, "quiet_to": 8,
                "question": "How satisfied were you with our help today?", "ask_comment": True, "low_score": 2, "low_score_case": True,
                "public_url": "", "app_key_hash": ""},
    "leave": {"annual_days": 20, "notice_days": 3, "max_off_per_team_day": 2,
              "kinds": {"annual": "Annual leave", "sick": "Sick leave", "unpaid": "Unpaid leave", "training": "Training", "other": "Other"}},
    "swaps": {"min_rest_hours": 11, "notice_days": 1, "planner_approval": True},
    # 9.2 data protection: deadlines for customers' requests, how long each kind of data is kept (days; 0 = for ever)
    "privacy": {"response_days": 30, "extension_days": 30, "four_eyes": True, "aml_keep_years": 10,
                "controller": "FastPay", "dpo_contact": "", "exclude_from_access": ["screening", "aml", "fraud", "internal_notes"]},
    "retention": {"call_transcripts": 365, "conversations": 1095, "survey_answers": 730, "sms_log": 365, "closed_cases": 3650,
                  "notices": 180, "meeting_attendance": 365, "quality": 1095, "leave_and_swaps": 1095, "data_requests": 1825, "auth_log": 365},
    # 9.2 complaints and mood
    "complaints": {"repeat_count": 3, "repeat_days": 30, "raise_priority": True, "alert_angry": True},
    "meetings": {"enabled": True, "max_participants": 50, "waiting_room": True, "record_attendance": True, "screen_share": True, "ring_seconds": 45,
                 "default_minutes": 30, "join_early_minutes": 10, "max_minutes": 480},
    # 8.9 CRM: reopening, attachments, how a case is closed
    "crm": {"reopen_days": 14, "attachment_max_mb": 10,
            "attachment_types": ["pdf", "jpg", "jpeg", "png", "gif", "txt", "csv", "docx", "xlsx", "eml", "msg"],
            "resolution_codes": ["Answered on first contact", "Information given", "Refund issued", "Transfer completed", "Account fixed",
                                 "Sent to a third party", "Customer didn't reply", "Duplicate", "Not a FastPay issue", "Other"],
            "document_types": ["Complaint letter", "Bank statement", "Receipt", "Contract", "Correspondence", "Police report", "Other"],
            "channels": ["phone", "whatsapp", "telegram", "email", "sms", "web", "app", "walk_in"],
            "agents_search_by_name": True},
    # Product name, logo and colour (white-label). Shown in every page title, header, sign-in page, emails and exports.
    "trunk_rr": {},                                       # 8.6.3: take-turns position of each trunk group
    "recordings": {"notice": True, "pause_auto_resume_min": 3, "transcribe": True, "encrypt": True, "compress": True, "agents_hear_own": False, "download_roles": ["manager", "admin", "compliance"],
                   "listen_roles": ["supervisor", "manager", "admin", "compliance"]},
    "branding": {"product_name": "FastCC", "short_name": "FastCC", "company_name": "FastPay",
                 "descriptor": "Customer Contact Centre", "tagline": "Every Customer. Every Connection. Every Time.",
                 "powered_by": "Powered by FastPay", "logo_data": "", "primary_color": "#123b70", "accent_color": "#0f766e"},
    # Time zone for everything shown to people (stored times stay UTC). IANA name; daylight saving is automatic.
    # 24-hour clock everywhere. The working calendar (business hours, holidays) follows this zone.
    # SIP trunks (carriers): Phone system page > SIP trunks. Passwords stored encrypted (app/trunks.py), never shown again.
    "trunks": {"list": []},
    # Email (System settings > Email, administrators; app/mailer.py). Secrets are stored encrypted, never shown again.
    "email": {"enabled": False, "host": "", "port": 587, "security": "starttls", "auth": "password", "username": "",
              "from_name": "", "from_address": "", "reply_to": "", "public_url": "",
              "oauth_provider": "microsoft", "oauth_tenant": "", "client_id": "", "token_url": "", "scope": "",
              "send_pause_seconds": 0,   # 8.4.8: pause between each email (mail servers with sending-rate limits)
              "alert_to": [], "features": {"voicemail": True, "missed_calls": True, "reports": True, "alerts": True, "password_reset": True},
              "secrets": {}},
    # Messaging channels (System settings > Messaging channels; app/channels.py). Secrets encrypted, never shown again.
    "channels": {"whatsapp": {"enabled": False, "phone_number_id": "", "business_account_id": "", "display_number": "", "verify_token": "",
                              "templates": [], "secrets": {}},
                 "telegram": {"enabled": False, "bot_username": "", "secrets": {}},
                 # 9.2: chat on FastPay's website (a small script on its pages) and in the mobile app (through the app's own server)
                 "webchat": {"enabled": False, "allowed_origins": [], "title": "Chat with FastPay", "greeting": "Hello! How can we help you today?",
                             "color": "#14213d", "ask_contact": True,
                             "privacy_note": "We keep this chat to help you and to improve our service. Please don't share card numbers, PINs or passwords."},
                 "appchat": {"enabled": False},
                 "email": {"enabled": False, "address": "", "name": "", "imap_host": "", "imap_port": 993, "imap_security": "tls",
                           "auth": "password", "username": "", "folder": "INBOX", "secrets": {}},
                 "general": {"auto_reply": False, "auto_reply_text": "Thank you for contacting FastPay. An agent will answer you shortly.",
                             "quick_replies": [
                                 {"title": "Greeting", "text": "Hello, thank you for contacting FastPay. How can I help you today?"},
                                 {"title": "Transfer reference", "text": "Please send me the transfer reference (it starts with FP) so I can check it for you."},
                                 {"title": "Checking", "text": "Thank you. I'm checking this now; please give me a moment."},
                                 {"title": "Closing", "text": "Is there anything else I can help you with? Thank you for choosing FastPay."}]}},
    # The Workspace (8.4.6): wrap-up codes (a code may open a case of that type), first-response targets per channel, alerts.
    "workspace": {"dispositions": [
        {"code": "resolved", "label": "Resolved"}, {"code": "transfer_status", "label": "Transfer status given"},
        {"code": "callback", "label": "Call back needed"}, {"code": "case_created", "label": "Case opened", "case": "Customer complaints"},
        {"code": "refund", "label": "Refund requested", "case": "Refund requests"}, {"code": "fraud", "label": "Fraud reported", "case": "Fraud investigations"},
        {"code": "kyc", "label": "ID / KYC help"}, {"code": "wrong_number", "label": "Wrong number / silent"}, {"code": "escalated", "label": "Escalated"}],
        "first_response_minutes": {"whatsapp": 5, "telegram": 5, "email": 240}, "case_warning_hours": 4},
    "channels_state": {"telegram_offset": 0},
    # 8.4.7 calling policy (Admin & API setup > Calling policy; app/dialing_policy.py). Rules allow/block prefixes per role,
    # department, queue and person; limits = longest call, calls at once, daily/monthly budget per tenant, role, department,
    # queue, person or destination country. Budgets in the tenant's currency; 0 = no limit.
    # 8.4.7 languages: this tenant's own wording per language ({lang: {English: translation}}), on top of the shipped catalogs.
    "i18n_overrides": {},
    "dial_policy": {"rules": {"role": {}, "department": {}, "queue": {}, "user": {}},
                    "limits": [{"scope": "tenant", "target": "*", "max_call_minutes": 60, "max_concurrent": 0, "daily_budget": 0, "monthly_budget": 0}],
                    "alert_pct": 80, "email_alerts": True},
    # 8.4.7 emergency calling (Phone system > Emergency calling; app/emergency.py): locations with a dispatchable address,
    # call-back number and emergency-capable carriers; which location each person's phone is at.
    "emergency": {"enabled": True, "locations": [], "default_location": "", "people": {}, "record": True},
    # Call rates per minute by prefix (longest match), for spend and budgets. Copy your carriers' price lists here.
    "rates": {"default_per_min": 0.0, "increment_s": 1, "list": []},
    "wa_dial": {"codes": {}},                   # one-use codes for agents' WhatsApp calls (app/channels.py dial_code); not editable   # where the Telegram reader got to; not editable
    "email_templates": {},        # {kind: {"subject", "body"}} only for templates an administrator changed
    "pbx_status": {},             # written by the PBX every minute (trunk registration and reachability); not editable
    "regional": {"timezone": "UTC", "time_format": "24h", "date_format": "YYYY-MM-DD", "currency": "USD", "language": "en"},
    "sla": {
        "priorities": {"P1": {"response_h": 1, "days": 1, "escalate_pct": 50, "clock": "24x7", "escalate_to": "Head of Compliance"},
                       "P2": {"response_h": 4, "days": 3, "escalate_pct": 60, "clock": "business", "escalate_to": "Team Supervisor"},
                       "P3": {"response_h": 8, "days": 5, "escalate_pct": 75, "clock": "business", "escalate_to": "Team Supervisor"},
                       "P4": {"response_h": 24, "days": 10, "escalate_pct": 80, "clock": "business", "escalate_to": "Team Lead"}},
        "calendar": {"timezone": "", "workdays": [1, 1, 1, 1, 1, 0, 0], "start": "08:00", "end": "17:00",
                     "holidays": ["2026-12-12", "2026-12-25", "2026-12-26", "2027-01-01"]},
        "category_priority": {"Sanctions alerts": "P1", "Fraud investigations": "P1", "Regulatory inquiries": "P1", "AML alerts": "P2", "PEP reviews": "P2",
                              "Failed transactions": "P2", "Delayed remittances": "P2", "Enhanced Due Diligence": "P2", "Identity mismatches": "P2",
                              "Refund requests": "P3", "Beneficiary disputes": "P3", "KYC failures": "P3", "Customer complaints": "P3"},
        "category_department": {"Sanctions alerts": "Compliance", "Fraud investigations": "Fraud", "Regulatory inquiries": "Compliance", "AML alerts": "Compliance",
                                "PEP reviews": "Compliance", "Failed transactions": "Operations", "Delayed remittances": "Operations", "Enhanced Due Diligence": "Compliance",
                                "Identity mismatches": "KYC", "Refund requests": "Operations", "Beneficiary disputes": "Operations", "KYC failures": "KYC",
                                "Customer complaints": "Customer Service"},
    },
    "routing": {"ring_seconds": 15, "queue_wait_seconds": 30, "after_hours_ai": True, "max_queue": 25,
                "always_human_intents": ["Report fraud", "Agent request", "Sanctions or legal question", "Complaint escalation"],
                "languages": {"English": "ai", "Amharic": "ai", "Afaan Oromo": "pilot", "Tigrinya": "pilot", "Arabic": "ai", "French": "ai"}},
    "screening": {"review_threshold": 82, "strong_threshold": 93, "rescreen_after_hours": 24,
                  "note": "Scores 0-100. At or above review_threshold a potential match is created for a person to review. Nothing is ever confirmed automatically."},
    "aml": {"large_single_usd": 3000, "structuring_threshold_usd": 3000, "structuring_band_pct": 20, "structuring_window_hours": 48, "structuring_min_count": 3,
            "velocity_days": 7, "velocity_multiple_of_expected": 2.0, "velocity_min_usd": 2000, "new_beneficiary_large_usd": 1500,
            "many_senders_days": 30, "many_senders_min": 4, "high_risk_countries": [], "jurisdiction_overrides": {},
            "note": "Starting values only. Compliance sets real thresholds per sending country in jurisdiction_overrides, e.g. {\"US\": {\"large_single_usd\": 3000}}."},
    "fraud": {"shared_device_min_customers": 3, "anomaly_z": 3.5, "anomaly_min_history": 5, "rapid_beneficiaries_hours": 24, "rapid_beneficiaries_count": 3,
              "reversal_rate_pct": 30, "reversal_min_transfers": 4},
    "risk": {"model_version": "risk-v1",
             "levels": {"Low": 0, "Medium": 25, "High": 50, "Critical": 75},
             "high_risk_countries": [], "medium_risk_countries": [],
             "points": {"sanctions_potential": 40, "sanctions_confirmed": 100, "pep_potential": 15, "pep_confirmed": 30, "country_high": 20, "country_medium": 8,
                        "occupation_high": 10, "kyc_expired": 15, "kyc_pending": 8, "kyc_rejected": 25, "volume_over_expected": 10, "volume_far_over_expected": 20,
                        "open_alert": 5, "open_alert_cap": 20, "new_customer": 5, "adverse_potential": 10, "adverse_confirmed": 30},
             "high_risk_occupations": ["cash-intensive business", "money services", "precious metals dealer", "used car dealer", "real estate agent"],
             "review_days": {"Low": 1095, "Medium": 730, "High": 365, "Critical": 180},
             "note": "Country lists are empty on purpose: load the current FATF and national lists, which change several times a year."},
    "kyc": {"expiry_notice_days": 30, "require_second_approval_for": ["High", "Critical"], "allowed_doc_types": ["passport", "national_id", "driving_licence", "residence_permit",
            "proof_of_address", "business_registration", "other"], "max_upload_mb": 8,
            "vendor_checks": {"face_match": "not_connected", "liveness": "not_connected", "document_authenticity": "not_connected", "government_registry": "not_connected"}},
    "ai": {"provider": "test", "model": "claude-sonnet-5-5", "max_tokens": 1200, "send_personal_data": False, "timeout_seconds": 30,
           "features": {"copilot": True, "call_summary": True, "knowledge_answers": True, "investigation_assistant": True, "str_draft": True, "voice_agent": True, "message_agent": True},
           "note": "provider 'test' is a built-in stand-in that is NOT AI. Set provider to 'anthropic' and CC_ANTHROPIC_API_KEY to use Claude."},
    # FastCC phone system (Phone system page). Turned into Asterisk configuration by app/pbx.py.
    "pbx": {
        "numbers": [{"number": "+18005550100", "name": "Customer line (US/Canada toll-free)", "open": {"type": "ivr"}, "closed": {"type": "ivr"}}],
        "queues": [
            {"name": n, "label": l, "number": "", "strategy": "rrmemory", "ring_seconds": 15, "wrapup_seconds": 20, "max_wait_seconds": 300,
             "announce_position": True, "announce_holdtime": True, "periodic_seconds": 90, "music": "default", "team": "",
             "timeout_destination": {"type": "voicemail", "target": "9000"}}
            for n, l in (("CS-English", "English customers"), ("CS-Amharic", "Amharic customers"), ("CS-Afaan", "Afaan Oromo customers"),
                         ("CS-Tigrinya", "Tigrinya customers"), ("CS-Arabic", "Arabic customers"), ("CS-French", "French customers"))
        ] + [
            {"name": n, "label": l, "number": x, "strategy": "ringall", "ring_seconds": 20, "wrapup_seconds": 0, "max_wait_seconds": 120,
             "announce_position": False, "announce_holdtime": False, "periodic_seconds": 0, "music": "default", "team": "",
             "timeout_destination": {"type": "voicemail", "target": "9000"}}
            for n, l, x in (("SUPERVISORS", "Supervisors", "2001"), ("FRAUD", "Fraud team", "2002"), ("COMPLIANCE", "Compliance", "2003"), ("OPERATIONS", "Operations", "2004"))
        ],
        "queue_members": {},          # {"FRAUD": {"1006": 0}, "CS-Arabic": {"1011": "off"}}: added people, skill level 0 (first) - 9, or "off"
        "ring_groups": [],            # [{"number": "2100", "name": "Finance", "strategy": "ringall", "members": ["1012", "+14155550100"], "ring_seconds": 20, "overflow": {...}, "team": "Finance"}]
        "blocklist": [],              # [{"number": "+12025550199", "note": "abusive caller"}]
        "vip": [],                    # 8.4.8: [{"number": "+251911234567", "name": "Abebe K."}]: move ahead in queues that honour VIPs
        "speed_dials": [],            # [{"code": "*001", "name": "FastPay NOC", "number": "+14155550111"}]
        "features": {"pickup_code": "*8", "intercom_prefix": "*80", "voicemail_code": "*97", "park_prefix": "*7", "park_slots": 20,
                     "park_timeout_seconds": 90, "paging_groups": [], "staff_self_service": False},
        "voicemail_email": {"enabled": False, "delete_after_email": False},
    },
    "telephony": {"test_numbers": [], "provider": "asterisk", "status": "not_connected", "recording_retention_days": 365,
                  # Internal extensions: each staff member is extension_base + their user id; departments ring a queue.
                  "extension_base": 1000,
                  "departments": [{"ext": "2001", "name": "Supervisors", "queue": "SUPERVISORS"}, {"ext": "2002", "name": "Fraud team", "queue": "FRAUD"},
                                  {"ext": "2003", "name": "Compliance", "queue": "COMPLIANCE"}, {"ext": "2004", "name": "Operations", "queue": "OPERATIONS"}],
                  # Outbound calls: North American numbers only (+1). The NANP also covers Caribbean countries, a classic toll-fraud
                  # target, so their area codes are blocked, as are premium-rate 900 numbers.
                  "outbound_countries": ["US", "CA"],
                  "blocked_area_codes": ["242", "246", "264", "268", "284", "345", "441", "473", "649", "658", "664", "721", "758", "767", "784",
                                         "809", "829", "849", "868", "869", "876", "900", "976"],
                  # 8.4.6: destinations by country (Phone system > Outbound dialing; app/dialing.py). Only enabled ones can be called.
                  "home_country": "US",
                  "destinations": [{"prefix": "+1", "name": "United States & Canada", "enabled": True},
                                   {"prefix": "+251", "name": "Ethiopia", "enabled": False}],
                  "blocked_prefixes": ["+1" + a for a in ("242", "246", "264", "268", "284", "345", "441", "473", "649", "658", "664", "721", "758",
                                                          "767", "784", "809", "829", "849", "868", "869", "876", "900", "976")],
                  "max_outbound_calls": 0,
                  "outbound_caller_id": "",
                  "note": "outbound_caller_id must be a FastPay number your SIP carrier lets you present (STIR/SHAKEN). Calls are placed through "
                          "Asterisk ARI when CC_ARI_URL is set; until then the dial pad runs in practice mode and nothing is dialled."},
    "security": {"mfa_required_roles": ["admin", "compliance", "manager"], "idle_minutes": 15, "absolute_hours": 12,
                 "admin_ip_allowlist": [], "password_min_length": 12, "password_expiry_days": 90, "password_history": 5,
                 "lockout_attempts": 5, "lockout_minutes": 15,
                 "note": "admin_ip_allowlist: office/VPN ranges (CIDR) admin accounts may sign in from; empty = anywhere. Keep at least one range "
                         "you are on before saving, or you lock yourself out (fix with: python -m app.manage clear-admin-ip)."},
    "adverse_media": {"provider": "none", "api_url": "", "min_name_score": 88, "rescreen_days": 30, "timeout_seconds": 15,
                      "categories": ["financial_crime", "fraud", "terrorism", "sanctions_evasion", "corruption", "organised_crime", "tax", "regulatory"],
                      "note": "provider 'none' = findings recorded by hand. To connect a provider set provider (its name), api_url and the secret "
                              "CC_ADVERSE_MEDIA_API_KEY; see app/adverse_media.py for the request and answer format."},
    # 8.5: every outside connection, set up on System settings › Integrations (app/integrations.py). Secrets are sealed.
    "integrations": {
        "fastpay_connect": {"base_url": "", "environment": "", "client_id": "", "client_secret": "",
                            "scope": "unified_fastpay_payout_scope", "timeout_seconds": 8},
        "customer_api": {"enabled": False, "base_url": "", "auth": "oauth2", "token_url": "", "client_id": "", "client_secret": "", "scope": "",
                         "api_key_header": "X-API-Key", "api_key": "", "hmac_secret": "", "mtls_cert": "", "mtls_key": "", "ca_pem": "",
                         "lookup_path": "/v1/customers?phone={phone}", "customer_path": "/v1/customers/{id}", "timeout_seconds": 4,
                         "wallet_path": "", "transactions_path": "", "reference_path": "",   # 8.9: read-only wallet and transaction enquiry
                         "cache_seconds": 60, "fallback_local": True,
                         "fields": {"id": "id", "title": "title", "first_name": "firstName", "last_name": "lastName", "full_name": "fullName",
                                    "date_of_birth": "dateOfBirth", "phone": "phone", "language": "preferredLanguage", "kyc_status": "kyc.status",
                                    "kyc_expiry": "kyc.expiryDate", "account_status": "accountStatus", "risk_level": "risk.level",
                                    "sanctions_status": "screening.sanctions", "pep_status": "screening.pep", "segment": "segment"}},
        "sms": {"provider": "off", "sender": "FastPay", "account": "", "api_key": "", "base_url": "", "http_url": "",
                "send": {"queue_notice": True, "callback_notice": True, "otp": True}},
        "ai": {"provider": "test", "model": "claude-sonnet-5-5", "api_key": "", "send_personal_data": False},
        "speech": {"azure_region": "", "azure_key": "", "http_url": "", "http_token": ""},
    },
    # 8.5: caller check before an agent answers, and "no customer left without an answer" (app/caller_check.py, app/callbacks.py)
    "caller_check": {"enabled": True, "verify_before_agent": "dob", "red_requires_confirm": True, "show_title": True,
                     "red_on": ["kyc_rejected", "kyc_expired", "account_disabled", "sanctions", "risk_critical", "verify_failed"],
                     "otp_digits": 6, "otp_minutes": 5},
    "wfm": {"sl_target_pct": 80, "sl_seconds": 30, "max_occupancy_pct": 85, "shrinkage_pct": 30, "weeks_history": 8, "growth_pct": 0,
            "default_aht_seconds": 300, "grace_minutes": 5, "adherence_target_pct": 90},
    "campaigns": {"frequency_cap_per_week": 3, "min_gap_hours": 4, "default_hours": ["08:00", "20:00"], "default_days": [0, 1, 2, 3, 4, 5],
                  "quiet_holidays": True, "record_calls": True},
    "ai_safety": {"enabled": True, "channels": {"voice": True, "whatsapp": False, "telegram": False, "email": False, "sms": False},
                  "when": "always", "max_turns": 8, "min_confidence": 0.6, "max_replies_per_hour": 20, "daily_token_budget": 400000,
                  "disclosure": "You're chatting with FastPay's AI assistant. Type 'agent' at any time to talk to a person.",
                  "handover_text": "I'm passing you to a colleague who can help. Please stay in this chat; they'll reply shortly.",
                  "handover_topics": ["fraud", "complaint", "legal", "vulnerable", "refund", "account_change", "human"],
                  "blocked_words": [], "allow_links": ["fastpay.com"], "verified_only_facts": True, "kill_switch": False},
    "callbacks": {"enabled": True, "abandoned_min_wait_seconds": 10, "keep_place": True, "keep_place_after_seconds": 30,
                  "queue_notice_after_seconds": 0, "due_minutes": 15, "max_attempts": 3, "retry_minutes": 10,
                  "alert_wait_seconds": 120, "alert_every_minutes": 10},
    "speech": {"azure_region": "", "http_url": "", "timeout_seconds": 10,
               "routes": {"English": {"stt": "azure:en-US", "tts": "azure:en-US-JennyNeural"},
                          "Amharic": {"stt": "azure:am-ET", "tts": "azure:am-ET-MekdesNeural"},
                          "Afaan Oromo": {"stt": "http:om", "tts": "recorded"},
                          "Tigrinya": {"stt": "http:ti", "tts": "recorded"},
                          "Arabic": {"stt": "azure:ar-SA", "tts": "azure:ar-SA-ZariyahNeural"},
                          "French": {"stt": "azure:fr-FR", "tts": "azure:fr-FR-DeniseNeural"}},
               "voice_agent": {"max_turns": 12, "min_confidence": 0.5, "silence_ms": 700, "no_speech_seconds": 8, "max_utterance_seconds": 15},
               "note": "Per language: azure:<locale/voice> (secret CC_AZURE_SPEECH_KEY + azure_region), http:<code> (a bridge to any provider, e.g. a local one "
                       "for Afaan Oromo and Tigrinya; secret CC_SPEECH_HTTP_TOKEN), recorded (studio prompts only) or none. See app/speech.py."},
    "id_verification": {"provider": "none", "api_url": "", "public_base_url": "", "face_match_min": 0.8,
                        "checks": ["face_match", "liveness", "document_authenticity"],
                        "note": "Set provider, api_url, public_base_url (https address the vendor calls back) and the secrets CC_IDV_API_KEY and "
                                "CC_IDV_WEBHOOK_SECRET. See app/idv.py for the request and signed-callback format."},
    "reports": {"email": "not_connected"},
    "ivr": {"reference_prefix": "", "verify_with_date_of_birth": True, "live_lookup": True, "lookup_timeout_seconds": 3, "collect_timeout_seconds": 6,
            "max_steps": 40, "audio_root": "fastpay",
            "note": "reference_prefix is added in front of the digits a caller types (e.g. FPA). Ask FastPay which reference customers see."},
}


def _row(db: Session, key: str, tenant: str | None = None) -> Setting | None:
    t = tenant or tenant_of(db, TENANT)
    return db.scalar(select(Setting).where(Setting.key == key, Setting.tenant_id == t).execution_options(all_tenants=tenant is not None))


def get(db: Session, key: str, tenant: str | None = None) -> dict:
    """Settings of the session's tenant (system sessions: the default tenant, unless `tenant` is given)."""
    base = copy.deepcopy(DEFAULTS.get(key, {}))
    row = _row(db, key, tenant)
    if row:
        base.update(row.value)
    return base


def put(db: Session, key: str, value: dict, user: str, tenant: str | None = None) -> dict:
    if key not in DEFAULTS:
        raise KeyError(key)
    row = _row(db, key, tenant)
    merged = {**(row.value if row else {}), **value}
    if row:
        row.value, row.updated_by, row.updated_at = merged, user, datetime.utcnow()
    else:
        db.add(Setting(key=key, value=merged, updated_by=user, tenant_id=tenant or tenant_of(db, TENANT)))
    return get(db, key, tenant) | merged


def for_country(cfg: dict, country: str | None) -> dict:
    """AML settings with the sending country's overrides applied."""
    out = dict(cfg)
    out.update((cfg.get("jurisdiction_overrides") or {}).get(country or "", {}))
    return out
