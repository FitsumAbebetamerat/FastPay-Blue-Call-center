"""9.3: rotating the keys other keys are derived from, without making saved data unreadable. All keys and values are fake."""
import os
import secrets

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import access, channels, integrations, mailer, recordings, settings_store, trunks  # noqa: E402
from app import db as dbm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, User  # noqa: E402
from app.rotate import scan  # noqa: E402
from app.secrets_service import sealing  # noqa: E402
from app.security import decode_signed, hash_password  # noqa: E402

H = {"X-Requested-With": "cc-web"}


def k():
    return secrets.token_hex(32)


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield


def test_v2_sealing_names_its_key_and_reads_old_formats():
    a, b = k(), k()
    t = sealing.seal_v2("m", "mail", "hello", a)
    assert t.startswith(f"m2.{sealing.key_id(a)}.") and "hello" not in t
    assert sealing.open_v2("m", "mail", t, [b, a]) == ("hello", 1)                 # an earlier key still opens it
    with pytest.raises(ValueError):
        sealing.open_v2("m", "mail", t, [b])
    with pytest.raises(ValueError):
        sealing.open_v2("v", "mfa", t, [a])                                       # purposes don't share keys
    old = mailer._seal_v1("legacy", a.encode())                                    # what 8.x wrote
    assert old.startswith("m1.")
    assert sealing.open_any(old, [b, a], lambda tok, key: mailer._unseal_v1(tok, key.encode()), "m", "mail") == ("legacy", 1)


def test_rotation_end_to_end(monkeypatch):
    A, B, P, Q = k(), k(), k(), k()
    monkeypatch.setenv("CC_SECRET_KEY", A)
    monkeypatch.setenv("CC_PHONE_SECRET", P)
    monkeypatch.delenv("CC_SECRET_KEY_PREVIOUS", raising=False)
    monkeypatch.delenv("CC_PHONE_SECRET_PREVIOUS", raising=False)
    monkeypatch.delenv("CC_RECORDING_KEY", raising=False)
    tg, sms, carrier, seed, rec = ("123456789:" + secrets.token_urlsafe(30)), "sms-" + secrets.token_hex(12), "pw-" + secrets.token_hex(8), access.new_totp_secret(), os.urandom(400)
    with dbm.system_session() as db:
        saved = {key: settings_store.get(db, key) for key in ("channels", "integrations", "trunks")}
        ch = channels.cfg(db)
        ch["telegram"] = {**ch["telegram"], "secrets": {"bot_token": mailer._seal_v1(tg, A.encode())}}   # an 8.x value
        settings_store.put(db, "channels", {"telegram": ch["telegram"]}, "test")
        ic = integrations.cfg(db)
        settings_store.put(db, "integrations", {"sms": {**(ic.get("sms") or {}), "api_key": "sealed:" + trunks.seal(sms)}}, "test")
        settings_store.put(db, "trunks", {"list": [{"id": "t-rot", "name": "rotation test carrier", "secret": trunks.seal(carrier)}]}, "test")
        db.execute(delete(User).where(User.username == "t_rot_user"))
        u = User(username="t_rot_user", full_name="Rotation Test", role="agent", password_hash=hash_password(secrets.token_hex(8)),
                 mfa_enabled=True, mfa_secret=access._seal_v1(seed, A))
        db.add(u)
        db.commit()
    blob_old = recordings.encrypt(rec)                                             # under the key derived from A
    session_old = jwt.encode({"sub": "1", "x": 1}, A, algorithm="HS256")
    from app.api_ai import sms_token, sms_token_ok
    sms_addr_old = sms_token("fastpay")

    # --- rotate: new keys current, old ones moved to *_PREVIOUS
    monkeypatch.setenv("CC_SECRET_KEY", B)
    monkeypatch.setenv("CC_SECRET_KEY_PREVIOUS", A)
    monkeypatch.setenv("CC_PHONE_SECRET", Q)
    monkeypatch.setenv("CC_PHONE_SECRET_PREVIOUS", P)
    with dbm.system_session() as db:
        assert channels._secret(channels.cfg(db), "telegram", "bot_token") == tg  # everything still readable before re-sealing
        assert integrations.secret(db, "sms", "api_key") == sms
        u = db.scalar(select(User).where(User.username == "t_rot_user"))
        assert access.unseal(u.mfa_secret) == seed
    assert recordings.decrypt(blob_old) == rec and recordings.decrypt_with_index(blob_old)[1] == 1
    assert decode_signed(session_old, algorithms=["HS256"])["x"] == 1                 # nobody signed out by the rotation
    assert sms_token_ok(sms_addr_old, "fastpay") and sms_token("fastpay") != sms_addr_old   # old SMS address kept working

    with dbm.system_session() as db:
        before = scan(db)
    mine = {x["where"]: x["state"] for x in before["items"] if "rotation test" in x["where"] or "t_rot_user" in x["where"]
            or "telegram/bot_token" in x["where"] or "integrations/sms/api_key" in x["where"]}
    assert mine["fastpay: channels/telegram/bot_token"] == "earlier key"
    assert mine["fastpay: integrations/sms/api_key"] == "earlier key"
    assert mine["fastpay: trunks/rotation test carrier"] == "earlier key"
    assert mine["fastpay: users/t_rot_user/two-step seed"] == "earlier key"
    assert tg not in str(before) and sms not in str(before) and carrier not in str(before) and seed not in str(before)

    with dbm.system_session() as db:
        done = scan(db, apply=True)
        assert done["resealed"] >= 4
        assert db.scalar(select(AuditLog).where(AuditLog.action == "secrets_resealed").order_by(AuditLog.id.desc())) is not None

    # --- the old keys can now go: everything opens with the new ones only
    monkeypatch.delenv("CC_SECRET_KEY_PREVIOUS")
    monkeypatch.delenv("CC_PHONE_SECRET_PREVIOUS")
    with dbm.system_session() as db:
        c = channels.cfg(db)
        assert c["telegram"]["secrets"]["bot_token"].startswith("m2." + sealing.key_id(B))
        assert channels._secret(c, "telegram", "bot_token") == tg
        assert integrations.secret(db, "sms", "api_key") == sms
        tr = settings_store.get(db, "trunks")["list"][0]
        assert trunks._unseal_one(tr["secret"], Q) == carrier                     # the PBX (new PHONE_SECRET) can read it
        u = db.scalar(select(User).where(User.username == "t_rot_user"))
        assert u.mfa_secret.startswith("v2.") and access.unseal(u.mfa_secret) == seed
        again = scan(db)
        mine = [x for x in again["items"] if "t_rot_user" in x["where"] or "rotation test" in x["where"]]
        assert all(x["state"] == "current" for x in mine)
        # a value sealed with a key nobody has any more is reported and left alone, never "fixed"
        settings_store.put(db, "trunks", {"list": [{"id": "t-lost", "name": "lost key carrier", "secret": sealing.seal_v2("m", "mail", "x", k())}]}, "test")
        db.commit()
        lost = scan(db, apply=True)
        assert any(x["state"] == "unreadable" for x in lost["items"] if "lost key" in x["where"])
        # put things back
        for key, val in saved.items():
            settings_store.put(db, key, val, "test")
        db.execute(delete(User).where(User.username == "t_rot_user"))
        db.commit()


def test_new_recordings_name_their_key(monkeypatch):
    k1 = __import__("base64").b64encode(os.urandom(32)).decode()
    k2 = __import__("base64").b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("CC_RECORDING_KEY", k1)
    b1 = recordings.encrypt(b"call audio")
    assert b1.startswith(recordings.MAGIC2)
    monkeypatch.setenv("CC_RECORDING_KEY", k2)
    monkeypatch.setenv("CC_RECORDING_KEY_PREVIOUS", k1)
    assert recordings.decrypt_with_index(b1) == (b"call audio", 1)
    assert recordings.decrypt_with_index(recordings.encrypt(b"new"))[1] == 0
    monkeypatch.delenv("CC_RECORDING_KEY_PREVIOUS")
    with pytest.raises(ValueError):
        recordings.decrypt(b1)


def test_sealed_state_page_for_admins_states_only():
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": "admin", "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303)
    c.headers.update(H)
    j = c.get("/api/system/secrets/sealed").json()
    assert "summary" in j and "rotate-key" in j["how"]
    assert all(set(x) == {"where", "state"} for x in j["items"])
    inv = c.get("/api/system/secrets").json()
    names = {x["name"]: x for x in inv["credentials"]}
    assert {"platform/secret-key-previous", "pbx/phone-secret-previous", "recordings/key-previous"} <= set(names)
    assert not [n for n, x in names.items() if x["aws"] == "needs-work"]


def test_installer_has_rotate_key():
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sh = open(os.path.join(root, "installer", "fastpay-blue.sh")).read()
    assert "rotate-key) shift; cmd_rotate_key" in sh and "( cmd_backup --quiet ) || die" in sh and "pg_in_recovery" in sh
    assert 'sed -i "s|^PHONE_SECRET=.*|PHONE_SECRET=$new|" "$CONF/pbx.env"' in sh
