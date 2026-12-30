"""9.3: re-seal saved secrets after a key rotation, and report what each one is sealed with. Never prints or returns a value.

    python -m app.rotate                    report only (what is on the current key, an earlier key, an old format, unreadable)
    python -m app.rotate --apply            re-seal everything still on an earlier key or an 8.x format with the current keys
    python -m app.rotate --apply --recordings   also re-encrypt call recordings still on an earlier key (their fingerprints are
                                                updated and the change is written to the audit log)

Covers, for every tenant: messaging channels, mail server, single sign-on, integrations, carrier trunks (settings) and every
user's two-step sign-in seed. Run on the active server, after `fastpay-blue rotate-key` (which calls it) or by hand."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter

from sqlalchemy import select

STATES = ("current", "earlier key", "old format", "plain text", "unreadable")


def _platform(tok: str):
    from . import mailer
    plain, i = mailer.unseal_with_index(tok)
    state = "earlier key" if i else ("current" if tok.startswith("m2.") else "old format")
    return plain, state, mailer.seal


def _phone(tok: str):
    from . import trunks
    plain, i = trunks.unseal_with_index(tok)
    return plain, ("earlier key" if i else "current"), trunks.seal


def _check(where: str, tok: str, reader, rows: list, fix: list, setter) -> None:
    try:
        plain, state, sealer = reader(tok)
    except Exception:  # noqa: BLE001 - wrong key or damaged: never re-sealed, reported
        rows.append({"where": where, "state": "unreadable"})
        return
    rows.append({"where": where, "state": state})
    if state != "current":
        fix.append(lambda: setter(sealer(plain)))


def scan(db, apply: bool = False, recordings: bool = False) -> dict:
    from .models import Call, Recording, Setting, User
    rows: list[dict] = []
    fixes: list = []
    settings = list(db.scalars(select(Setting).where(Setting.key.in_(("channels", "email", "sso", "integrations", "trunks")))
                               .execution_options(all_tenants=True)))
    changed: set = set()
    for st in settings:
        v = json.loads(json.dumps(st.value or {}))            # a copy we may change and write back whole
        t = st.tenant_id

        def put(holder, k, new, st=st, v=v):
            holder[k] = new
            st.value = v
            changed.add((st.tenant_id, st.key))
        if st.key == "channels":
            for ch, cfg in v.items():
                for k, tok in list(((cfg or {}).get("secrets") or {}).items() if isinstance(cfg, dict) else []):
                    if not tok:
                        continue
                    sec = cfg["secrets"]
                    if str(tok).startswith("p1."):
                        _check(f"{t}: channels/{ch}/{k}", tok[3:], _phone, rows, fixes, lambda new, h=sec, k=k, p=put: p(h, k, "p1." + new))
                    else:
                        _check(f"{t}: channels/{ch}/{k}", tok, _platform, rows, fixes, lambda new, h=sec, k=k, p=put: p(h, k, new))
        elif st.key in ("email", "sso"):
            sec = v.get("secrets") or {}
            for k, tok in list(sec.items()):
                if tok:
                    _check(f"{t}: {st.key}/{k}", tok, _platform, rows, fixes, lambda new, h=sec, k=k, p=put: p(h, k, new))
        elif st.key == "integrations":
            from .integrations import SECRET_FIELDS
            for section, fields in SECRET_FIELDS.items():
                cfg = v.get(section) or {}
                for f in fields:
                    tok = cfg.get(f)
                    if not tok:
                        continue
                    if not str(tok).startswith("sealed:"):          # saved before sealing existed: seal it now
                        rows.append({"where": f"{t}: integrations/{section}/{f}", "state": "plain text"})
                        from .trunks import seal
                        fixes.append(lambda h=cfg, f=f, val=tok, p=put: p(h, f, "sealed:" + seal(val)))
                        continue
                    _check(f"{t}: integrations/{section}/{f}", tok[7:], _phone, rows, fixes,
                           lambda new, h=cfg, f=f, p=put: p(h, f, "sealed:" + new))
        elif st.key == "trunks":
            for tr in v.get("list") or []:
                if tr.get("secret"):
                    _check(f"{t}: trunks/{tr.get('name') or tr.get('id')}", tr["secret"], _phone, rows, fixes,
                           lambda new, h=tr, p=put: p(h, "secret", new))
    from . import access
    for u in db.scalars(select(User).where(User.mfa_secret.is_not(None)).execution_options(all_tenants=True)):
        try:
            plain, i = access.unseal_with_index(u.mfa_secret)
        except ValueError:
            rows.append({"where": f"{u.tenant_id}: users/{u.username}/two-step seed", "state": "unreadable"})
            continue
        state = "earlier key" if i else ("current" if u.mfa_secret.startswith("v2.") else "old format")
        rows.append({"where": f"{u.tenant_id}: users/{u.username}/two-step seed", "state": state})
        if state != "current":
            fixes.append(lambda u=u, plain=plain: setattr(u, "mfa_secret", access.seal(plain)))
    rec = {"checked": 0, "current": 0, "earlier key": 0, "unreadable": 0, "re-encrypted": 0}
    if recordings:
        from . import recordings as R
        for c, r in db.execute(select(Call, Recording).join(Recording, Recording.call_id == Call.id).execution_options(all_tenants=True)):
            p = R.path_of(c)
            if not p or p.suffix != ".enc" or not p.exists():
                continue
            rec["checked"] += 1
            blob = p.read_bytes()
            try:
                data, i = R.decrypt_with_index(blob)
            except ValueError:
                rec["unreadable"] += 1
                continue
            if i == 0 and blob.startswith(R.MAGIC2):
                rec["current"] += 1
                continue
            rec["earlier key"] += 1
            if apply:
                new = R.encrypt(data)
                tmp = p.with_suffix(p.suffix + ".new")
                tmp.write_bytes(new)
                tmp.replace(p)                                  # atomic on the same file system
                if r.sha256:
                    r.sha256 = hashlib.sha256(new).hexdigest()
                rec["re-encrypted"] += 1
    if apply:
        for f in fixes:
            f()
        from .models import AuditLog
        counts = Counter(x["state"] for x in rows)
        db.add(AuditLog(username="system", role="-", action="secrets_resealed", target="keyring",
                        detail=(f"re-sealed {len(fixes)} saved value(s) with the current keys; recordings re-encrypted "
                                f"{rec['re-encrypted']}; unreadable {counts.get('unreadable', 0)} (left as they were)")[:500]))
        db.commit()
    counts = Counter(x["state"] for x in rows)
    return {"items": rows, "summary": {s: counts.get(s, 0) for s in STATES}, "to_reseal": len(fixes),
            "resealed": len(fixes) if apply else 0, "settings_changed": sorted(f"{a}/{b}" for a, b in changed) if apply else [],
            "recordings": rec if recordings else None, "applied": apply}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.rotate", description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="re-seal what is on an earlier key or an old format")
    ap.add_argument("--recordings", action="store_true", help="also check (and with --apply re-encrypt) call recordings")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from . import db as dbm
    with dbm.system_session() as db:
        r = scan(db, apply=a.apply, recordings=a.recordings)
    if a.json:
        print(json.dumps(r, indent=1))
    else:
        s = r["summary"]
        print("Saved secrets: " + ", ".join(f"{k} {v}" for k, v in s.items()))
        for x in r["items"]:
            if x["state"] != "current":
                print(f"   {x['state']:<12} {x['where']}")
        if r["recordings"]:
            print("Recordings: " + ", ".join(f"{k} {v}" for k, v in r["recordings"].items()))
        print(f"Re-sealed {r['resealed']} value(s)." if a.apply else
              f"{r['to_reseal']} value(s) would be re-sealed: run again with --apply.")
    return 2 if r["summary"]["unreadable"] or (r["recordings"] or {}).get("unreadable") else 0


if __name__ == "__main__":
    sys.exit(main())
