"""Relational model. Every table carries tenant_id so one install can serve several companies."""
from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy import false as sa_false
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, Tenanted

TENANT = "fastpay"


class Tenant(Base):
    """8.4.7: one company (or brand / business unit) on this installation. Every other table carries its id in tenant_id and
    every query is limited to the signed-in person's tenant (app/db.py). Settings, numbers, carriers, queues, branding, time zone,
    currency, hours, holidays, email server and dialing rules are all per tenant."""
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)        # short slug, e.g. "fastpay"
    name: Mapped[str] = mapped_column(String(120))
    domain: Mapped[str | None] = mapped_column(String(253), unique=True)  # sign-in page host name for this tenant's branding
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class User(Tenanted, Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    username: Mapped[str] = mapped_column(String(80), unique=True)
    full_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20))  # agent | supervisor | manager | compliance | admin
    job_role: Mapped[str | None] = mapped_column(String(30), nullable=True)   # 8.8: a narrower role on top of the base level (app/roles.py)
    sso_subject: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)   # 8.8: who this is at the identity provider
    team: Mapped[str | None] = mapped_column(String(60))
    languages: Mapped[str | None] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default="offline")  # available | on_call | wrap_up | break | offline
    status_reason: Mapped[str | None] = mapped_column(String(40))       # 8.4.8: why paused (Lunch, Paperwork …), shown on the switchboard
    status_since: Mapped[datetime | None] = mapped_column(DateTime)     # 8.4.8: idle time / time in status
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    # Access control (migration 0005)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime)
    password_history: Mapped[list | None] = mapped_column(JSON)  # earlier password hashes, newest first
    mfa_secret: Mapped[str | None] = mapped_column(String(200))  # encrypted with a key derived from CC_SECRET_KEY
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    mfa_last_step: Mapped[int | None] = mapped_column(Integer)  # last accepted code window: a code can't be used twice
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # +1 = every session signed out
    phone_type: Mapped[str] = mapped_column(String(10), default="browser", server_default="browser")  # browser | desk | none
    phone_settings: Mapped[dict | None] = mapped_column(JSON)  # forwarding, do not disturb, follow-me, voicemail (app/pbx.py PERSONAL)
    email: Mapped[str | None] = mapped_column(String(254))  # migration 0008: voicemail, missed calls, password reset


class Customer(Tenanted, Base):
    __tablename__ = "customers"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    full_name: Mapped[str] = mapped_column(String(120))
    title: Mapped[str | None] = mapped_column(String(16))   # 8.5: how agents greet the customer: Mr, Mrs, Ms, Dr, Ato, W/ro …
    relationship_officer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 8.9: the person who looks after this customer
    merged_into: Mapped[str | None] = mapped_column(String(20), nullable=True)            # 8.9: this record was merged into another
    phone: Mapped[str] = mapped_column(String(30))
    country: Mapped[str] = mapped_column(String(2))
    segment: Mapped[str] = mapped_column(String(20), default="retail")
    language: Mapped[str] = mapped_column(String(20), default="English")
    kyc_status: Mapped[str] = mapped_column(String(20))  # verified | pending | review_due | expired | rejected
    kyc_expiry: Mapped[date | None] = mapped_column(Date)
    kyc_submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    risk_level: Mapped[str] = mapped_column(String(10), default="Low")  # Low | Medium | High | Critical
    account_status: Mapped[str] = mapped_column(String(20), default="active")  # active | restricted | disabled | closed
    disabled_reason: Mapped[str | None] = mapped_column(String(30))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_action: Mapped[str | None] = mapped_column(String(160))
    owner_team: Mapped[str | None] = mapped_column(String(40))
    source_system: Mapped[str] = mapped_column(String(40), default="fastpay-wallet")
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    nationality: Mapped[str | None] = mapped_column(String(2))
    occupation: Mapped[str | None] = mapped_column(String(60))
    id_type: Mapped[str | None] = mapped_column(String(20))
    id_number: Mapped[str | None] = mapped_column(String(40), index=True)
    expected_monthly_usd: Mapped[float | None] = mapped_column(Float)
    sanctions_status: Mapped[str] = mapped_column(String(20), default="not_screened")  # not_screened | clear | potential_match | confirmed_match
    pep_status: Mapped[str] = mapped_column(String(20), default="not_screened")
    adverse_media_status: Mapped[str] = mapped_column(String(20), default="not_screened", server_default="not_screened")  # migration 0005
    adverse_media_checked_at: Mapped[datetime | None] = mapped_column(DateTime)  # last provider check (migration 0005)
    last_screened_at: Mapped[datetime | None] = mapped_column(DateTime)
    risk_score: Mapped[float | None] = mapped_column(Float)
    risk_assessed_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_review_due: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    __table_args__ = (Index("ix_customers_account", "tenant_id", "account_status"), Index("ix_customers_kyc", "tenant_id", "kyc_status", "kyc_expiry"))


class Call(Tenanted, Base):
    __tablename__ = "calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    direction: Mapped[str] = mapped_column(String(10), default="inbound")
    language: Mapped[str] = mapped_column(String(20))
    queue: Mapped[str] = mapped_column(String(40))
    is_test: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())  # 8.5: staff test call, left out of reports
    service_line: Mapped[str | None] = mapped_column(String(40))   # 8.4.6: the FastPay number's service line (Phone system > Numbers)
    intent: Mapped[str] = mapped_column(String(40))
    handled_by: Mapped[str] = mapped_column(String(20))  # human | ai | ai_then_human | abandoned
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    wait_s: Mapped[int] = mapped_column(Integer, default=0)
    handle_s: Mapped[int] = mapped_column(Integer, default=0)
    disposition: Mapped[str | None] = mapped_column(String(30))
    first_contact_resolved: Mapped[bool | None] = mapped_column(Boolean)
    csat: Mapped[int | None] = mapped_column(Integer)
    ai_reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    summary: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[str | None] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(80), index=True)  # telephony unique id
    caller: Mapped[str | None] = mapped_column(String(32))                 # 8.6.3: the caller's number (E.164), for finding a call
    recording: Mapped[str | None] = mapped_column(String(160))            # 8.6.3: the call's recording on the phone server (YYYY/MM/DD/<id>.wav)
    recording_purged_at: Mapped[datetime | None] = mapped_column(DateTime)  # deleted by the keep-recordings rule
    __table_args__ = (Index("ix_calls_time", "tenant_id", "started_at"),)


class Case(Tenanted, Base):
    __tablename__ = "cases"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    category: Mapped[str] = mapped_column(String(40))
    priority: Mapped[str] = mapped_column(String(2))
    status: Mapped[str] = mapped_column(String(20))  # 8.9: new | open | assigned | in_progress | pending_customer | pending_third_party | escalated | resolved | closed | reopened
    department: Mapped[str] = mapped_column(String(40))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    transfer_ref: Mapped[str | None] = mapped_column(String(30))
    source_call_id: Mapped[int | None] = mapped_column(ForeignKey("calls.id"))
    opened_at: Mapped[datetime] = mapped_column(DateTime)
    due_at: Mapped[datetime] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 8.9: the full case record
    subject: Mapped[str | None] = mapped_column(String(200))
    channel: Mapped[str | None] = mapped_column(String(20))          # phone | whatsapp | telegram | email | sms | web | app | walk_in
    created_by: Mapped[str | None] = mapped_column(String(80))
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolution: Mapped[str | None] = mapped_column(Text)
    resolution_code: Mapped[str | None] = mapped_column(String(60))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reopened_count: Mapped[int | None] = mapped_column(Integer, default=0)
    __table_args__ = (Index("ix_cases_status", "tenant_id", "status", "due_at"),)


class CustomerContact(Tenanted, Base):
    """8.9: every phone, e-mail, address, wallet and account reference a customer has (Customer 360 › Contact)."""
    __tablename__ = "customer_contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    customer_id: Mapped[str] = mapped_column(String(20), index=True)
    kind: Mapped[str] = mapped_column(String(12))                     # phone | email | address | wallet | account
    value: Mapped[str] = mapped_column(String(300))
    norm: Mapped[str] = mapped_column(String(300), index=True)        # digits for numbers, lower-case for e-mail: what search and duplicates compare
    label: Mapped[str | None] = mapped_column(String(40))             # mobile, work, home, M-Pesa…
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str | None] = mapped_column(String(20))            # agent | import | fastpay | customer
    created_by: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CrmFile(Tenanted, Base):
    """8.9: a case attachment or customer document, encrypted on disk (CC_STORAGE_DIR/crm)."""
    __tablename__ = "crm_files"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    case_id: Mapped[str | None] = mapped_column(String(20), index=True)
    customer_id: Mapped[str | None] = mapped_column(String(20), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="attachment")   # attachment | document
    doc_type: Mapped[str | None] = mapped_column(String(40))             # contract, letter, statement, complaint, other
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(100))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(String(300))
    uploaded_by: Mapped[str] = mapped_column(String(80))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class CustomerMerge(Tenanted, Base):
    """8.9: one customer record merged into another, with everything moved, so it can be undone."""
    __tablename__ = "customer_merges"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    survivor_id: Mapped[str] = mapped_column(String(20), index=True)
    merged_id: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str] = mapped_column(String(300))
    moved: Mapped[dict] = mapped_column(JSON)                         # {table: [row ids]}
    by: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime)
    undone_by: Mapped[str | None] = mapped_column(String(80))


class Extension(Tenanted, Base):
    """8.10: one internal number and how it may be used. Staff extensions keep their number (base + user id); other kinds
    (department, reception, conference room, virtual, temporary) get their own. Every change is versioned."""
    __tablename__ = "extensions"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    number: Mapped[str] = mapped_column(String(10), unique=True, index=True)
    category: Mapped[str] = mapped_column(String(20))   # employee | agent | supervisor | management | department | reception | conference_room | virtual | temporary
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    name: Mapped[str] = mapped_column(String(80))
    department: Mapped[str | None] = mapped_column(String(60))
    designation: Mapped[str | None] = mapped_column(String(60))
    location: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(12), default="active")   # active | disabled
    valid_until: Mapped[datetime | None] = mapped_column(DateTime)       # temporary extensions switch off by themselves
    services: Mapped[dict] = mapped_column(JSON, default=dict)
    limits: Mapped[dict] = mapped_column(JSON, default=dict)
    params: Mapped[dict] = mapped_column(JSON, default=dict)             # extra phone-system parameters (allowed list)
    targets: Mapped[list] = mapped_column(JSON, default=list)            # department/reception: who rings; virtual: where it goes
    cred_version: Mapped[int] = mapped_column(Integer, default=0)        # raised to revoke the phone password
    version: Mapped[int] = mapped_column(Integer, default=1)
    notes: Mapped[str | None] = mapped_column(String(300))
    updated_by: Mapped[str | None] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ExtensionVersion(Tenanted, Base):
    __tablename__ = "extension_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    extension_id: Mapped[int] = mapped_column(Integer, index=True)
    version: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(String(200))
    by: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ExtensionTemplate(Tenanted, Base):
    __tablename__ = "extension_templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    name: Mapped[str] = mapped_column(String(60))
    category: Mapped[str | None] = mapped_column(String(20))
    services: Mapped[dict] = mapped_column(JSON, default=dict)
    limits: Mapped[dict] = mapped_column(JSON, default=dict)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    by: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PhoneDevice(Tenanted, Base):
    """8.10: a browser or phone that signed in to an extension; can need approval and can be revoked."""
    __tablename__ = "phone_devices"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    extension: Mapped[str] = mapped_column(String(10), index=True)
    device_key: Mapped[str] = mapped_column(String(64), index=True)       # browser: random id kept in a cookie; desk: user agent + address
    kind: Mapped[str] = mapped_column(String(12))                         # browser | desk
    label: Mapped[str | None] = mapped_column(String(120))
    first_ip: Mapped[str | None] = mapped_column(String(45))
    last_ip: Mapped[str | None] = mapped_column(String(45))
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status: Mapped[str] = mapped_column(String(12), default="approved")   # pending | approved | revoked
    decided_by: Mapped[str | None] = mapped_column(String(80))


class MsgChannel(Tenanted, Base):
    """9.0: a staff conversation: two people (direct), a group, or a department channel (everyone in the team)."""
    __tablename__ = "msg_channels"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    kind: Mapped[str] = mapped_column(String(12))                  # direct | group | department
    name: Mapped[str | None] = mapped_column(String(80))
    department: Mapped[str | None] = mapped_column(String(60), index=True)
    direct_key: Mapped[str | None] = mapped_column(String(40), index=True)   # "12:31": one direct conversation per pair
    created_by: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)


class MsgMember(Tenanted, Base):
    __tablename__ = "msg_members"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    channel_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(10), default="member")   # owner | member
    last_read_id: Mapped[int] = mapped_column(Integer, default=0)
    last_delivered_id: Mapped[int] = mapped_column(Integer, default=0)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Message(Tenanted, Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    channel_id: Mapped[int] = mapped_column(Integer, index=True)
    sender_id: Mapped[int] = mapped_column(Integer, index=True)
    body: Mapped[str] = mapped_column(Text, default="")
    file_id: Mapped[str | None] = mapped_column(String(32))
    reply_to: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_by: Mapped[str | None] = mapped_column(String(80))


class Meeting(Tenanted, Base):
    """9.0: a video call between two people, or a meeting (scheduled or right away). Media goes through the video server
    (LiveKit) on this machine; FastCC decides who may join, and when (waiting room)."""
    __tablename__ = "meetings"
    id: Mapped[str] = mapped_column(String(24), primary_key=True)          # random, also the link: /meet/<id>
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    kind: Mapped[str] = mapped_column(String(10))                          # call | meeting
    title: Mapped[str] = mapped_column(String(120))
    host_id: Mapped[int] = mapped_column(Integer, index=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    minutes: Mapped[int] = mapped_column(Integer, default=30)
    waiting_room: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(12), default="scheduled")   # scheduled | live | ended | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    agenda: Mapped[str | None] = mapped_column(Text)


class MeetingParticipant(Tenanted, Base):
    __tablename__ = "meeting_participants"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    meeting_id: Mapped[str] = mapped_column(String(24), index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(10), default="attendee")      # host | moderator | attendee
    state: Mapped[str] = mapped_column(String(10), default="invited")      # invited | ringing | waiting | admitted | denied | declined | removed
    asked_at: Mapped[datetime | None] = mapped_column(DateTime)            # rang, or knocked in the waiting room
    joined_at: Mapped[datetime | None] = mapped_column(DateTime)
    left_at: Mapped[datetime | None] = mapped_column(DateTime)
    seconds: Mapped[int] = mapped_column(Integer, default=0)               # time in the meeting (all joins)
    joins: Mapped[int] = mapped_column(Integer, default=0)


# ------------------------------------------------------------------ 9.1: quality, satisfaction surveys, leave and shift swaps
class QaForm(Tenanted, Base):
    """An evaluation form: sections with weights, each with questions (yes/no or a scale, optionally critical).
    A form that has been used is never changed: editing saves a new version (family = the first version's id)."""
    __tablename__ = "qa_forms"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    family: Mapped[int | None] = mapped_column(Integer, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(String(300))
    sections: Mapped[list] = mapped_column(JSON, default=list)
    pass_mark: Mapped[int] = mapped_column(Integer, default=80)
    channel: Mapped[str] = mapped_column(String(12), default="any")     # call | message | any
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class QaEvaluation(Tenanted, Base):
    __tablename__ = "qa_evaluations"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    form_id: Mapped[int] = mapped_column(Integer, index=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)
    evaluator_id: Mapped[int] = mapped_column(Integer, index=True)
    call_id: Mapped[int | None] = mapped_column(Integer, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(32), index=True)
    answers: Mapped[dict] = mapped_column(JSON, default=dict)            # {question id: {"value": 1|0|n|"na", "note": "..."}}
    section_scores: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[float | None] = mapped_column(Float)
    passed: Mapped[bool | None] = mapped_column(Boolean)
    critical_failed: Mapped[bool] = mapped_column(Boolean, default=False)
    comments: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(14), default="draft", index=True)  # draft | submitted | acknowledged | disputed | final
    agent_comment: Mapped[str | None] = mapped_column(Text)
    dispute_reason: Mapped[str | None] = mapped_column(Text)
    dispute_outcome: Mapped[str | None] = mapped_column(Text)
    history: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(80))


class QaCoaching(Tenanted, Base):
    __tablename__ = "qa_coaching"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)
    coach_id: Mapped[int] = mapped_column(Integer)
    evaluation_id: Mapped[int | None] = mapped_column(Integer, index=True)
    topic: Mapped[str] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)
    actions: Mapped[str | None] = mapped_column(Text)
    due_day: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="planned")   # planned | done | cancelled
    outcome: Mapped[str | None] = mapped_column(Text)
    agent_ack_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)


class SurveyInvite(Tenanted, Base):
    """A satisfaction survey sent after a call or a conversation (SMS, WhatsApp, Telegram, e-mail, web link) or from the app.
    The id is the secret in the link; numbers and addresses are stored masked."""
    __tablename__ = "survey_invites"
    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    channel: Mapped[str] = mapped_column(String(10), index=True)          # sms | whatsapp | telegram | email | web | app
    source: Mapped[str] = mapped_column(String(12))                       # call | conversation | app
    call_id: Mapped[int | None] = mapped_column(Integer, index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(32), index=True)
    contact_key: Mapped[str | None] = mapped_column(String(64), index=True)   # hash of the number/address (replies, cool-down)
    to_masked: Mapped[str | None] = mapped_column(String(40))
    customer_id: Mapped[str | None] = mapped_column(String(20), index=True)
    agent_id: Mapped[int | None] = mapped_column(Integer, index=True)
    status: Mapped[str] = mapped_column(String(10), default="sent", index=True)   # sent | failed | answered | expired
    error: Mapped[str | None] = mapped_column(String(200))
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    rating: Mapped[int | None] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime)
    answered_via: Mapped[str | None] = mapped_column(String(10))
    followup_case_id: Mapped[str | None] = mapped_column(String(20))


class LeaveRequest(Tenanted, Base):
    __tablename__ = "leave_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(12))                          # annual | sick | unpaid | training | other
    start_day: Mapped[date] = mapped_column(Date, index=True)
    end_day: Mapped[date] = mapped_column(Date)
    days: Mapped[float] = mapped_column(Float, default=0)
    reason: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)   # pending | approved | rejected | cancelled
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(String(300))
    replaced: Mapped[list] = mapped_column(JSON, default=list)            # the shifts it replaced, put back if cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ShiftSwap(Tenanted, Base):
    """Two people exchange shifts (or one gives a shift away): the colleague agrees, then a planner approves."""
    __tablename__ = "shift_swaps"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    requester_id: Mapped[int] = mapped_column(Integer, index=True)
    peer_id: Mapped[int] = mapped_column(Integer, index=True)
    requester_day: Mapped[date] = mapped_column(Date)
    peer_day: Mapped[date | None] = mapped_column(Date)                   # empty: the shift is given away
    note: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(14), default="asked", index=True)   # asked | peer_declined | waiting | approved | rejected | cancelled
    peer_answered_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# ------------------------------------------------------------------ 9.2: data protection: requests from customers and legal holds
class DataRequest(Tenanted, Base):
    """A customer's request about their personal data (access, correction, deletion, objection, a copy to take elsewhere),
    handled within the legal deadline. Personal Data Protection Proclamation No. 1321/2024 (Ethiopia)."""
    __tablename__ = "data_requests"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)          # DSR-XXXXXX
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(20), index=True)
    kind: Mapped[str] = mapped_column(String(12))                          # access | correction | deletion | objection | portability
    channel: Mapped[str] = mapped_column(String(12), default="phone")      # how it arrived
    requester: Mapped[str | None] = mapped_column(String(120))             # name as given (before the customer is identified)
    details: Mapped[str | None] = mapped_column(Text)
    corrections: Mapped[dict | None] = mapped_column(JSON)                 # {field: new value}
    status: Mapped[str] = mapped_column(String(20), default="received", index=True)   # received | verified | in_progress | waiting_approval | completed | refused
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    verified_by: Mapped[str | None] = mapped_column(String(80))
    verified_how: Mapped[str | None] = mapped_column(String(200))
    assignee: Mapped[str | None] = mapped_column(String(80))
    prepared_by: Mapped[str | None] = mapped_column(String(80))            # four eyes: who prepared it, a second person approves
    outcome: Mapped[str | None] = mapped_column(Text)
    refusal_reason: Mapped[str | None] = mapped_column(Text)
    export_file: Mapped[str | None] = mapped_column(String(32))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_by: Mapped[str | None] = mapped_column(String(80))
    history: Mapped[list] = mapped_column(JSON, default=list)


class LegalHold(Tenanted, Base):
    """Keep everything about a customer, case, conversation or call, whatever the retention rules say, until released."""
    __tablename__ = "legal_holds"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    scope: Mapped[str] = mapped_column(String(14))                         # customer | case | conversation | call
    ref: Mapped[str] = mapped_column(String(40), index=True)
    reason: Mapped[str] = mapped_column(String(300))
    by: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)
    released_by: Mapped[str | None] = mapped_column(String(80))


class TransferSnapshot(Tenanted, Base):
    """Last known Fastpay Connect status of transfers the contact center has looked at or watches."""
    __tablename__ = "transfer_snapshots"
    ref: Mapped[str] = mapped_column(String(30), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    origin_country: Mapped[str] = mapped_column(String(2))
    payout_channel: Mapped[str] = mapped_column(String(20))  # BANK | MOBILE_MONEY
    provider: Mapped[str] = mapped_column(String(40))
    amount_usd: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(20))  # Fastpay Connect status
    last_checked_at: Mapped[datetime] = mapped_column(DateTime)
    beneficiary_ref: Mapped[str | None] = mapped_column(String(40), index=True)  # wallet MSISDN or bank account
    beneficiary_name: Mapped[str | None] = mapped_column(String(120))
    device_id: Mapped[str | None] = mapped_column(String(60), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45))


class ServiceRequest(Tenanted, Base):
    """Refund / reversal / cancel / hold requests that need a second person to approve."""
    __tablename__ = "service_requests"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    type: Mapped[str] = mapped_column(String(20))
    transfer_ref: Mapped[str] = mapped_column(String(30))
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"))
    amount_usd: Mapped[float] = mapped_column(Float, default=0)
    reason: Mapped[str] = mapped_column(String(200))
    requested_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    requested_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | approved | rejected
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(String(200))


class AuditLog(Tenanted, Base):
    """Append-only. The app never updates or deletes rows; in Postgres the app role has INSERT/SELECT only (see infra)."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    username: Mapped[str] = mapped_column(String(80))
    role: Mapped[str] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str | None] = mapped_column(String(80))
    detail: Mapped[str | None] = mapped_column(Text)
    ip: Mapped[str | None] = mapped_column(String(45))


class Setting(Tenanted, Base):
    """Runtime configuration edited by administrators (thresholds, weights, AI provider...)."""
    __tablename__ = "settings"
    tenant_id: Mapped[str] = mapped_column(String(40), primary_key=True, default=TENANT)   # 8.4.7: one row per tenant and key
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated_by: Mapped[str | None] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CaseNote(Tenanted, Base):
    __tablename__ = "case_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    author: Mapped[str] = mapped_column(String(80))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    kind: Mapped[str] = mapped_column(String(20), default="note")  # note | status | escalation | ai_draft | decision
    text: Mapped[str] = mapped_column(Text)


class WatchlistEntry(Tenanted, Base):
    __tablename__ = "watchlist_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    source: Mapped[str] = mapped_column(String(30), index=True)  # UN | INTERNAL | PEP_INTERNAL | provider name
    list_type: Mapped[str] = mapped_column(String(20))  # sanctions | pep | internal
    entity_type: Mapped[str] = mapped_column(String(20), default="individual")
    reference: Mapped[str] = mapped_column(String(60))
    name: Mapped[str] = mapped_column(String(200))
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    date_of_birth: Mapped[str | None] = mapped_column(String(20))  # full date or year
    nationality: Mapped[str | None] = mapped_column(String(60))
    id_numbers: Mapped[list] = mapped_column(JSON, default=list)
    listed_on: Mapped[str | None] = mapped_column(String(20))
    remarks: Mapped[str | None] = mapped_column(Text)
    list_version: Mapped[str | None] = mapped_column(String(40))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    __table_args__ = (Index("ix_watchlist_ref", "source", "reference", unique=True),)


class ScreeningHit(Tenanted, Base):
    __tablename__ = "screening_hits"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("watchlist_entries.id"))
    list_type: Mapped[str] = mapped_column(String(20))
    score: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict] = mapped_column(JSON)  # what matched and why
    status: Mapped[str] = mapped_column(String(20), default="pending_review")  # pending_review | false_positive | confirmed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    reviewed_by: Mapped[str | None] = mapped_column(String(80))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_note: Mapped[str | None] = mapped_column(Text)
    second_reviewer: Mapped[str | None] = mapped_column(String(80))  # confirmation needs two people
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"))


class AdverseMediaFinding(Tenanted, Base):
    """A news article, court record or regulator notice about a customer (migration 0005). A person decides every outcome."""
    __tablename__ = "adverse_media_findings"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    source: Mapped[str] = mapped_column(String(40))  # manual | provider name
    ref: Mapped[str] = mapped_column(String(300))  # provider id or URL: the same article is never raised twice
    headline: Mapped[str] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(500))
    publisher: Mapped[str | None] = mapped_column(String(120))
    published_on: Mapped[date | None] = mapped_column(Date)
    category: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(10))
    summary: Mapped[str | None] = mapped_column(Text)
    subject_name: Mapped[str | None] = mapped_column(String(160))
    name_score: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(20), default="pending_review")  # pending_review | confirm_pending | confirmed | false_positive
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    reviewed_by: Mapped[str | None] = mapped_column(String(80))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_note: Mapped[str | None] = mapped_column(Text)
    second_reviewer: Mapped[str | None] = mapped_column(String(80))
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"))
    __table_args__ = (Index("ix_adverse_media_ref", "customer_id", "ref", unique=True),)


class Alert(Tenanted, Base):
    """AML monitoring and fraud alerts. A person decides every outcome."""
    __tablename__ = "alerts"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    kind: Mapped[str] = mapped_column(String(10))  # aml | fraud
    rule: Mapped[str] = mapped_column(String(40))
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"), index=True)
    transfer_refs: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[float] = mapped_column(Float)
    severity: Mapped[str] = mapped_column(String(10))  # low | medium | high | critical
    summary: Mapped[str] = mapped_column(String(300))
    evidence: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | investigating | escalated | closed_no_action | closed_reported | false_positive
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    closed_by: Mapped[str | None] = mapped_column(String(80))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    dedupe_key: Mapped[str] = mapped_column(String(120), unique=True)


class RiskAssessment(Tenanted, Base):
    __tablename__ = "risk_assessments"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    score: Mapped[float] = mapped_column(Float)
    level: Mapped[str] = mapped_column(String(10))
    factors: Mapped[list] = mapped_column(JSON)  # [{factor, points, evidence}]
    model_version: Mapped[str] = mapped_column(String(20))
    trigger: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    override_level: Mapped[str | None] = mapped_column(String(10))
    override_by: Mapped[str | None] = mapped_column(String(80))
    override_reason: Mapped[str | None] = mapped_column(Text)


class KycDocument(Tenanted, Base):
    __tablename__ = "kyc_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    doc_type: Mapped[str] = mapped_column(String(30))  # passport | national_id | driving_licence | residence_permit | proof_of_address | business_registration | other
    doc_number: Mapped[str | None] = mapped_column(String(40), index=True)
    issuing_country: Mapped[str | None] = mapped_column(String(3))
    expiry_date: Mapped[date | None] = mapped_column(Date)
    file_name: Mapped[str | None] = mapped_column(String(200))
    storage_key: Mapped[str | None] = mapped_column(String(200))
    sha256: Mapped[str | None] = mapped_column(String(64))
    extracted: Mapped[dict] = mapped_column(JSON, default=dict)
    checks: Mapped[list] = mapped_column(JSON, default=list)  # [{check, result: pass|fail|warn|not_connected, detail}]
    status: Mapped[str] = mapped_column(String(20), default="uploaded")  # uploaded | checked | accepted | rejected
    uploaded_by: Mapped[str] = mapped_column(String(80))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class IdvSession(Tenanted, Base):
    """One identity-verification request to the vendor (migration 0005)."""
    __tablename__ = "idv_sessions"
    id: Mapped[str] = mapped_column(String(30), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("kyc_documents.id"))
    provider: Mapped[str] = mapped_column(String(40))
    vendor_ref: Mapped[str | None] = mapped_column(String(120))
    link: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20))  # link_ready | completed | failed
    results: Mapped[dict | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"))


class VoiceSession(Tenanted, Base):
    """One call (or test conversation) handled by the AI voice agent (migration 0005)."""
    __tablename__ = "voice_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # the AudioSocket UUID Asterisk sends
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    ivr_session_id: Mapped[str | None] = mapped_column(String(40))
    call_external_id: Mapped[str | None] = mapped_column(String(80))
    language: Mapped[str] = mapped_column(String(20))
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    intent: Mapped[str | None] = mapped_column(String(60))
    state: Mapped[dict] = mapped_column(JSON, default=dict)  # verified, attempts, counters
    transcript: Mapped[list] = mapped_column(JSON, default=list)  # [{who: caller|agent|system, text, t}]
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | handover | ended
    outcome: Mapped[str | None] = mapped_column(String(30))  # resolved | to_person | callback | hung_up | not_available
    handover_reason: Mapped[str | None] = mapped_column(String(200))
    queue: Mapped[str | None] = mapped_column(String(40))
    priority: Mapped[int] = mapped_column(Integer, default=1)
    test: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str | None] = mapped_column(String(80))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)


class KycReview(Tenanted, Base):
    __tablename__ = "kyc_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("customers.id"), index=True)
    review_type: Mapped[str] = mapped_column(String(20))  # initial | periodic | edd | document_expiry
    status: Mapped[str] = mapped_column(String(30), default="open")  # open | awaiting_second_approval | approved | rejected
    due_date: Mapped[date | None] = mapped_column(Date)
    checklist: Mapped[list] = mapped_column(JSON, default=list)  # [{item, done, by, at}]
    first_decision: Mapped[str | None] = mapped_column(String(20))
    first_by: Mapped[str | None] = mapped_column(String(80))
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class KnowledgeDoc(Tenanted, Base):
    __tablename__ = "knowledge_docs"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    doc_key: Mapped[str] = mapped_column(String(60), index=True)  # stable id across versions
    version: Mapped[int] = mapped_column(Integer, default=1)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(40))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | approved | retired
    audience: Mapped[str] = mapped_column(String(20), default="all")  # all | staff | compliance
    expires_on: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    approved_by: Mapped[str | None] = mapped_column(String(80))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)


class KnowledgeChunk(Tenanted, Base):
    __tablename__ = "knowledge_chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    doc_id: Mapped[int] = mapped_column(ForeignKey("knowledge_docs.id"), index=True)
    idx: Mapped[int] = mapped_column(Integer)
    heading: Mapped[str | None] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text)


class AiCallLog(Tenanted, Base):
    """Every AI request: who, why, which model and prompt version, cost drivers, outcome. No raw personal data is stored here."""
    __tablename__ = "ai_call_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    username: Mapped[str] = mapped_column(String(80))
    purpose: Mapped[str] = mapped_column(String(40))
    provider: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(60))
    prompt_version: Mapped[str] = mapped_column(String(30))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20))  # ok | error | refused | fallback
    detail: Mapped[str | None] = mapped_column(String(300))
    human_feedback: Mapped[str | None] = mapped_column(String(20))  # accepted | edited | rejected


class ReportSchedule(Tenanted, Base):
    __tablename__ = "report_schedules"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    report_id: Mapped[str] = mapped_column(String(40))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    frequency: Mapped[str] = mapped_column(String(10))  # daily | weekly | monthly
    hour_local: Mapped[int] = mapped_column(Integer, default=7)
    weekday: Mapped[int | None] = mapped_column(Integer)  # 0=Mon for weekly
    recipients: Mapped[str] = mapped_column(String(400))
    owner: Mapped[str] = mapped_column(String(80))
    owner_role: Mapped[str] = mapped_column(String(20))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime)


class ReportRun(Tenanted, Base):
    __tablename__ = "report_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    schedule_id: Mapped[int | None] = mapped_column(ForeignKey("report_schedules.id"))
    report_id: Mapped[str] = mapped_column(String(40))
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    rows: Mapped[int] = mapped_column(Integer)
    csv: Mapped[str] = mapped_column(Text)
    delivery: Mapped[str] = mapped_column(String(120))  # e.g. "stored; email not connected"


class IvrFlow(Tenanted, Base):
    """A versioned IVR call flow. Only one version is published at a time; publishing needs a second person."""
    __tablename__ = "ivr_flows"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    name: Mapped[str] = mapped_column(String(80), default="Main line")
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | published | retired
    definition: Mapped[dict] = mapped_column(JSON)
    edited_by: Mapped[str] = mapped_column(String(80))
    edited_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    published_by: Mapped[str | None] = mapped_column(String(80))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    change_note: Mapped[str | None] = mapped_column(String(300))


class IvrSession(Tenanted, Base):
    __tablename__ = "ivr_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    flow_id: Mapped[int] = mapped_column(ForeignKey("ivr_flows.id"))
    call_external_id: Mapped[str | None] = mapped_column(String(80), index=True)
    caller: Mapped[str | None] = mapped_column(String(30))
    customer_id: Mapped[str | None] = mapped_column(ForeignKey("customers.id"))
    language: Mapped[str] = mapped_column(String(20), default="English")
    node: Mapped[str] = mapped_column(String(60))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    path: Mapped[list] = mapped_column(JSON, default=list)  # [{t, node, input, next}]
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | transferred | ended
    outcome: Mapped[str | None] = mapped_column(String(30))  # self_served | to_agent | to_ai | callback | hung_up | abandoned
    intent: Mapped[str | None] = mapped_column(String(60))
    test: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)


class LiveCall(Tenanted, Base):
    """Calls in progress on FastCC, kept up to date by the dialplan's call events (FastAGI). Removed at hang-up."""
    __tablename__ = "live_calls"
    uniqueid: Mapped[str] = mapped_column(String(80), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT)
    direction: Mapped[str] = mapped_column(String(10), default="inbound")  # inbound | outbound
    state: Mapped[str] = mapped_column(String(12), default="ivr")  # ivr | waiting | ai | talking | dialing
    caller: Mapped[str | None] = mapped_column(String(30))  # customer's number (inbound) or the number dialled (outbound)
    queue: Mapped[str | None] = mapped_column(String(40))
    language: Mapped[str | None] = mapped_column(String(20))
    intent: Mapped[str | None] = mapped_column(String(60))
    priority: Mapped[int] = mapped_column(Integer, default=1)
    customer_id: Mapped[str | None] = mapped_column(String(20))
    ivr_session: Mapped[str | None] = mapped_column(String(40))
    agent_ext: Mapped[str | None] = mapped_column(String(10), index=True)
    agent_id: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class EmailOutbox(Tenanted, Base):
    """Every email the platform sends (app/mailer.py): queued, sent by the jobs service, retried with back-off. Migration 0008."""
    __tablename__ = "email_outbox"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(20))           # test | voicemail | missed_call | alert | report | password_reset | password_changed
    to_addr: Mapped[str] = mapped_column(String(1000))
    subject: Mapped[str] = mapped_column(String(250))
    body: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list | None] = mapped_column(JSON)  # [{name, size, type}] under CC_STORAGE_DIR/outbox/<id>/
    status: Mapped[str] = mapped_column(String(10), default="queued", index=True)  # queued | sent | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    last_error: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    ref: Mapped[str | None] = mapped_column(String(120))


class PasswordReset(Tenanted, Base):
    """One-use password reset links sent by email. Only a hash of the token is stored. Migration 0008."""
    __tablename__ = "password_resets"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    ip: Mapped[str | None] = mapped_column(String(45))


class Conversation(Tenanted, Base):
    """One thread with one customer on one channel (WhatsApp, Telegram, email). Migration 0009, app/channels.py."""
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    channel: Mapped[str] = mapped_column(String(12), index=True)        # whatsapp | telegram | email
    contact_key: Mapped[str] = mapped_column(String(254), index=True)   # WhatsApp number (digits), Telegram chat id, email address
    contact_name: Mapped[str | None] = mapped_column(String(120))
    contact_handle: Mapped[str | None] = mapped_column(String(254))     # what people see: +1…, @username, address
    customer_id: Mapped[str | None] = mapped_column(String(20), index=True)
    subject: Mapped[str | None] = mapped_column(String(250))            # email threads
    status: Mapped[str] = mapped_column(String(10), default="open", index=True)   # open | pending | closed
    assigned_to: Mapped[str | None] = mapped_column(String(80), index=True)
    unread: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime)  # WhatsApp: free-form replies only within 24 h of this
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    case_id: Mapped[str | None] = mapped_column(String(20))
    ai_state: Mapped[str | None] = mapped_column(String(12))          # 8.6: active | handed_over | off (None = not started)
    ai_turns: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    intent: Mapped[str | None] = mapped_column(String(40))            # 9.2: what the customer wants (detected)
    mood: Mapped[str | None] = mapped_column(String(10))              # 9.2: calm | upset | angry (detected from the customer's words)


class ChannelMessage(Tenanted, Base):
    """A message in a conversation, in or out. Outgoing ones are retried like emails. Migration 0009."""
    __tablename__ = "channel_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, index=True)
    conversation_id: Mapped[str] = mapped_column(String(32), ForeignKey("conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(4))                   # in | out | note (8.4.7: was 3, too short for "note" on PostgreSQL)
    body: Mapped[str] = mapped_column(Text, default="")
    attachments: Mapped[list | None] = mapped_column(JSON)              # [{name, size, type}] under CC_STORAGE_DIR/channels/<id>/
    author: Mapped[str | None] = mapped_column(String(80))              # username for out and note
    template: Mapped[str | None] = mapped_column(String(80))            # WhatsApp approved template name
    status: Mapped[str] = mapped_column(String(10), default="received", index=True)  # received | queued | sent | delivered | read | failed | note
    external_id: Mapped[str | None] = mapped_column(String(250), index=True)          # provider message id / email Message-ID
    error: Mapped[str | None] = mapped_column(String(300))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class OutboundCall(Tenanted, Base):
    """8.4.7: every outside call an agent places, as the platform allowed it (app/dialing_policy.py): who, where, which rate and
    limit, and its cost once it ends. Live rows (ended_at empty) are the concurrent calls the limits count; their running cost
    counts against the budgets, and the spend watchdog cuts calls that would overrun a budget."""
    __tablename__ = "outbound_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    uniqueid: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str | None] = mapped_column(String(120))
    username: Mapped[str | None] = mapped_column(String(80), index=True)
    role: Mapped[str | None] = mapped_column(String(20))
    department: Mapped[str | None] = mapped_column(String(60))
    queues: Mapped[str | None] = mapped_column(String(200))
    number: Mapped[str] = mapped_column(String(20))
    country: Mapped[str | None] = mapped_column(String(2))
    prefix: Mapped[str | None] = mapped_column(String(10))
    carrier: Mapped[str | None] = mapped_column(String(80))
    rate_per_min: Mapped[float] = mapped_column(Float, default=0)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    max_seconds: Mapped[int] = mapped_column(Integer, default=0)       # 0 = no limit
    emergency: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(12), default="live")    # live | ended | refused | cut
    reason: Mapped[str | None] = mapped_column(String(200))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    billsec: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0)
    __table_args__ = (Index("ix_outbound_live", "tenant_id", "status", "started_at"),)


class Notice(Tenanted, Base):
    """8.4.7: alerts for supervisors, managers and administrators: emergency calls, budgets at their warning level or used up,
    fraud locks. Shown at once in the Workspace (polled), also emailed when email alerts are on."""
    __tablename__ = "notices"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    kind: Mapped[str] = mapped_column(String(20))                       # emergency | budget | limit | carrier
    severity: Mapped[str] = mapped_column(String(10), default="warning")  # info | warning | critical
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    ref: Mapped[str | None] = mapped_column(String(120), index=True)    # de-duplication key (e.g. budget:user:ana:2026-12-24:80)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(80))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 8.6.1: updates for everyone (Updates in the side menu): who it's for, what kind, where to go, what to do
    category: Mapped[str | None] = mapped_column(String(12))            # alert (8.4.7 kinds) | system | customer | change
    audience: Mapped[str | None] = mapped_column(String(80))            # roles, comma separated; None = supervisors, managers, administrators
    user_id: Mapped[int | None] = mapped_column(Integer, index=True)    # for one person only
    link: Mapped[str | None] = mapped_column(String(200))
    details: Mapped[dict | None] = mapped_column(JSON)                  # {"fixes": [...], "causes": [...], "before": …, "after": …, "ref": …}


class NoticeRead(Tenanted, Base):
    __tablename__ = "notice_reads"
    __table_args__ = (Index("ix_notice_read", "user_id", "notice_id", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    user_id: Mapped[int] = mapped_column(Integer)
    notice_id: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SystemIssue(Tenanted, Base):
    """8.6.1: a problem with a connected system, kept until the system works again (Admin › System issues). No customer data."""
    __tablename__ = "system_issues"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    code: Mapped[str] = mapped_column(String(30), index=True)
    key: Mapped[str] = mapped_column(String(80), default="")            # e.g. the carrier's name
    system: Mapped[str] = mapped_column(String(20))
    severity: Mapped[str] = mapped_column(String(10))
    ref: Mapped[str] = mapped_column(String(8), index=True)
    status: Mapped[str] = mapped_column(String(10), default="open", index=True)   # open | resolved
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    detail: Mapped[str | None] = mapped_column(Text)                    # the technical reason, for IT
    context: Mapped[dict | None] = mapped_column(JSON)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(80))


class CustomerEvent(Tenanted, Base):
    """8.6.1: what changed on a customer's account and when (KYC, account, risk, consent, do-not-call), shown to staff with
    what it means for the next call. Screening changes are visible to compliance only (no tipping-off)."""
    __tablename__ = "customer_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    customer_id: Mapped[str] = mapped_column(String(20), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    field: Mapped[str] = mapped_column(String(30))
    old: Mapped[str | None] = mapped_column(String(60))
    new: Mapped[str | None] = mapped_column(String(60))
    by: Mapped[str | None] = mapped_column(String(80))
    audience: Mapped[str] = mapped_column(String(12), default="staff")  # staff | compliance


class AgentChat(Tenanted, Base):
    """8.4.8: messages between supervisors (or managers) and an agent, from the switchboard and the agent's phone sidebar.
    One thread per agent; every supervisor of the tenant sees it. Kept (saved) and exportable as CSV."""
    __tablename__ = "agent_chats"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    agent_id: Mapped[int] = mapped_column(Integer, index=True)          # the thread: the agent's user id
    sender_id: Mapped[int] = mapped_column(Integer)
    sender_name: Mapped[str] = mapped_column(String(120))
    from_lead: Mapped[bool] = mapped_column(Boolean, default=True)
    body: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    read_by_agent: Mapped[bool] = mapped_column(Boolean, default=False)
    read_by_lead: Mapped[bool] = mapped_column(Boolean, default=False)



class Callback(Tenanted, Base):
    """8.5: a customer FastPay must call back: hung up while waiting, chose "keep my place", or asked the AI or IVR.
    No customer is left without an answer: every one is on this list until an agent reaches them or gives up."""
    __tablename__ = "callbacks"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    phone: Mapped[str] = mapped_column(String(30))
    customer_id: Mapped[str | None] = mapped_column(String(20))
    queue: Mapped[str | None] = mapped_column(String(40))
    language: Mapped[str | None] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(60))
    source: Mapped[str] = mapped_column(String(20))           # abandoned | keep_place | ai | ivr | requested
    call_external_id: Mapped[str | None] = mapped_column(String(80), index=True)
    waited_s: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="due", index=True)   # due | calling | done | no_answer | cancelled
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    claimed_by: Mapped[int | None] = mapped_column(Integer)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    done_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(String(200))
    notified: Mapped[bool] = mapped_column(Boolean, default=False)


class SmsMessage(Tenanted, Base):
    """8.5: text messages the system sent (waiting-line notices, call-back notices, one-time codes). The text of a one-time
    code is never kept; numbers are kept masked."""
    __tablename__ = "sms_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    to_masked: Mapped[str] = mapped_column(String(30))
    purpose: Mapped[str] = mapped_column(String(20))           # queue | callback | otp | test | alert
    channel: Mapped[str] = mapped_column(String(10), default="sms")   # sms | whatsapp
    provider: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(10))            # sent | failed | off
    error: Mapped[str | None] = mapped_column(String(200))
    provider_id: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


# ------------------------------------------------------------------ 8.6: staff planning (workforce management)
class ShiftTemplate(Tenanted, Base):
    """A kind of shift: "Morning 08:00-16:30" with a 30-minute lunch and two 15-minute breaks."""
    __tablename__ = "shift_templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    name: Mapped[str] = mapped_column(String(40))
    start: Mapped[str] = mapped_column(String(5))                 # local time HH:MM
    minutes: Mapped[int] = mapped_column(Integer)                 # length, breaks included
    breaks: Mapped[list] = mapped_column(JSON, default=list)      # [{"after": minutes from start, "minutes": 15, "kind": "break|lunch"}]
    color: Mapped[str] = mapped_column(String(9), default="#1d4ed8")
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Shift(Tenanted, Base):
    """One person's working day: when they start and finish and when their breaks are (UTC; shown in local time)."""
    __tablename__ = "shifts"
    __table_args__ = (Index("ix_shift_user_day", "tenant_id", "user_id", "day", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    day: Mapped[date] = mapped_column(Date, index=True)           # local working day
    start_at: Mapped[datetime] = mapped_column(DateTime)
    end_at: Mapped[datetime] = mapped_column(DateTime)
    template_id: Mapped[int | None] = mapped_column(Integer)
    breaks: Mapped[list] = mapped_column(JSON, default=list)      # [{"start": ISO UTC, "minutes": 15, "kind": "break|lunch"}]
    kind: Mapped[str] = mapped_column(String(12), default="work")  # work | leave | training
    note: Mapped[str | None] = mapped_column(String(120))
    updated_by: Mapped[str | None] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# ------------------------------------------------------------------ 8.6: outbound campaigns, consent and do-not-call
class Campaign(Tenanted, Base):
    __tablename__ = "campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    name: Mapped[str] = mapped_column(String(80))
    purpose: Mapped[str] = mapped_column(String(20))              # collections | kyc_renewal | service | marketing
    status: Mapped[str] = mapped_column(String(10), default="draft", index=True)   # draft | running | paused | finished
    mode: Mapped[str] = mapped_column(String(12), default="preview")              # preview | progressive
    settings: Mapped[dict] = mapped_column(JSON, default=dict)     # hours, days, attempts, retry, consent, SMS, script, agents …
    created_by: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class CampaignContact(Tenanted, Base):
    __tablename__ = "campaign_contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    campaign_id: Mapped[int] = mapped_column(Integer, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(20))
    phone: Mapped[str] = mapped_column(String(30))
    name: Mapped[str | None] = mapped_column(String(120))
    data: Mapped[dict] = mapped_column(JSON, default=dict)          # amount due, due date, KYC expiry … shown to the agent
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)   # pending | calling | done | skipped
    outcome: Mapped[str | None] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime)
    agent_id: Mapped[int | None] = mapped_column(Integer)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    skip_reason: Mapped[str | None] = mapped_column(String(60))
    note: Mapped[str | None] = mapped_column(String(300))
    promise: Mapped[dict | None] = mapped_column(JSON)              # collections: {"amount": 120.0, "date": "2027-01-05"}


class DoNotCall(Tenanted, Base):
    __tablename__ = "do_not_call"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    digits: Mapped[str] = mapped_column(String(20), index=True)    # the number's digits (international)
    scope: Mapped[str] = mapped_column(String(12), default="all")  # all | marketing | collections
    reason: Mapped[str | None] = mapped_column(String(120))
    source: Mapped[str] = mapped_column(String(20), default="agent")   # customer_request | regulator | agent | import
    added_by: Mapped[str | None] = mapped_column(String(80))
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)


class Consent(Tenanted, Base):
    __tablename__ = "consents"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(20), index=True)
    digits: Mapped[str | None] = mapped_column(String(20), index=True)
    purpose: Mapped[str] = mapped_column(String(20))              # marketing | collections | kyc_renewal | service
    channel: Mapped[str] = mapped_column(String(12), default="voice")   # voice | sms | whatsapp | email | any
    status: Mapped[str] = mapped_column(String(10))               # granted | withdrawn
    source: Mapped[str | None] = mapped_column(String(40))        # app sign-up, call recording, web form …
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    by: Mapped[str | None] = mapped_column(String(80))

from sqlalchemy import event as _event  # noqa: E402


@_event.listens_for(User.status, "set")
def _status_time(target, value, old, initiator):
    """8.4.8: when the status changes, remember since when (switchboard: time in status, idle time)."""
    if value != old:
        target.status_since = datetime.utcnow()


class Recording(Tenanted, Base):
    """8.7: a call's recording after the call: compressed, encrypted at rest, fingerprinted, its waveform, transcript and hold."""
    __tablename__ = "recordings"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    call_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    file: Mapped[str] = mapped_column(String(180))                       # relative to the recordings folder
    original: Mapped[str | None] = mapped_column(String(180))            # the phone server's file name
    fmt: Mapped[str] = mapped_column(String(10), default="wav")          # wav | mp3
    encrypted: Mapped[bool] = mapped_column(Boolean, default=False)
    channels: Mapped[int] = mapped_column(Integer, default=1)
    seconds: Mapped[float] = mapped_column(Float, default=0)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64))                # of the stored file: proves it hasn't changed
    audio_sha256: Mapped[str | None] = mapped_column(String(64))          # of the original audio as the phone server wrote it
    peaks: Mapped[dict | None] = mapped_column(JSON)                      # waveform for the player, per channel
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(String(300))
    legal_hold: Mapped[bool] = mapped_column(Boolean, default=False)      # never deleted while on hold
    hold_reason: Mapped[str | None] = mapped_column(String(200))
    hold_by: Mapped[str | None] = mapped_column(String(80))
    hold_at: Mapped[datetime | None] = mapped_column(DateTime)
    transcript_status: Mapped[str] = mapped_column(String(16), default="pending")   # pending | done | needs_speech | off | failed
    transcript: Mapped[list | None] = mapped_column(JSON)                 # [{"who": "customer"|"agent", "start": s, "end": s, "text": …}]
    transcript_text: Mapped[str | None] = mapped_column(Text)             # for search
    summary: Mapped[str | None] = mapped_column(Text)


class RecordingPause(Tenanted, Base):
    """8.7: the recording was paused (card details, a password): when, by whom, and when it resumed."""
    __tablename__ = "recording_pauses"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    call_uid: Mapped[str] = mapped_column(String(80), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    by: Mapped[str] = mapped_column(String(80))
    reason: Mapped[str | None] = mapped_column(String(80))
    ended_by: Mapped[str | None] = mapped_column(String(80))             # a person, "auto" (time limit) or "call ended"
    offset_s: Mapped[float | None] = mapped_column(Float)                # seconds into the recording (it starts when the call is answered)


class RecordingNote(Tenanted, Base):
    """8.7: a note at a moment of the recording (coaching, a complaint, the moment the customer agreed)."""
    __tablename__ = "recording_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), default=TENANT, server_default=TENANT, index=True)
    call_id: Mapped[int] = mapped_column(Integer, index=True)
    at_s: Mapped[float] = mapped_column(Float, default=0)
    text: Mapped[str] = mapped_column(String(500))
    by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
