"""SIP trunks on the Phone system page: validation, admin-only access, encrypted passwords, generated Asterisk config,
failover order, live status, and the PBX-side decryption in install-asterisk.sh (same construction as the platform)."""
import os
import re
import subprocess
from pathlib import Path

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbm  # noqa: E402
from app import pbx, trunks  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog  # noqa: E402

H = {"X-Requested-With": "cc-web"}
SECRET = "0123456789abcdef0123456789abcdef"
A = dict(name="Carrier A", provider="telnyx", host="sip.carrier-a.example", port=5061, transport="tls", auth="register", username="fastpay1",
         password="Carrier;Pass#1", signalling_ips="192.0.2.10/32\n198.51.100.0/28", max_channels=10, caller_id="+18005550100")
B = dict(name="Carrier B", provider="generic", host="203.0.113.5", port=5060, transport="udp", media="rtp", auth="ip", signalling_ips=["203.0.113.5"],
         codecs=["alaw", "ulaw"], dtmf="info")


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def clean(adm):
    for t in adm.get("/api/pbx/trunks").json()["trunks"]:
        assert adm.delete(f"/api/pbx/trunks/{t['id']}", headers=H).status_code == 200


def test_trunks_are_admin_only(server):
    for role in ("agent", "supervisor", "manager", "compliance"):
        c = login(role)
        assert c.get("/api/pbx/trunks").status_code == 403, role
        assert c.post("/api/pbx/trunks", json={"value": A}, headers=H).status_code == 403, role
    assert TestClient(app).get("/api/pbx/trunks").status_code == 401
    # the general settings route never exposes or edits trunks (encrypted passwords stay out of reach)
    adm = login("admin")
    assert adm.get("/api/settings/trunks").status_code == 404
    assert adm.post("/api/settings/trunks", json={"value": {"list": []}}, headers=H).status_code == 403


def test_add_validate_and_password_never_returned(server):
    adm = login("admin")
    clean(adm)
    bad = [({**A, "host": "not a host"}, "Host"), ({**A, "password": ""}, "Password"), ({**B, "signalling_ips": ""}, "Signalling IPs"),
           ({**A, "signalling_ips": "10.0.0.0/8"}, "too wide"), ({**A, "caller_id": "12345"}, "Caller ID"), ({**A, "transport": "udp"}, "SRTP"),
           ({**A, "codecs": []}, "Codecs"), ({**A, "port": 70000}, "Port")]
    for v, why in bad:
        r = adm.post("/api/pbx/trunks", json={"value": v}, headers=H)
        assert r.status_code == 422 and why in (r.json().get("detail") or r.json().get("error") or ""), (why, r.text)
    for v in (A, B):
        assert adm.post("/api/pbx/trunks", json={"value": v}, headers=H).status_code == 200
    d = adm.get("/api/pbx/trunks").json()
    assert [t["name"] for t in d["trunks"]] == ["Carrier A", "Carrier B"]
    assert "Carrier;Pass#1" not in str(d) and all("secret" not in t for t in d["trunks"])
    a = d["trunks"][0]
    assert a["password_set"] is True and a["signalling_ips"] == ["192.0.2.10/32", "198.51.100.0/28"]
    # editing without a password keeps the stored one; the change is audited without the password
    r = adm.put(f"/api/pbx/trunks/{a['id']}", json={"value": {"max_channels": 20}}, headers=H)
    assert r.status_code == 200 and r.json()["trunks"][0]["password_set"] and r.json()["trunks"][0]["max_channels"] == 20
    with dbm._Session() as db:
        stored = trunks.stored(db)[0]
        assert trunks.unseal(stored["secret"]) == "Carrier;Pass#1"
        logs = [x.detail for x in db.query(AuditLog).filter(AuditLog.action == "trunk_changed")]
        assert any("max_channels" in x for x in logs) and not any("Pass#1" in (x or "") for x in logs)


def test_generated_config_and_failover_order(server):
    adm = login("admin")
    with dbm._Session() as db:
        files = pbx.bundle(db)
    pj, dp = files["files"]["fastpay_pjsip.conf"], files["files"]["fastpay_dialplan.conf"]
    assert "Carrier;Pass#1" not in str(files)                                     # only the encrypted form travels
    assert re.search(r"password = @@SECRET:[A-Za-z0-9_-]+@@", pj)
    assert "[trunk_carriera_reg]" in pj and "server_uri = sips:sip.carrier-a.example:5061;transport=tls" in pj
    assert "media_encryption = sdes" in pj and "[transport-udp]" in pj and "media_encryption = no" in pj
    assert "permit = 192.0.2.10/32" in pj and "permit = 203.0.113.5/32" in pj and "permit = @@ENV:AGENT_CIDR@@" in pj
    assert "deny = 0.0.0.0/0.0.0.0" in pj
    first, second = dp.index("@trunk_carriera,"), dp.index("@trunk_carrierb,")
    assert first < second                                                         # failover order = list order
    assert "GROUP_COUNT(trunk_carriera@cc-trunks)} >= 20" in dp and "Set(CALLERID(num)=+18005550100)" in dp
    assert files["firewall"]["signalling"] == ["192.0.2.10/32", "198.51.100.0/28", "203.0.113.5/32"]
    ids = [t["id"] for t in adm.get("/api/pbx/trunks").json()["trunks"]]
    assert adm.post("/api/pbx/trunks/order", json={"ids": ids[::-1]}, headers=H).status_code == 200
    with dbm._Session() as db:
        dp2 = pbx.bundle(db)["files"]["fastpay_dialplan.conf"]
    assert dp2.index("@trunk_carrierb,") < dp2.index("@trunk_carriera,")
    assert adm.post("/api/pbx/trunks/order", json={"ids": ids[:1]}, headers=H).status_code == 422
    # switched off: not in the config at all
    adm.put(f"/api/pbx/trunks/{ids[1]}", json={"value": {"enabled": False}}, headers=H)
    with dbm._Session() as db:
        assert "trunk_carrierb" not in pbx.bundle(db)["files"]["fastpay_pjsip.conf"]
    adm.put(f"/api/pbx/trunks/{ids[1]}", json={"value": {"enabled": True}}, headers=H)


def test_status_from_the_pbx(server):
    regs = " trunk_carriera_reg/sips:sip.carrier-a.example:5061 trunk_carriera_auth      Registered        (exp. 3589s)\n"
    cons = ("  Contact:  trunk_carriera/sips:sip.carrier-a.example:5061         87d54237c1 Avail         9.231\n"
            "  Contact:  trunk_carrierb/sip:203.0.113.5:5060          be13b612bb Unavail         nan\n")
    assert TestClient(app).post("/api/telephony/pbx-status", json={"registrations": regs, "contacts": cons}).status_code == 401
    r = TestClient(app).post("/api/telephony/pbx-status", json={"registrations": regs, "contacts": cons},
                             headers={"X-Telephony-Token": os.environ["CC_TELEPHONY_TOKEN"]})
    assert r.status_code == 200
    st = {t["name"]: t["status"] for t in login("admin").get("/api/pbx/trunks").json()["trunks"]}
    assert st["Carrier A"] == {"level": "good", "text": "Registered, reachable · 9 ms"}
    assert st["Carrier B"]["level"] == "bad" and "Not answering" in st["Carrier B"]["text"]


def test_pbx_side_decrypts_the_same_way(tmp_path):
    """Run the decryption code that install-asterisk.sh uses on the PBX against a password sealed by the platform."""
    script = Path(__file__).resolve().parents[2] / "infra" / "asterisk" / "install-asterisk.sh"
    src = script.read_text()
    py = src[src.index("import base64, hashlib, hmac, json, os, re, sys"):src.index("PY\n  local backup")]
    sealed = trunks.seal("Carrier;Pass#1")
    bundle = {"files": {"fastpay_pjsip.conf": f"[a]\npassword = @@SECRET:{sealed}@@\npermit = @@ENV:AGENT_CIDR@@\n"}, "firewall": {}}
    (tmp_path / "b.json").write_text(__import__("json").dumps(bundle))
    stage = tmp_path / "stage"
    stage.mkdir()
    env = {**os.environ, "PHONE_SECRET_VALUE": SECRET, "ENV_AGENT_CIDR": "192.0.2.0/24", "ENV_PBX_PUBLIC_IP": "192.0.2.2", "ENV_APP_PRIVATE_IP": "127.0.0.1"}
    r = subprocess.run(["python3", "-", str(tmp_path / "b.json"), str(stage)], input=py, text=True, env=env, capture_output=True)
    assert r.returncode == 0, r.stderr
    out = (stage / "fastpay_pjsip.conf").read_text()
    assert "password = Carrier\\;Pass#1" in out and "permit = 192.0.2.0/24" in out      # ; escaped for Asterisk
    env["PHONE_SECRET_VALUE"] = "another-secret"
    r = subprocess.run(["python3", "-", str(tmp_path / "b.json"), str(stage)], input=py, text=True, env=env, capture_output=True)
    assert r.returncode != 0 and "PHONE_SECRET" in r.stderr                       # tampered or wrong key: refused


def test_connection_test_reports_steps(server, monkeypatch):
    adm = login("admin")
    tid = adm.get("/api/pbx/trunks").json()["trunks"][0]["id"]
    monkeypatch.setattr(trunks, "test", lambda t: [{"step": "Name lookup", "result": "fail", "detail": f"{t['host']} could not be found"}])
    r = adm.post(f"/api/pbx/trunks/{tid}/test", headers=H)
    assert r.status_code == 200 and r.json()["steps"][0]["result"] == "fail"
    assert login("manager").post(f"/api/pbx/trunks/{tid}/test", headers=H).status_code == 403
    clean(adm)
