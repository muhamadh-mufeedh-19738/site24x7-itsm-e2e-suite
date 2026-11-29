#!/usr/bin/env python3
"""
save_glpi.py - save GLPI API access for the suite's GLPI ticket checker

    python3 save_glpi.py --account automation

Asks for the GLPI App Token and your user API token (hidden input), writes
GLPI_URL / GLPI_APP_TOKEN / GLPI_USER_TOKEN into accounts/<acct>/.itsm.env
(chmod 600, git-ignored), then opens a GLPI session and reads one ticket to
prove it works. Secrets are never printed. Like the other save_*.py scripts,
the saved file is also sent to Jenkins automatically.
"""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_URL = "https://salsabeelenterprises.in1.glpi-network.cloud"
LINE_RE = re.compile(r'\s*(?:export\s+)?(\w+)\s*=')


def call(url, headers, method="GET"):
    req = urllib.request.Request(url, headers=headers, method=method,
                                 data=b"{}" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        return 0, f"network error: {e.reason}"


def write_keys(path, new):
    lines = open(path).read().splitlines() if os.path.isfile(path) else []
    done = set()
    for i, line in enumerate(lines):
        m = LINE_RE.match(line)
        if m and m.group(1) in new and not line.lstrip().startswith("#"):
            lines[i] = f'export {m.group(1)}="{new[m.group(1)]}"'
            done.add(m.group(1))
    miss = [k for k in new if k not in done]
    if miss:
        lines += ["", "# GLPI (written by save_glpi.py)"]
        lines += [f'export {k}="{new[k]}"' for k in miss]
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="automation")
    a = ap.parse_args()
    if not re.match(r"^[A-Za-z0-9_-]+$", a.account):
        sys.exit("[FAIL] bad account name")
    path = os.path.join(HERE, "accounts", a.account, ".itsm.env")
    if not os.path.isdir(os.path.dirname(path)):
        sys.exit(f"[FAIL] no account folder for {a.account}")
    if subprocess.run(["git", "-C", HERE, "check-ignore", "-q", path],
                      capture_output=True).returncode != 0:
        sys.exit(f"[FAIL] {path} is not git-ignored. Nothing saved.")

    print(f"Account: {a.account}   GLPI: {DEFAULT_URL}")
    print("Secret input is hidden - paste and press Enter.\n")
    app = getpass.getpass("GLPI App Token: ").strip()
    user = getpass.getpass("GLPI user API token: ").strip()
    if not app or not user:
        sys.exit("[FAIL] both tokens are needed. Nothing saved.")

    h = {"App-Token": app, "Authorization": f"user_token {user}",
         "Content-Type": "application/json", "Accept": "application/json"}
    tok = None
    for method in ("GET", "POST"):
        st, raw = call(f"{DEFAULT_URL}/apirest.php/initSession", h, method)
        try:
            tok = json.loads(raw).get("session_token")
        except (ValueError, AttributeError):
            tok = None
        if st == 200 and tok:
            break
    if not tok:
        print(f"[FAIL] GLPI refused the tokens (HTTP {st}): {raw[:160]}")
        sys.exit("Nothing saved. Check: API enabled, App Token, user API token.")

    write_keys(path, {"GLPI_URL": DEFAULT_URL, "GLPI_APP_TOKEN": app,
                      "GLPI_USER_TOKEN": user})
    print(f"[ OK ] SAVED to {path} (permissions 600)")
    st, raw = call(f"{DEFAULT_URL}/apirest.php/Ticket?range=0-0&sort=id&order=DESC",
                   {"App-Token": app, "Session-Token": tok, "Accept": "application/json"})
    print(f"[ OK ] tickets readable (HTTP {st})" if st in (200, 206)
          else f"[INFO] ticket read returned HTTP {st} (the save is done)")
    call(f"{DEFAULT_URL}/apirest.php/killSession",
         {"App-Token": app, "Session-Token": tok})


if __name__ == "__main__":
    try:  # every saved credential also goes to Jenkins automatically
        from jenkins_secrets import register_auto_push
        register_auto_push()
    except Exception:
        pass
    main()
