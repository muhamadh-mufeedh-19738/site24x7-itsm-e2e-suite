"""
zlogs.py - read Zoho local logs (logs.localzoho.com) for the CMDB checks.

Uses the session saved by zlogs_from_curl.py (.zlogs_session.env, git-ignored).
Only READS logs. Cookies are never printed.

    from cmdb import zlogs
    lines = zlogs.search('message contains "CMDB_"', t_from, t_to)
"""
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SUITE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SESSION = os.path.join(SUITE, ".zlogs_session.env")
FMT = "%d/%m/%Y %H:%M:%S.000"
ERROR_MARKERS = (
    "CMDB_EX", "no legacy sender", "no legacy deletion handler", "no usable field pair",
    "CI field update call failed", "no configuration item class", "could not queue",
    "could not be classified", "could not be checked against the portal",
    "could not read", "no monitor status could be read", "unscoped mapper cleanup refused",
)


class LogsBlocked(Exception):
    """Local logs cannot be read (no session / expired)."""


def _session():
    if not os.path.isfile(SESSION):
        raise LogsBlocked("no local-logs session - run: python3 zlogs_from_curl.py")
    return json.load(open(SESSION))


def _get(url, headers):
    h = {k: v for k, v in headers.items() if k.lower() not in ("content-length", "accept-encoding")}
    h["Accept-Encoding"] = "gzip"
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _events(text):
    if "login.zl" in text[:3000] or "accounts.localzoho.com/signin" in text[:3000]:
        raise LogsBlocked("local-logs session expired - run: python3 zlogs_from_curl.py")
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            try:
                out.append(json.loads(line[5:].strip()))
            except ValueError:
                pass
    if not out:
        try:
            out = [json.loads(text)]
        except ValueError:
            raise LogsBlocked("local-logs reply was not readable")
    return out


def search(query, t_from, t_to, max_lines=2000):
    """All log lines for `query` between two epoch times. Newest first."""
    s = _session()
    u = urllib.parse.urlparse(s["url"])
    base = dict(urllib.parse.parse_qsl(u.query))
    docs, start = [], 1
    while len(docs) < max_lines:
        q = dict(base, query=f'logtype="application" and {query}',
                 fromDateTime=time.strftime(FMT, time.localtime(t_from)),
                 toDateTime=time.strftime(FMT, time.localtime(t_to)),
                 order="desc", range=f"{start}-{start + 99}")
        url = f"{u.scheme}://{u.netloc}{u.path}?{urllib.parse.urlencode(q)}"
        st, text = _get(url, s["headers"])
        if st != 200:
            raise LogsBlocked(f"local-logs search HTTP {st}")
        evs = _events(text)
        page = [d for e in evs for d in (e.get("docs") or [])]
        docs += page
        total = max([e.get("numFound") or 0 for e in evs] + [0])
        if len(page) < 100 or start + 99 >= total:
            break
        start += 100
    return [{"t": d.get("_zl_timestamp"), "time": time.strftime("%H:%M:%S", time.localtime((d.get("_zl_timestamp") or 0) / 1000)),
             "level": d.get("level"), "msg": d.get("message") or "", "grid": d.get("_zl_group_name"),
             "build": d.get("build_label"), "thread": d.get("thread_id"), "cls": (d.get("class_name") or "").split(".")[-1]}
            for d in docs]


def check_access():
    now = time.time()
    search('message contains "CMDB_TASK"', now - 900, now, max_lines=1)
    return True


def cmdb_lines(uid_prefix, grid, t_from, t_to):
    """CMDB lines of one account on one grid. uid_prefix = the account's id prefix or full user id."""
    # 1) our own lines, searched by user id (a plain "CMDB_" search gets cut off on a busy grid)
    own = [x for x in search(f'message contains "CMDB_" and message contains "user={uid_prefix}"', t_from, t_to)
           if grid is None or x["grid"] == grid]
    threads = {x["thread"] for x in own}
    # 2) lines without a user id (tool replies, errors, totals) that ran on our threads
    extra = []
    if threads:
        for q in ('message contains "CMDB_RSP"', 'message contains "CMDB_EX"', 'message contains "Total Time taken"',
                  'level="SEVERE" and message contains "CMDB"'):
            try:
                extra += [x for x in search(q, t_from, t_to) if x["thread"] in threads and (grid is None or x["grid"] == grid)]
            except LogsBlocked:
                raise
            except Exception:  # noqa: BLE001 - one bad sub-query must not hide the rest
                pass
    # thread ids are reused by other accounts' jobs: keep a thread line only if it names OUR account,
    # or names no account and ran within 120 s of one of our own lines on that thread
    own_t = {}
    for x in own:
        own_t.setdefault(x["thread"], []).append((x["t"] or 0) / 1000)

    def ours(x):
        ids = re.findall(r'(?:AccountId(?:&quot;|")?\s*:\s*|user=)(\d{10,})', x["msg"])
        if ids:
            return any(i.startswith(uid_prefix) or uid_prefix.startswith(i) for i in ids)
        t = (x["t"] or 0) / 1000
        return any(abs(t - o) <= 120 for o in own_t.get(x["thread"], []))
    extra = [x for x in extra if ours(x)]
    seen, out = set(), []
    for x in own + extra:
        k = (x["t"], x["msg"][:80])
        if k not in seen:
            seen.add(k)
            out.append(x)
    return sorted(out, key=lambda x: x["t"] or 0, reverse=True)


def task_started(lines, task):
    """task: CMDBNotifierTask (1066) / CMDBDeletionTask (1067) / CMDBAdditionTask (1068).
    The new sender does not always write the "started" line (10 Dec run B): a full sync ran 18:12-18:30
    (its run ends with "full sync recorded") and delta syncs ran 18:54 / 19:33 ("run opened, mode=DELTA"),
    all without a CMDB_TASK line. Those runs count too; the time given is the run's first line."""
    hits = [x for x in lines if f"CMDB_TASK : {task} started user=" in x["msg"]]
    mark = {"CMDBAdditionTask": "full sync recorded", "CMDBNotifierTask": "run opened, mode=DELTA"}.get(task)
    if mark:
        first = {}
        for x in sorted(lines, key=lambda x: x["t"]):
            r = re.search(r"\brun=([\w-]+)", x["msg"])
            if r:
                first.setdefault(r.group(1), x)
        for x in lines:
            r = re.search(r"\brun=([\w-]+)", x["msg"])
            if r and mark in x["msg"] and first[r.group(1)] not in hits:
                hits.append(first[r.group(1)])
    return sorted(hits, key=lambda x: x["t"])


def errors(lines):
    out = []
    for x in lines:
        st = re.search(r'Status(?:&quot;|")?\s*:\s*(\d+)', x["msg"])
        if st and "tpt logs jsonarray" in x["msg"]:  # integration summary line: judge by its own Status
            if not 200 <= int(st.group(1)) < 300:
                out.append(x)
        elif x["level"] == "SEVERE" or any(m in x["msg"] for m in ERROR_MARKERS):
            out.append(x)
    return out


def responses(lines):
    """CMDB_RSP : <code> <body> lines -> [(code, text)]"""
    out = []
    for x in lines:
        m = re.match(r"CMDB_RSP :\s*(\d+)\s*(.*)", x["msg"], re.S)
        if m:
            out.append((int(m.group(1)), m.group(2)[:300]))
    return out


def find_user_id(uid_prefix, grid, t_from, t_to):
    for x in search(f'message contains "user={uid_prefix}"', t_from, t_to, max_lines=200):
        if x["grid"] == grid:
            m = re.search(r"user=(\d+)", x["msg"])
            if m and m.group(1).startswith(uid_prefix):
                return m.group(1)
    return None
