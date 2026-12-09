#!/usr/bin/env python3
"""
zlogs_from_curl.py - first test of Zoho Logs (local logs) access for CMDB

    python3 zlogs_from_curl.py
        (reads the cURL from the clipboard - copy it in Chrome first)

    python3 zlogs_from_curl.py --test     # only re-test the saved request

HOW TO GET THE cURL (about 1 minute)
    1. Chrome -> https://logs.localzoho.com -> log in
    2. Open Site24x7 service -> Search, type:  CMDB_TASK   and pick "Last 1 hour"
    3. F12 -> Network tab -> tick "Fetch/XHR"
    4. Press the Search button once
    5. Click the request that brought the log lines back
       (Preview tab shows the log lines)
    6. Right-click it -> Copy -> "Copy as cURL (bash)"

What it does
- Saves that one request (url, headers, cookie, body) to .zlogs_session.env
  (chmod 600, git-ignored). Cookies are never printed.
- Replays it once and prints only: HTTP status, size, JSON keys, line count.
- Saves the reply to logs/zlogs_test_reply.json (git-ignored) so Claude can
  read the log format and build the CMDB log checks.
- It only READS logs. It does not change anything anywhere.
"""
import argparse
import codecs
import gzip
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SAVE = os.path.join(HERE, ".zlogs_session.env")
REPLY = os.path.join(HERE, "logs", "zlogs_test_reply.json")
HOST = "logs.localzoho.com"


def unbash(text):
    """Chrome's 'Copy as cURL (bash)' may use $'...' quoting - turn it into plain quotes."""
    text = text.replace("\\\r\n", " ").replace("\\\n", " ")

    def fix(m):
        return shlex.quote(codecs.decode(m.group(1), "unicode_escape"))
    return re.sub(r"\$'((?:[^'\\]|\\.)*)'", fix, text)


def parse_curl(text):
    toks = shlex.split(unbash(text))
    if not toks or toks[0] != "curl":
        sys.exit("[FAIL] that does not start with 'curl'. Nothing saved.")
    url, method, headers, data = None, None, {}, None
    i = 1
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if t in ("-H", "--header"):
            k, _, v = nxt.partition(":")
            headers[k.strip()] = v.strip()
            i += 2
        elif t in ("-b", "--cookie"):
            headers["Cookie"] = nxt
            i += 2
        elif t in ("-X", "--request"):
            method = nxt.upper()
            i += 2
        elif t in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii"):
            data = nxt
            i += 2
        elif t.startswith("-"):
            i += 1          # --compressed, -k, --insecure, ... (no value)
        else:
            url = url or t
            i += 1
    if not url:
        sys.exit("[FAIL] no URL found in the cURL. Nothing saved.")
    if urllib.parse.urlparse(url).hostname != HOST:
        sys.exit(f"[FAIL] this cURL is not for {HOST}. Nothing saved.")
    if not any(k.lower() == "cookie" for k in headers):
        sys.exit("[FAIL] no cookie in this cURL - copy it while logged in. Nothing saved.")
    return {"url": url, "method": method or ("POST" if data is not None else "GET"),
            "headers": headers, "data": data}


def replay(req):
    hdrs = {k: v for k, v in req["headers"].items()
            if k.lower() not in ("content-length", "accept-encoding")}
    hdrs["Accept-Encoding"] = "gzip"
    body = req["data"].encode() if req["data"] is not None else None
    r = urllib.request.Request(req["url"], data=body, headers=hdrs, method=req["method"])
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            raw, st, ctype = resp.read(), resp.status, resp.headers.get("Content-Type", "")
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as e:
        return e.code, "", e.read()
    except urllib.error.URLError as e:
        print(f"[FAIL] network: {e.reason}")
        sys.exit(2)
    return st, ctype, raw


def describe(st, ctype, raw):
    text = raw.decode("utf-8", "replace")
    print(f"HTTP {st}   {len(raw)} bytes   {ctype or '-'}")
    if "login.zl" in text[:3000] or "accounts.localzoho.com/signin" in text[:3000]:
        print("[FAIL] the log viewer sent the login page - the cookie has expired.")
        print("       Log in again in Chrome and copy a fresh cURL.")
        return False
    os.makedirs(os.path.dirname(REPLY), exist_ok=True)
    with open(REPLY.replace(".json", ".raw.txt"), "w") as fh:
        fh.write(text)
    try:
        js = json.loads(text)
    except ValueError:
        # searchsse replies as a stream: lines like  "data: {...}"
        events, bad = [], 0
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            part = line[5:].strip()
            try:
                events.append(json.loads(part))
            except ValueError:
                bad += 1
        if not events:
            print("[INFO] reply is not JSON or a stream - it may be the wrong request.")
            print("       Pick the 'searchsse' request.")
            return False
        js = {"stream_events": events}
        cmdb = text.count("CMDB_")
        print(f"Stream events: {len(events)}  (unreadable: {bad})   'CMDB_' found {cmdb} times")
    with open(REPLY, "w") as fh:
        json.dump(js, fh, indent=1)
    if isinstance(js, dict):
        print("JSON keys:", ", ".join(list(js)[:15]))
    lists = [v for v in (js.values() if isinstance(js, dict) else [js]) if isinstance(v, list)]
    print("Lists found (length):", [len(v) for v in lists] or "none at top level")
    print(f"[ OK ] reply saved for Claude to read: {REPLY}")
    return st == 200


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="re-test the saved request only")
    ap.add_argument("--file", help="read the cURL from this file instead of pasting")
    a = ap.parse_args()

    if a.test:
        if not os.path.isfile(SAVE):
            sys.exit("[FAIL] nothing saved yet - run without --test first.")
        req = json.load(open(SAVE))
    else:
        if subprocess.run(["git", "-C", HERE, "check-ignore", "-q", SAVE],
                          capture_output=True).returncode != 0:
            sys.exit(f"[FAIL] {SAVE} is not git-ignored. Nothing saved.")
        if a.file:
            text = open(a.file).read()
        else:
            # read straight from the Mac clipboard: Terminal cuts long pasted lines
            text = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout
            if not text.strip().startswith("curl"):
                sys.exit("[FAIL] the clipboard does not hold a cURL.\n"
                         "       In Chrome: right-click 'searchsse' -> Copy -> Copy as cURL (bash),\n"
                         "       then run this script again (do not paste anything).")
            print(f"Read the cURL from the clipboard ({len(text)} characters).")
        try:
            req = parse_curl(text)
        except ValueError as e:
            sys.exit(f"[FAIL] could not read the cURL ({e}). Copy it again and re-run. Nothing saved.")
        with open(SAVE + ".tmp", "w") as fh:
            json.dump(req, fh)
        os.chmod(SAVE + ".tmp", 0o600)
        os.replace(SAVE + ".tmp", SAVE)
        print(f"\n[ OK ] request saved to {SAVE} (permissions 600, cookie not shown)")

    print(f"Testing: {req['method']} {urllib.parse.urlparse(req['url']).path}")
    ok = describe(*replay(req))
    print("\nRESULT:", "WORKS - tell Claude 'done'" if ok else "NOT YET - send Claude this output")


if __name__ == "__main__":
    main()
