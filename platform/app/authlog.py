"""8.8: one line per failed sign-in, for fail2ban (installer: fastpay-blue protect). Never the password, only who and from where."""
from __future__ import annotations

import os
import re
from datetime import datetime


def failed(username: str, ip: str | None) -> None:
    path = os.environ.get("CC_AUTH_LOG", "/var/log/fastpay-blue/auth.log")
    if not ip or not os.path.isdir(os.path.dirname(path)):
        return
    who = re.sub(r"[^A-Za-z0-9._@-]", "_", (username or "-"))[:60] or "-"
    try:
        with open(path, "a") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} FastCC sign-in failed for {who} from {ip}\n")
    except OSError:
        pass
