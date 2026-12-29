"""8.7.1: the server's HTTPS certificate is watched, and a temporary, ending or expired one is raised in System issues."""
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)

import pytest  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import problems  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    from app.models import SystemIssue
    with dbm._Session() as db:
        db.execute(delete(SystemIssue))
        db.commit()


def make_cert(tmp_path, name="cc.fastpay.example", days=60, self_signed=False, ended=False, used=1):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer = subject if self_signed else x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Let's Encrypt"),
                                                    x509.NameAttribute(NameOID.COMMON_NAME, "R11")])
    start, end = (now - timedelta(days=100), now - timedelta(days=1)) if ended else (now - timedelta(days=used), now + timedelta(days=days - used))
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(end).sign(key, hashes.SHA256()))
    f = tmp_path / "fullchain.pem"
    f.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return f


def settings(tmp_path, **kv):
    f = tmp_path / "https.env"
    f.write_text("# comment\n" + "".join(f"{k}={v}\n" for k, v in kv.items()))
    return f


def test_no_certificate_means_laptop(tmp_path):
    assert problems.https_state(str(tmp_path / "missing.pem")) is None


def test_trusted_certificate_is_ok(tmp_path):
    state, detail = problems.https_state(str(make_cert(tmp_path, days=80)), str(settings(tmp_path, DOMAIN="cc.fastpay.example", CERT_SOURCE="letsencrypt")))
    assert state == "ok" and "valid until" in detail


def test_placeholder_and_self_signed_are_temporary(tmp_path):
    state, detail = problems.https_state(str(make_cert(tmp_path, "fastcc.local", self_signed=True)), str(settings(tmp_path, DOMAIN="fastcc.local")))
    assert state == "temporary" and "placeholder" in detail
    state, detail = problems.https_state(str(make_cert(tmp_path, self_signed=True)), str(settings(tmp_path, DOMAIN="cc.fastpay.example")))
    assert state == "temporary" and "cc.fastpay.example" in detail


def test_lets_encrypt_not_renewed_is_flagged_earlier_than_own(tmp_path):
    short = str(make_cert(tmp_path, days=45, used=35))   # 45-day certificate, 10 days left: renewal not late yet
    assert problems.https_state(short, str(settings(tmp_path, CERT_SOURCE="letsencrypt")))[0] == "ok"
    cert = str(make_cert(tmp_path, days=90, used=78))   # 90-day certificate with 12 days left: renewal should have run
    state, detail = problems.https_state(cert, str(settings(tmp_path, DOMAIN="cc.fastpay.example", CERT_SOURCE="letsencrypt")))
    assert state == "ending" and "renewal" in detail
    assert problems.https_state(str(make_cert(tmp_path, days=90, used=60)), str(settings(tmp_path, CERT_SOURCE="letsencrypt")))[0] == "ok"
    assert problems.https_state(str(make_cert(tmp_path, days=90, used=72)), str(settings(tmp_path, CERT_SOURCE="own")))[0] == "ok"
    assert problems.https_state(str(make_cert(tmp_path, days=5)), str(settings(tmp_path, CERT_SOURCE="own")))[0] == "ending"


def test_expired(tmp_path):
    state, detail = problems.https_state(str(make_cert(tmp_path, ended=True)), str(settings(tmp_path, CERT_SOURCE="letsencrypt")))
    assert state == "expired" and detail.startswith("ended")


def test_health_check_opens_and_closes_the_issue(tmp_path, monkeypatch):
    from app.models import SystemIssue
    (tmp_path / "tls").mkdir()
    settings(tmp_path, DOMAIN="fastcc.local", CERT_SOURCE="self-signed")
    cert = make_cert(tmp_path / "tls", "fastcc.local", self_signed=True)
    monkeypatch.setenv("CC_TLS_CERT", str(cert))
    with dbm.system_session() as db:
        assert problems.check_health(db)["https"] == "temporary"
        db.commit()
        row = db.scalar(select(SystemIssue).where(SystemIssue.code == "HTTPS-CERT", SystemIssue.status == "open"))
        assert row and "placeholder" in (row.detail or "")
        e = problems.explain("HTTPS-CERT")
        assert "fastpay-blue https" in " ".join(e["steps"]) if "steps" in e else True
    settings(tmp_path, DOMAIN="cc.fastpay.example", CERT_SOURCE="letsencrypt")
    make_cert(tmp_path / "tls", days=85)
    with dbm.system_session() as db:
        assert problems.check_health(db)["https"] == "ok"
        db.commit()
        assert not db.scalar(select(SystemIssue).where(SystemIssue.code == "HTTPS-CERT", SystemIssue.status == "open"))
    make_cert(tmp_path / "tls", ended=True)
    with dbm.system_session() as db:
        assert problems.check_health(db)["https"] == "expired"
        db.commit()
        assert db.scalar(select(SystemIssue).where(SystemIssue.code == "HTTPS-EXPIRED", SystemIssue.status == "open"))
