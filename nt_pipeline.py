#!/usr/bin/env python3
"""
nt_pipeline.py - Notification Template (NT) test for SDP OD, ServiceNow
Incident, ServiceNow Events, HaloITSM and Freshservice.

Run it through itsm.py so the ACCOUNT / GRID environment is set:
    python3 itsm.py -a automation -g integrations-qa --nt \
        --nt-integrations sdp,snow,snowev,halo,fs --nt-level full

Every run checks TWO templates per integration:
  New       "QA NT New - <integration> - <run>": created, tested, deleted.
  Existing  "QA NT Existing - <integration>": created once, kept on the
            account, tested on every run (catches a build that breaks
            templates saved earlier).

It only ever touches items named "QA NT ...": 3 monitors, their threshold
and notification profiles, the "QA NT ServiceNow Events" integration and
the templates. The account's own integrations (SDP OD, ServiceNow, Halo,
Freshservice) are only used as the place tickets go.

Output: accounts/<acct>/nt_results.json, then nt_report.py makes the HTML.
Exit 0 = all PASS, 1 = only known defects / info, 2 = new DEFECT, BLOCKED
or NOT RUN.
"""
import argparse
import copy
import json
import os
import random
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

import nt_cases as C
import nt_lib as N
import stage2b_cycle as S2

HERE = os.path.dirname(os.path.abspath(__file__))
ACCOUNT = N.env("S247_ACCOUNT", "default")
ADIR = os.path.join(HERE, "accounts", ACCOUNT)
GNAME = N.env("S247_GRID_NAME", "grid")
ASSETS = os.path.join(N.env("NT_STATE_DIR") or ADIR, f"nt_assets.{ACCOUNT}.{GNAME}.json")
OUT = os.path.join(ADIR, "nt_results.json")
LOG_LOCK = threading.Lock()


def log(m=""):
    with LOG_LOCK:
        print(f"{datetime.now():%H:%M:%S} {m}", flush=True)


# ===================================================== integrations ======
DEF = {
    "sdp":    {"type": 4,  "label": "SDP OD",              "tool": "sdp",
               "title": "subject", "desc": "description"},
    "snow":   {"type": 11, "label": "ServiceNow Incident", "tool": "snow",
               "title": "short_description", "desc": "description"},
    "snowev": {"type": 11, "label": "ServiceNow Events",   "tool": "snow",
               "title": None, "desc": "description"},
    "halo":   {"type": 43, "label": "HaloITSM",            "tool": "halo",
               "title": "summary", "desc": "details"},
    "fs":     {"type": 22, "label": "Freshservice",        "tool": "fs",
               "title": "subject", "desc": "description"},
    # optional (trial): only tested when asked for with --nt-integrations glpi
    "glpi":   {"type": 51, "label": "GLPI",                "tool": "glpi",
               "title": "name", "desc": "content"},
}
EVENTS_NAME = "QA NT ServiceNow Events"
INCIDENT_NAME = "QA NT ServiceNow Incident"
# Website the QA NT monitors watch. It used to be copied from the source
# monitor (thehindu.com), which answered "This url is forbidden" on its own
# during J9 (8 Dec) and sent real DOWN alerts in the middle of the sequence
# cases. example.com is a small page kept for exactly this kind of use.
MONITOR_URL = N.env("NT_MONITOR_URL", "https://www.example.com")
HTML_TOOLS = {"sdp", "halo", "fs", "glpi"}
IGNORE_TYPES = {51}   # 51 = GLPI (trial only, not in the pipeline)

PLACEHOLDERS = [
    "MONITORNAME", "STATUS", "INCIDENT_TIME", "INCIDENT_REASON",
    "INCIDENT_DETAILS", "MONITORTYPE", "POLLFREQUENCY", "MONITORURL",
    "FAILED_LOCATIONS", "TAGS", "FAILED_CHILD_RESOURCE",
    "MONITOR_DASHBOARD_LINK", "MONITOR_GROUPNAME", "OUTAGE_TIME_UNIX_FORMAT",
    "CHILDNAME", "RECENT_EVENTS", "RCA_LINK", "OUTAGE_DURATION", "ALERT_TIME",
    "ALERT_TIME_IN_TEXT", "ALARM_CATEGORY", "ATTRIBUTE_NAMES",
    "STATUS_CHANGE_ATTRIBUTES", "LOCATION_REGION", "COUNTRY_REGION",
    "DOWN_LOCATIONS"]
SPECIAL = 'Quotes: say "hi", it\'s, A & B'
ACCENT = "Accents: ünïcödé"


def label_of(p):
    return p.replace("_", " ").title()


def description(marker, extra=""):
    blocks = [f"[{marker}] Notification Template check"]
    for p in PLACEHOLDERS:
        blocks.append(f"{label_of(p)}\n${p}")
    lines = ["Monitor: $MONITORNAME", "Status: $STATUS",
             "Reason: $INCIDENT_REASON", "IPv4: $IPv4", SPECIAL]
    if extra:
        lines.append(extra)
    return "\n\n".join(blocks) + "\n\n" + "\n".join(lines)


# ========================================================== results ======
RANK = {"PASS": 0, "INFO": 1, "KNOWN": 2, "INCONCLUSIVE": 3, "BLOCKED": 4,
        "DEFECT": 5}


class Results:
    def __init__(self, meta):
        self.lock = threading.Lock()
        self.rows = {}
        self.meta = meta
        self.events = []

    def put(self, cid, integ, status, detail, ticket=None, evidence=None):
        if status == "INFO":
            # 9 Dec: every case is Pass or Defect only. An INFO line only
            # recorded what happened with nothing wrong found, so it is a Pass
            status = "PASS"
        down = TOOL_DOWN.get((DEF.get(integ) or {}).get("tool"))
        if status == "DEFECT" and down:
            status = "BLOCKED"
            detail = f"{detail} | not a product result: {down}"
        if (cid, integ) in C.KNOWN and status == "DEFECT":
            status = "KNOWN"
            detail = f"{detail} | known: {C.KNOWN[(cid, integ)]}"
        if (cid, integ) in C.NOT_A_BUG and status == "DEFECT":
            status = "PASS"
            detail = f"{detail} | checked by QA, not a bug: {C.NOT_A_BUG[(cid, integ)]}"
        with self.lock:
            r = self.rows.setdefault((cid, integ), {
                "id": cid, "integ": integ, "status": status, "details": [],
                "tickets": [], "evidence": []})
            if RANK[status] > RANK[r["status"]]:
                r["status"] = status
            r["details"].append(f"[{status}] {detail}")
            if ticket and str(ticket) not in r["tickets"]:
                r["tickets"].append(str(ticket))
            if evidence:
                r["evidence"].append(evidence)
            self.save()
        log(f"  {status:<12} {cid:<12} {integ:<7} {detail[:150]}")

    def save(self):
        data = {"meta": self.meta, "events": self.events,
                "results": list(self.rows.values())}
        tmp = OUT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, default=str)
        os.replace(tmp, OUT)

    def note(self, text):
        with self.lock:
            self.events.append(f"{datetime.now():%H:%M:%S} {text}")
        log(text)


# ============================================================ context ====
class It:
    """One integration under test."""

    def __init__(self, key, svc, td, hidden, tool):
        self.key, self.svc, self.td, self.hidden, self.tool = key, svc, td, hidden, tool
        d = DEF[key]
        self.type, self.label = d["type"], d["label"]
        self.title, self.desc = d["title"], d["desc"]
        self.svc_id = str(svc["service_id"])
        self.svc_name = svc.get("name")

    def fields(self):
        return {f["name"]: f for f in self.td.get("defaultFields") or []}

    def opts(self, name):
        f = self.fields().get(name)
        if not f:
            return []
        return [o for o in N.leaf_values(f.get("allowedValues"))
                if N.norm(o.get("value")) not in ("", "-- none --", "none")]

    def body(self, name, cfg, desc="Created by the NT pipeline. Safe to delete."):
        return {"template_name": name, "description": desc,
                "thirdparty_type": int(self.type),
                "thirdparty_service_id": [self.svc_id], "config_json": cfg}

    def cfg(self, values, mapping=None, additional=None, custom_default=None):
        return N.build_config(self.td, values, mapping=mapping,
                              additional=additional, hidden_template=self.hidden,
                              itsm_type=self.type, custom_default=custom_default)


class Ctx:
    def __init__(self, args):
        self.args = args
        self.s = N.S247(log)
        self.full = args.level == "full"
        build = N.env("BUILD_NUMBER")
        self.run = (f"J{build}" if build else "L" + datetime.now().strftime("%m%d%H%M"))
        self.started = N.now_utc()
        self.its = {}
        self.assets = {}
        self.res = Results({
            "account": ACCOUNT, "grid": GNAME, "grid_url": self.s.grid,
            "level": args.level, "run": self.run,
            "integrations": args.integrations,
            "started": datetime.now().isoformat(timespec="seconds"),
            "job": N.env("JOB_NAME", "local run"), "build": N.env("BUILD_NUMBER"),
            "build_url": N.env("BUILD_URL")})
        self.tools = {"sdp": N.SDP(), "snow": N.ServiceNow(), "halo": N.Halo(),
                      "fs": N.Freshservice(), "glpi": N.Glpi()}

    def tool(self, it):
        return self.tools[DEF[it.key]["tool"]]

    def mark(self, it, tag):
        return f"NT{self.run}{it.key.upper()}{tag}"


# ======================================================== value picks ====
def resolve(it, field, value, out=None):
    """Assignment {field: value, parents...} that makes `value` valid,
    following dependentValues. An empty parent list = parent must be empty."""
    out = dict(out or {})
    out[field] = value
    f = it.fields().get(field) or {}
    opt = next((o for o in N.leaf_values(f.get("allowedValues"))
                if str(o.get("value")) == str(value)), {})
    for parent, vals in (opt.get("dependentValues") or {}).items():
        if parent in out:
            continue
        if not vals:
            out[parent] = ""
            continue
        pv = vals[0]
        out = resolve(it, parent, pv, out)
    return out


def families(it):
    """Dependency families: [[field, ...], ...] parents first."""
    fs = it.fields()
    parent = {n: (f.get("dependentOn") or []) for n, f in fs.items()}
    fam = {}

    def root(n, seen=()):
        ps = [p for p in parent.get(n, []) if p in fs and p not in seen]
        return root(ps[0], seen + (n,)) if ps else n
    for n in fs:
        if parent.get(n) or any(n in v for v in parent.values()):
            fam.setdefault(root(n), []).append(n)
    out = []
    for r, members in fam.items():
        members = sorted(set(members), key=lambda m: len(parent.get(m, [])))
        out.append(members)
    return out


def pick(it, name, prefer=None):
    o = it.opts(name)
    if not o:
        return None
    if prefer:
        for want in prefer:
            for x in o:
                if N.norm(x.get("label")) == N.norm(want) or N.norm(x.get("value")) == N.norm(want):
                    return x.get("value")
    return o[0].get("value")


def deepest_chain(it, fam):
    """First option of the deepest member that resolves its parents."""
    for member in reversed(fam):
        for o in it.opts(member):
            a = resolve(it, member, o.get("value"))
            if all(a.get(p) for p in fam if p in a):
                return a
    return {}


def out_values(it, group, field):
    for a in N.group_outputs(it.td, group):
        if a.get("name") == field:
            return [x for x in (a.get("allowedValues") or [])
                    if N.norm(x.get("value")) not in ("", "-- none --", "none")]
    return []


def mapping_for(it, variant="A"):
    """Status mapping rows for down / trouble / critical."""
    m = {}
    shift = 1 if variant == "E" else 0
    prefer = {("sdp", "priority"): ["High", "Medium", "Low"],
              ("snow", "severity"): ["1", "2", "3"],
              ("snowev", "severity"): ["Critical", "Minor", "Major"]}
    for g in it.td.get("customFields") or []:
        gname = g["name"]
        if it.key == "snow" and gname == "priority":
            continue        # ServiceNow computes priority from urgency x impact
        rows = []
        for i, st in enumerate(("down", "trouble", "critical")):
            outs = {}
            for a in N.group_outputs(it.td, gname):
                vals = out_values(it, gname, a["name"])
                if not vals:
                    continue
                pref = prefer.get((it.key, a["name"]))
                choice = None
                if pref:
                    want = pref[(i + shift) % len(pref)]
                    choice = next((v["value"] for v in vals if
                                   N.norm(v.get("label")).startswith(N.norm(want)) or
                                   N.norm(v.get("value")) == N.norm(want)), None)
                if choice is None:
                    choice = vals[(i + shift) % len(vals)]["value"]
                outs[a["name"]] = choice
            rows.append((st, outs))
        m[gname] = rows
    return m


def rich_values(it, marker, variant="A"):
    v = {}
    if it.title:
        prefix = "[NT-EDITED] " if variant == "E" else ""
        v[it.title] = f"{prefix}[{marker}] $MONITORNAME is $STATUS"
    extra = "EDITED-V2" if variant == "E" else ""
    v[it.desc] = description(marker, extra)
    fs = it.fields()
    k = it.key
    if k == "sdp":
        for fam in families(it):
            if "category" in fam:
                v.update(deepest_chain(it, fam))
    elif k == "snow":
        cat = pick(it, "category", ["software" if variant == "E" else "network"])
        v["category"] = cat
        sub = next((o["value"] for o in it.opts("subcategory")
                    if cat in ((o.get("dependentValues") or {}).get("category") or [])), None)
        if sub:
            v["subcategory"] = sub
        v["urgency"] = pick(it, "urgency", ["2"])
        v["impact"] = pick(it, "impact", ["2"])
    elif k == "snowev":
        for n, f in fs.items():
            if n == it.desc:
                continue
            if n in ("resource",):
                v[n] = "$MONITORNAME"
            elif n in ("node",):
                v[n] = "$MONITORURL"
            elif n in ("metric_name",):
                v[n] = "Response Time"
            elif n in ("type",) and f.get("fieldType") != "dropdown":
                v[n] = "Site24x7 Website"
            elif f.get("fieldType") == "dropdown" and it.opts(n):
                v[n] = it.opts(n)[0]["value"]
            elif f.get("mandatory"):
                v[n] = f"NT {n}"
    elif k == "glpi":
        for n in ("type", "itilcategories_id"):
            if it.opts(n):
                v[n] = it.opts(n)[-1 if variant == "E" else 0]["value"]
    elif k == "halo":
        if "category_1" in fs:
            v["category_1"] = pick(it, "category_1")
    elif k == "fs":
        v["type"] = "Service Request"   # Incident lets the FS priority matrix override
        v["status"] = pick(it, "status", ["2", "Open"])
        if it.opts("source"):
            v["source"] = it.opts("source")[0]["value"]
        if it.opts("department_id"):
            v["department_id"] = it.opts("department_id")[0]["value"]
        if it.opts("group_id"):
            v["group_id"] = it.opts("group_id")[-1 if variant == "E" else 0]["value"]
        for fam in families(it):
            if "category" in fam:
                v.update(deepest_chain(it, fam))
    return {a: b for a, b in v.items() if b not in (None, "")}


def minimal_values(it, marker):
    v = {}
    for n, f in it.fields().items():
        if f.get("mandatory"):
            if f.get("fieldType") == "dropdown":
                v[n] = pick(it, n, ["2", "Open"] if n == "status" else None)
            else:
                v[n] = f"[{marker}] $MONITORNAME is $STATUS"
    if it.title:
        v[it.title] = f"[{marker}] $MONITORNAME is $STATUS"
    if not v:
        v[it.desc] = f"[{marker}] $MONITORNAME is $STATUS"
    if it.key == "fs":
        v.setdefault("type", "Service Request")
    return v


# ============================================================ tickets ====
def ticket_text(it, t):
    k = it.key
    if k == "snowev":
        return " ".join(str(t.get(x, "")) for x in ("description", "resource", "node",
                                                     "type", "metric_name", "source"))
    title = str(t.get(it.title) or "")
    desc = t.get(it.desc)
    if k == "fs":
        desc = t.get("description_text") or desc
    if k == "sdp" and isinstance(desc, dict):
        desc = desc.get("value")
    return title + "\n" + str(desc or "")


SEEN = {}
NOTE_BASE = {}
SEEN_LOCK = threading.Lock()
# tool -> reason, while that tool cannot be read (e.g. ServiceNow hibernating):
# a 'no ticket' found then is BLOCKED (tool down), never a product DEFECT.
TOOL_DOWN = {}


def row_id(row):
    return str(row.get("sys_id") or row.get("id"))


def remember(it, marker, rows):
    with SEEN_LOCK:
        SEEN.setdefault((it.key, marker), set()).update(row_id(r) for r in rows)


def wait_tickets(ctx, it, marker, since, want=1, timeout=330, events=False, fresh=False):
    """fresh=True: ignore tickets / events an earlier state already used."""
    tool = ctx.tool(it)
    deadline = time.time() + timeout
    rows = []
    while True:
        try:
            rows = tool.find_events(marker, since) if events else tool.find(marker, since)
        except N.ToolError as e:
            log(f"    {it.key}: tool read error: {e}")
            if "hibernat" in str(e).lower():
                TOOL_DOWN[DEF[it.key]["tool"]] = str(e)[:140]
            rows = []
        else:
            TOOL_DOWN.pop(DEF[it.key]["tool"], None)
        if fresh:
            with SEEN_LOCK:
                old = SEEN.get((it.key, marker), set())
            rows = [r for r in rows if row_id(r) not in old]
        if len(rows) >= want or time.time() > deadline:
            return rows
        time.sleep(20)


def full_ticket(ctx, it, row):
    tool = ctx.tool(it)
    if it.key == "snowev":
        return row
    tid = row.get("sys_id") if it.key == "snow" else row.get("id")
    try:
        return tool.ticket(tid) or row
    except N.ToolError:
        return row


def ref(ctx, it, t):
    if it.key == "snowev":
        return f"event {str(t.get('sys_id'))[:8]}"
    return str(ctx.tool(it).ref(t))


def field_of(it, t, f):
    """A field's value on a ticket. Freshservice keeps custom fields in a
    custom_fields object; HaloITSM keeps them in a customfields list of
    {name, value} rows."""
    got = t.get(f)
    if got is None and it.key == "fs":
        got = (t.get("custom_fields") or {}).get(f)
    if got is None and it.key == "halo":
        row = next((x for x in t.get("customfields") or []
                    if isinstance(x, dict) and x.get("name") == f), None)
        if row:
            got = row.get("value")
    return got


def check_values(it, t, values, mapping=None, state=None):
    """Field-by-field compare of a ticket with what the template set."""
    bad, good = [], []
    skip = {it.title, it.desc, "assets"}
    for f, exp in (values or {}).items():
        if f in skip or exp in ("", None) or "$" in str(exp):
            continue
        if it.key == "snow" and f == "priority":
            continue        # ServiceNow computes priority from impact x urgency
        got = field_of(it, t, f)
        lab = next((o.get("label") for o in it.opts(f) if str(o.get("value")) == str(exp)), None)
        (good if N.same(got, exp, lab) else bad).append(
            f"{f}: expected {lab or exp}, got {N.candidates(got)[:2] or 'empty'}")
    if mapping and state in ("down", "trouble", "critical"):
        for gname, rows in mapping.items():
            for st, outs in rows:
                if st != state:
                    continue
                for f, exp in outs.items():
                    if f in ("attribute_groups",):
                        continue
                    if it.key == "snow" and f == "priority":
                        continue        # ServiceNow computes priority from impact x urgency
                    got = field_of(it, t, f)
                    lab = next((x.get("label") for x in out_values(it, gname, f)
                                if str(x.get("value")) == str(exp)), None)
                    (good if N.same(got, exp, lab) else bad).append(
                        f"{state} {f}: expected {lab or exp}, got {N.candidates(got)[:2] or 'empty'}")
    return good, bad


def check_text(ctx, it, t, marker, mon_name, state_word):
    """Placeholders, block order, every free-text line, special characters.
    Blocks whose value is empty for this alert are listed, not failed."""
    raw = ticket_text(it, t)
    shown = N.strip_html(raw) if it.key in HTML_TOOLS else raw
    issues = N.text_issues(shown, plain_expected=it.key not in HTML_TOOLS)
    if "$IPv4" in shown:
        issues.append("$IPv4 not replaced")
    if mon_name and mon_name not in shown:
        issues.append("monitor name missing")
    pos, out_of_order, missing_blocks = -1, [], []
    for p in PLACEHOLDERS:
        lab = label_of(p)
        i = shown.find(lab + "\n", pos + 1)
        if i < 0:
            missing_blocks.append(lab)
            continue
        if i < pos:
            out_of_order.append(lab)
        pos = i
    free = {"Monitor line": "Monitor: " + (mon_name or ""), "Status line": "Status: ",
            "Reason line": "Reason: ", "IPv4 line": "IPv4: ", "Quotes line": "Quotes: "}
    free_missing = [k for k, v in free.items() if v not in shown]
    special = {"quotes": 'say "hi", it\'s, A & B' in shown}
    return {"issues": issues, "order_ok": not out_of_order, "out_of_order": out_of_order,
            "missing_blocks": missing_blocks, "free_ok": not free_missing,
            "free_missing": free_missing, "special": special, "marker": marker in shown,
            "dup_first_line": shown.count(f"[{marker}] Notification Template check") > 1,
            "text": shown[:4000]}


def foreign_markers(ctx, it, text):
    """Markers of OTHER integrations in this ticket (template leak)."""
    out = []
    for k, other in ctx.its.items():
        if k == it.key or (k, it.key) in (("snow", "snowev"), ("snowev", "snow")):
            continue
        if f"NT{ctx.run}{k.upper()}" in text:
            out.append(other.label)
    return out


def alert_rows(ctx, mon, since):
    try:
        return ctx.s.alert_log(mon["mid"], since)
    except Exception as e:  # noqa: BLE001
        log(f"    alert log read failed: {e}")
        return []


def alert_check(ctx, it, rows, state):
    mine = [r for r in rows if r["to"] == it.svc_name]
    failed = [r for r in mine if r["message"].lstrip().startswith("(Failed)")
              or "error" in r["message"].lower()[:40]]
    return mine, failed


# ============================================================ monitors ===
def drive(ctx, mon, state, how="rt"):
    s = ctx.s
    c, body = s.monitor(mon["mid"])
    if not body:
        return False, f"monitor unreadable (HTTP {c})"
    page_kw = mon["page_kw"]
    if state == "up":
        okr, _ = s.set_rt(mon["tp"], "up")
        body["unmatching_keyword"] = {"severity": 0, "value": S2.up_keyword(page_kw)}
        s.put_monitor(mon["mid"], body)
    elif how == "kw":
        s.set_rt(mon["tp"], "up")
        body["unmatching_keyword"] = {"severity": 0 if state == "down" else 2,
                                      "value": page_kw}
        c, b = s.put_monitor(mon["mid"], body)
        if c not in (200, 201):
            return False, f"keyword PUT HTTP {c}"
    else:
        body["unmatching_keyword"] = {"severity": 0, "value": S2.up_keyword(page_kw)}
        s.put_monitor(mon["mid"], body)
        ok, d = s.set_rt(mon["tp"], state)
        if not ok:
            return False, f"threshold PUT {d}"
    reached, last, waited = s.wait_state(mon["mid"], state)
    ctx.res.note(f"{mon['name']}: {state.upper()} {'reached' if reached else 'NOT reached'}"
                 f" ({how}, {waited}s, last {last})")
    return reached, f"{last} after {waited}s"


# ============================================================== setup ====
def load_assets():
    try:
        with open(ASSETS, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_assets(a):
    with open(ASSETS, "w", encoding="utf-8") as fh:
        json.dump(a, fh, indent=1)


def source_monitor(ctx):
    sid = N.env("NT_SOURCE_MONITOR")
    if not sid:
        try:
            with open(os.path.join(ADIR, "allowlist.json"), encoding="utf-8") as fh:
                ids = json.load(fh).get("monitor_ids") or []
            sid = ids[0] if ids else ""
        except (OSError, ValueError):
            sid = ""
    if not sid:
        raise RuntimeError("no source monitor: set NT_SOURCE_MONITOR or fill allowlist.json")
    c, m = ctx.s.monitor(sid)
    if not m:
        raise RuntimeError(f"source monitor {sid} unreadable (HTTP {c})")
    return m


def ensure_monitor(ctx, role, src):
    """QA NT monitor + its own threshold and notification profile."""
    s, a = ctx.s, ctx.assets.setdefault("monitors", {})
    name = f"QA NT Monitor {role.title()}"
    url = MONITOR_URL
    cur = a.get(role)
    if cur:
        c, m = s.monitor(cur["mid"])
        if m and cur.get("url") == url:
            return cur
        if m:
            log(f"  {name}: website changes from {cur.get('url')} to {url}, updating the monitor")
        else:
            log(f"  {name}: saved id {cur['mid']} is gone, creating again")
    # threshold profile (reused by name if an earlier run made it)
    tp_name = f"QA NT RT {role.title()}"
    c, b = s.o("GET", "/api/threshold_profiles")
    tpid = next((x["profile_id"] for x in b.get("data") or [] if x.get("profile_name") == tp_name), None)
    if not tpid:
        c, b = s.o("GET", f"/api/threshold_profiles/{src['threshold_profile_id']}")
        tp = copy.deepcopy(b.get("data") or {})
        tp.pop("profile_id", None)
        tp["profile_name"] = tp_name
        c, b = s.o("POST", "/api/threshold_profiles", tp)
        tpid = (b.get("data") or {}).get("profile_id")
        if not tpid:
            raise RuntimeError(f"threshold profile create failed (HTTP {c}): {str(b)[:200]}")
    s.set_rt(tpid, "up")
    # notification profile (reused by name)
    np_name = f"QA NT Profile {role.title()}"
    npid = next((x["profile_id"] for x in s.profiles() if x.get("profile_name") == np_name), None)
    if not npid:
        body = {"profile_name": np_name, "rca_needed": False,
                "notify_after_executing_actions": False, "suppress_automation": False,
                "alert_setting": 0, "event_based_alert": False, "template_id": "0",
                "notificationTemplates": [],
                "notification_delay_configuration": [
                    {"notification_delay": 1, "business_hours_id": "-1", "status": 0}],
                "persistent_alert_configuration": [],
                "alert_configuration": [
                    {"notification_medium": [1], "business_hours_id": "-1", "status": -1}],
                "escalation_configuration": {"escalation_levels": []}}
        c, b = s.w("POST", "/notification_profiles", body)
        npid = (b.get("data") or {}).get("profile_id")
        if not npid:
            raise RuntimeError(f"notification profile create failed (HTTP {c}): {str(b)[:200]}")
    page_kw = S2.derive_keyword(url) or "example"
    mb = {"display_name": name, "type": "URL", "website": url,
          "check_frequency": "1", "timeout": 30, "http_method": "G",
          "http_protocol": "H1.1", "ssl_protocol": "Auto", "use_ipv6": False,
          "follow_redirect": True, "match_case": False, "ignore_cert_err": True,
          "unmatching_keyword": {"severity": 0, "value": S2.up_keyword(page_kw)},
          "notification_profile_id": npid, "threshold_profile_id": tpid,
          "location_profile_id": src.get("location_profile_id"),
          "user_group_ids": src.get("user_group_ids")}
    c, b = s.o("GET", "/api/monitors")
    mid = next((x["monitor_id"] for x in b.get("data") or [] if x.get("display_name") == name), None)
    if mid:
        c, b = s.o("PUT", f"/api/monitors/{mid}", mb)
    else:
        c, b = s.o("POST", "/api/monitors", mb)
        mid = (b.get("data") or {}).get("monitor_id")
    if not mid:
        raise RuntimeError(f"monitor create failed (HTTP {c}): {str(b)[:200]}")
    a[role] = {"mid": str(mid), "name": name, "tp": str(tpid), "np": str(npid),
               "page_kw": page_kw, "url": url}
    save_assets(ctx.assets)
    ctx.res.note(f"ready: {name} ({mid}), threshold {tpid}, profile {npid}")
    return a[role]


def ensure_events_integration(ctx, services, name=EVENTS_NAME, api_type=2):
    """Own ServiceNow integrations (Events, and Incident) limited to the QA NT
    monitors. The sanity job deletes and re-adds 'ServiceNow Automation'
    every run, and the server deletes its templates with it, so the existing
    template must live on an integration nobody else touches."""
    s = ctx.s
    EVN = name
    mids = [m["mid"] for m in ctx.assets["monitors"].values()]
    ev = [x for x in services if x.get("name") == EVN]
    inc = [x for x in services if int(x.get("type") or 0) == 11
           and str(x.get("is_incident_api")) == "1" and x.get("name") not in (EVENTS_NAME, INCIDENT_NAME)]
    if not inc:
        raise RuntimeError("no ServiceNow Incident integration to copy settings from")
    if ev:
        sid = ev[0]["service_id"]
        c, b = s.w("GET", f"/integration/service_now/{sid}")
        d = b.get("data") or {}
        if sorted(map(str, d.get("monitors") or [])) != sorted(mids) or str(d.get("is_incident_api")) != str(api_type):
            body = {k: v for k, v in d.items() if k not in ("service_id", "service_status", "is_edit_allowed")}
            body.update({"is_incident_api": api_type, "selection_type": 2, "monitors": mids})
            s.w("PUT", f"/integration/service_now/{sid}", body)
        return str(sid)
    c, b = s.w("GET", f"/integration/service_now/{inc[0]['service_id']}")
    d = b.get("data") or {}
    body = {k: v for k, v in d.items() if k not in ("service_id", "service_status", "is_edit_allowed", "type")}
    body.update({"name": EVN, "is_incident_api": api_type, "selection_type": 2,
                 "monitors": mids, "down_alert": True, "trouble_alert": True,
                 "critical_alert": True})
    c, b = s.w("POST", "/integration/service_now", body)
    sid = (b.get("data") or {}).get("service_id")
    if not sid:
        raise RuntimeError(f"could not add {EVN} (HTTP {c}): {b.get('message')}")
    ctx.res.note(f"created integration {EVN} ({sid}), {'Events' if api_type == 2 else 'Incident'} mode, QA NT monitors only")
    return str(sid)


def pick_service(services, key):
    want = N.env(f"NT_SERVICE_{key.upper()}")
    t = DEF[key]["type"]
    cands = [x for x in services if int(x.get("type") or 0) == t]
    if key == "snow":
        cands = [x for x in cands if x.get("name") == INCIDENT_NAME] or \
            [x for x in cands if str(x.get("is_incident_api")) == "1" and x.get("name") != EVENTS_NAME]
    if key == "snowev":
        cands = [x for x in cands if x.get("name") == EVENTS_NAME]
    if want:
        cands = [x for x in cands if want in (str(x.get("service_id")), x.get("name"))]
    cands.sort(key=lambda x: (str(x.get("name", "")).startswith("QA NT") and key != "snowev",
                              str(x.get("name"))))
    return cands[0] if cands else None


def load_form(ctx, key, svc):
    s = ctx.s
    sid = str(svc["service_id"])
    hidden = None
    if DEF[key]["type"] in (4, 43):
        c, tps, b = s.fetch_templates(sid)
        if not tps:
            return None, None, f"fetch_templates gave nothing (HTTP {c}: {b.get('message')})"
        pref = "Default Request" if key == "sdp" else "Incident"
        tp = next((x for x in tps if x.get("name") == pref), tps[0])
        hidden = (tp["id"], tp["name"])
        c, td, b = s.template_details(sid, f"ID-{tp['id']}", sid)
    else:
        c, td, b = s.template_details(sid, sid)
    if not td.get("defaultFields"):
        return None, hidden, f"form fields did not load (HTTP {c}: {b.get('message')})"
    return td, hidden, ""


def coverage_guard(ctx, services):
    """Warn when the account has an integration whose template form loads
    but that this pipeline does not cover yet (a new NT integration)."""
    # IGNORE_TYPES: integrations left out of the pipeline on purpose (GLPI was a
    # one-time trial, 29 Nov), so the safety net does not flag them every run.
    covered = {DEF[k]["type"] for k in DEF} | IGNORE_TYPES
    seen, found = set(), []
    for x in services:
        t = int(x.get("type") or 0)
        if t in covered or t in seen:
            continue
        seen.add(t)
        sid = str(x["service_id"])
        try:
            c, td, b = ctx.s.template_details(sid, sid)
            if not td.get("defaultFields"):
                c, tps, b = ctx.s.fetch_templates(sid)
                if tps:
                    c, td, b = ctx.s.template_details(sid, f"ID-{tps[0]['id']}", sid)
        except Exception:  # noqa: BLE001
            td = {}
        if td.get("defaultFields"):
            found.append(f"{x.get('name')} (type {t})")
    ctx.res.meta["uncovered"] = found
    if found:
        ctx.res.note("NEW: integrations with Notification Template support that this pipeline "
                     "does not cover yet: " + ", ".join(found))


def setup(ctx):
    s = ctx.s
    ctx.assets = load_assets()
    ctx.res.note(f"run {ctx.run}: account {ACCOUNT}, grid {GNAME}, level {ctx.args.level}")
    src = source_monitor(ctx)
    for role in ("new", "existing", "values"):
        ensure_monitor(ctx, role, src)
    code_leftovers(ctx)
    services = s.services()
    coverage_guard(ctx, services)
    if "snowev" in ctx.args.integrations:
        ensure_events_integration(ctx, services)
        services = s.services()
    if "snow" in ctx.args.integrations:
        ensure_events_integration(ctx, services, INCIDENT_NAME, 1)
        services = s.services()
    for key in ctx.args.integrations:
        tool = ctx.tools[DEF[key]["tool"]]
        if not tool.configured():
            block_all(ctx, key, f"{DEF[key]['label']} credentials are not in this account's .itsm.env")
            continue
        ok, why = tool.connect()
        if not ok:
            block_all(ctx, key, f"{DEF[key]['label']} not reachable: {why}")
            continue
        svc = pick_service(services, key)
        if not svc:
            block_all(ctx, key, f"no {DEF[key]['label']} integration on this account")
            continue
        td, hidden, why = load_form(ctx, key, svc)
        if not td:
            block_all(ctx, key, f"{DEF[key]['label']}: {why}")
            continue
        ctx.its[key] = It(key, svc, td, hidden, tool)
        ctx.res.note(f"{DEF[key]['label']}: integration '{svc.get('name')}' ({svc['service_id']}), "
                     f"{len(td.get('defaultFields') or [])} fields, "
                     f"{len(td.get('customFields') or [])} mapping groups, "
                     f"{len(td.get('additionalFields') or [])} additional")
    # monitors must be polling and UP before anything relies on them
    for role, mon in ctx.assets["monitors"].items():
        ok, d = drive(ctx, mon, "up")
        if not ok:
            raise RuntimeError(f"{mon['name']} is not UP / not polling ({d}). Nothing was tested.")
    ctx.res.meta["integration_names"] = {k: it.svc_name for k, it in ctx.its.items()}
    ctx.res.meta["monitors"] = {r: m["name"] for r, m in ctx.assets["monitors"].items()}


def block_all(ctx, key, why):
    for c in C.CASES:
        if C.applies(c, key):
            ctx.res.put(c[0], key, "BLOCKED", why)


# ===================================================== static checks =====
def form_checks(ctx):
    r = ctx.res
    for key, it in ctx.its.items():
        names = set(it.fields())
        groups = {g["name"] for g in it.td.get("customFields") or []}
        if key == "fs":
            want = {"subject", "type", "source", "status", "group_id", "responder_id",
                    "department_id", "category", "sub_category", "item_category", "description"}
            miss = want - names
            r.put("NT_FS_001", key, "PASS" if not miss and {"urgency", "impact", "priority"} <= groups else "DEFECT",
                  f"fields {len(names)}; missing {sorted(miss) or 'none'}; mapping {sorted(groups)}")
            fs_form_checks(ctx, it)
        if key == "snowev":
            sev = []
            for g in it.td.get("customFields") or []:
                for a in N.group_outputs(it.td, g["name"]):
                    if a["name"] == "severity":
                        sev = [x.get("label") for x in a.get("allowedValues") or []]
            want = {"type", "resource", "node", "description", "metric_name"}
            miss = want - names
            wsev = {"critical", "major", "minor", "warning", "ok", "clear"}
            got = {N.norm(x).split(" - ")[-1] for x in sev}
            r.put("NT_EVT_001", key, "PASS" if not miss and wsev <= got else "DEFECT",
                  f"fields {sorted(names)}; missing {sorted(miss) or 'none'}; severity values {sev}")
        if key == "halo":
            halo_mandatory_check(ctx, it)


def fs_form_checks(ctx, it):
    r, fs = ctx.res, ctx.tools["fs"]
    try:
        active = {str(a["id"]) for a in fs.agents(True)}
        inactive = {str(a["id"]): f"{a.get('first_name', '')} {a.get('last_name', '')}".strip()
                    for a in fs.agents(False)}
        offered = {str(o["value"]): o.get("label") for o in it.opts("responder_id")}
        bad = [inactive[i] or i for i in offered if i in inactive and i not in active]
        r.put("NT_FS_003", "fs", "DEFECT" if bad else "PASS",
              f"{len(offered)} agents offered; deactivated offered: {bad or 'none'}")
        groups = fs.groups()
        members = {str(g["id"]): {str(x) for x in (g.get("members") or g.get("agent_ids") or [])}
                   for g in groups}
        resp = it.fields().get("responder_id") or {}
        if "group_id" not in (resp.get("dependentOn") or []):
            r.put("NT_FS_004", "fs", "DEFECT", "Agent does not depend on Group in the form")
        else:
            wrong = []
            for o in N.leaf_values(resp.get("allowedValues")):
                dv = set(map(str, (o.get("dependentValues") or {}).get("group_id") or []))
                real = {gid for gid, m in members.items() if str(o["value"]) in m}
                if dv and dv != real:
                    wrong.append(o.get("label"))
            r.put("NT_FS_004", "fs", "DEFECT" if wrong else "PASS",
                  f"agent list follows group membership; mismatched agents: {wrong or 'none'}; "
                  f"groups with members: {sum(1 for m in members.values() if m)}")
        sub_ok = all((o.get("dependentValues") or {}).get("category") for o in it.opts("sub_category"))
        item_ok = all((o.get("dependentValues") or {}).get("sub_category") or
                      (o.get("dependentValues") or {}).get("category") for o in it.opts("item_category"))
        r.put("NT_FS_005", "fs", "PASS" if sub_ok and item_ok else "DEFECT",
              f"sub categories {len(it.opts('sub_category'))} all tied to a category: {sub_ok}; "
              f"items {len(it.opts('item_category'))} tied to a parent: {item_ok}")
        custom = [f for f in fs.form_fields() if not f.get("default_field")]
        add = it.td.get("additionalFields") or []
        r.put("NT_FS_006", "fs", "PASS" if add or not custom else "DEFECT",
              f"form offers {len(add)} additional fields; Freshservice has {len(custom)} custom "
              f"({', '.join(f.get('name') for f in custom[:6])})")
        types = [o.get("value") for o in it.opts("type")]
        okt = {"incident", "service request", "major incident"}
        extra = [t for t in types if N.norm(t) not in okt]
        if ctx.full:
            r.put("NT_FS_002", "fs", "DEFECT" if extra else "PASS",
                  f"Type offers {types}; values Freshservice rejects: {extra or 'none'} "
                  f"(confirmed again by the value sweep)")
    except N.ToolError as e:
        for cid in ("NT_FS_003", "NT_FS_004", "NT_FS_005", "NT_FS_006"):
            r.put(cid, "fs", "BLOCKED", f"Freshservice read failed: {e}")


def halo_mandatory_check(ctx, it):
    """NT_HALO_002 by experiment: a template WITHOUT each optional field is
    tested; a field Halo needs (the ticket fails without it) must be marked
    mandatory in the form. 19-27 Nov: Halo rejects tickets with no Category."""
    s, r = ctx.s, ctx.res
    marked = sorted(n for n, f in it.fields().items() if f.get("mandatory"))
    full = rich_values(it, ctx.mark(it, "HM"))
    probe_fields = [n for n, f in it.fields().items()
                    if n in full and n not in (it.title, it.desc) and not f.get("mandatory")]
    name = f"QA NT Halo Rules - {ctx.run}"
    c, b, _ = s.add_template(it.body(name, it.cfg(full)))
    tid = (b.get("data") or {}).get("template_id")
    if not tid:
        r.put("NT_HALO_002", "halo", "BLOCKED", f"probe template refused: {b.get('message')}")
        return
    try:
        c, d, w = s.test_button(it.svc_id, tid)
        base_ok = isinstance(d.get("response_code"), int) and 200 <= d["response_code"] < 300
        if not base_ok:
            r.put("NT_HALO_002", "halo", "BLOCKED",
                  f"even the full template fails the Test button: {d.get('message')}")
            return
        needed = []
        for fld in probe_fields:
            v = {k: x for k, x in full.items() if k != fld}
            s.edit_template(tid, it.body(name, it.cfg(v)))
            c, d, w = s.test_button(it.svc_id, tid)
            if not (isinstance(d.get("response_code"), int) and 200 <= d["response_code"] < 300):
                needed.append(f"{fld} (without it: '{d.get('message')}')")
        not_marked = [n for n in needed if n.split(" ")[0] not in marked]
        r.put("NT_HALO_002", "halo", "DEFECT" if not_marked else "PASS",
              f"form marks mandatory: {marked or 'none'}; Halo needs: {needed or 'nothing extra'}; "
              f"needed but NOT marked: {not_marked or 'none'}")
    finally:
        s.delete_template(tid)


def accent_check(ctx):
    """NT_EDGE_019 on its own: the server refused accented letters in the
    description on 27 Nov ('Invalid value passed for zoho-inputstream'),
    which would stop every other case if they were in the main template."""
    s, r = ctx.s, ctx.res
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "ACC")
        v = minimal_values(it, mk)
        v[it.desc] = f"[{mk}] {ACCENT}\n$MONITORNAME"
        if key == "halo":
            v.update({k: x for k, x in rich_values(it, mk).items() if k not in (it.title, it.desc)})
        c, b, _ = s.add_template(it.body(f"QA NT Accent - {it.label} - {ctx.run}", it.cfg(v)))
        tid = (b.get("data") or {}).get("template_id")
        if not tid:
            r.put("NT_EDGE_019", key, "DEFECT",
                  f"template with '{ACCENT}' in the description is refused: HTTP {c} '{b.get('message')}'")
            continue
        since = N.now_utc()
        c2, d, w = s.test_button(it.svc_id, tid)
        rows = wait_tickets(ctx, it, mk, since, events=(key == "snowev"), timeout=200)
        txt = N.strip_html(ticket_text(it, full_ticket(ctx, it, rows[-1]))) if rows else ""
        okk = "ünïcödé" in txt
        r.put("NT_EDGE_019", key, "PASS" if okk else "DEFECT",
              f"saved; ticket {'shows' if okk else 'does NOT show'} the accented text",
              ref(ctx, it, rows[-1]) if rows else None)
        s.delete_template(tid)


def html_check(ctx):
    """NT_EDGE_020: HTML tags and < > in a field value: either saved and shown
    as plain text in the ticket, or refused with a clear message."""
    s, r = ctx.s, ctx.res
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "HT")
        v = dict(minimal_values(it, mk))
        v.update({k: x for k, x in rich_values(it, mk).items() if k not in (it.title, it.desc)})
        v[it.desc] = f"[{mk}] html <b>bold</b> and a < b > c\n$MONITORNAME"
        c, b, _ = s.add_template(it.body(f"QA NT Html - {it.label} - {ctx.run}", it.cfg(v)))
        tid = (b.get("data") or {}).get("template_id")
        if not tid:
            msg = str(b.get("message") or "")
            clear = msg and "error occurred" not in msg.lower()
            r.put("NT_EDGE_020", key, "PASS" if clear else "DEFECT",
                  f"refused with message: '{msg[:120]}'")
            continue
        since = N.now_utc()
        s.test_button(it.svc_id, tid)
        rows = wait_tickets(ctx, it, mk, since, events=(key == "snowev"), timeout=200)
        if not rows:
            r.put("NT_EDGE_020", key, "DEFECT", "saved, but the Test button made no ticket")
        else:
            raw = ticket_text(it, full_ticket(ctx, it, rows[-1]))
            shown = N.strip_html(raw) if key in HTML_TOOLS else raw
            plain = "a < b > c" in shown and ("<b>bold</b>" in shown or "bold" in shown)
            r.put("NT_EDGE_020", key, "PASS" if plain else "DEFECT",
                  f"saved; ticket shows the text as plain text: {plain}", ref(ctx, it, rows[-1]))
        s.delete_template(tid)


# ===================================================== template CRUD =====
def create_templates(ctx, track):
    """New (per run) or Existing (kept) templates for every integration."""
    s, r = ctx.s, ctx.res
    out = {}
    exist = ctx.assets.setdefault("existing", {})
    for key, it in ctx.its.items():
        try:
            if track == "new":
                mk = ctx.mark(it, "N")
                # A-01: required fields only
                mv = minimal_values(it, mk + "MIN")
                c, b, sec = s.add_template(it.body(f"QA NT Min - {it.label} - {ctx.run}", it.cfg(mv)))
                tid = (b.get("data") or {}).get("template_id")
                if tid:
                    c2, got, _ = s.template(tid)
                    same = got.get("config_json") == it.cfg(mv)
                    r.put("A-01", key, "PASS" if same else "DEFECT",
                          f"saved in {sec}s; read back {'matches' if same else 'DIFFERS'}")
                    s.delete_template(tid)
                else:
                    r.put("A-01", key, "DEFECT", f"refused: HTTP {c} {b.get('message')}")
                values = rich_values(it, mk)
                mapping = mapping_for(it)
                cfg = it.cfg(values, mapping)
                c, b, sec = s.add_template(it.body(f"QA NT New - {it.label} - {ctx.run}", cfg))
                tid = (b.get("data") or {}).get("template_id")
                if not tid:
                    r.put("A-02", key, "DEFECT", f"refused: HTTP {c} {b.get('message')} {str(b.get('error_info'))[:200]}")
                    continue
                c2, got, _ = s.template(tid)
                same = got.get("config_json") == cfg
                r.put("A-02", key, "PASS" if same else "DEFECT",
                      f"{len(values)} fields, {sum(len(v) for v in mapping.values())} mapping rows, "
                      f"26 placeholders; read back {'matches' if same else 'DIFFERS'}")
                if key == "snow":
                    c3, b3, sec3 = s.edit_template(tid, it.body(f"QA NT New - {it.label} - {ctx.run}", cfg))
                    r.put("NT_SNOW_016", key, "PASS" if c3 == 200 and sec3 < 10 else "DEFECT",
                          f"save took {sec3}s (HTTP {c3})")
                out[key] = {"tid": str(tid), "marker": mk, "values": values,
                            "mapping": mapping, "cfg": cfg}
            else:
                out_t = existing_one(ctx, it)
                if out_t:
                    out[key] = out_t
        except Exception as e:  # noqa: BLE001
            r.put("A-02" if track == "new" else "B-01", key, "BLOCKED", f"error: {e}")
            log(traceback.format_exc())
    return out


EX_DESC = "Kept by the NT pipeline: tested on every run. Do not edit. snap:"


def fingerprint(cfg):
    import hashlib
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]


def parse_cfg(cfg):
    values = {k: v.get("value") for k, v in (cfg.get("defaultFields") or {}).items()}
    mapping = {}
    for g, rows in (cfg.get("customFields") or {}).items():
        mapping[g] = [((row.get("status_value") or {}).get("value"),
                       {k: v.get("value") for k, v in row.items()
                        if k not in ("Attribute", "status_value")}) for row in rows]
    return values, mapping


def existing_one(ctx, it):
    """Find 'QA NT Existing - <integration>' on the account (no local state
    needed, so Jenkins and the Mac see the same thing). Its description
    carries the fingerprint of the content it was created with."""
    s, r = ctx.s, ctx.res
    key = it.key
    name = f"QA NT Existing - {it.label}"
    c, lst = s.templates()
    found = [t for t in lst if t.get("template_name") == name]
    if found:
        tid = str(found[0]["template_id"])
        c, got, _ = s.template(tid)
        cfg = got.get("config_json") or {}
        desc = str(got.get("description") or "")
        r.put("B-01", key, "PASS", f"'{name}' found ({tid})")
        ctx.assets.setdefault("existing_svc", {})[key] = it.svc_id
        save_assets(ctx.assets)
        snap = desc.split("snap:")[-1].strip() if "snap:" in desc else ""
        same = snap and fingerprint(cfg) == snap
        r.put("B-02", key, "PASS" if same else "DEFECT",
              "content unchanged since it was created" if same else
              f"content changed (fingerprint {fingerprint(cfg)} vs saved {snap or 'missing'})")
        svc_ok = str(it.svc_id) in [str(x) for x in (got.get("thirdparty_service_id") or [])]
        if not svc_ok:
            r.put("B-03", key, "DEFECT", f"template now points to integration "
                  f"{got.get('thirdparty_service_id')} instead of {it.svc_id}")
        values, mapping = parse_cfg(cfg)
        marker = ""
        tv = str(values.get(it.title) or values.get(it.desc) or "")
        if "[" in tv and "]" in tv:
            marker = tv[tv.index("[") + 1:tv.index("]")]
        return {"tid": tid, "marker": marker or f"NTEX{key.upper()}", "values": values,
                "mapping": mapping, "cfg": cfg, "created_now": False, "name": name, "desc": desc}
    # first run on this account (or it was deleted)
    mk = f"NTEX{key.upper()}"
    values = rich_values(it, mk)
    mapping = mapping_for(it)
    cfg = it.cfg(values, mapping)
    desc = EX_DESC + fingerprint(cfg)
    c, b, sec = s.add_template(it.body(name, cfg, desc))
    tid = (b.get("data") or {}).get("template_id")
    if not tid:
        r.put("B-01", key, "BLOCKED", f"could not create '{name}': HTTP {c} {b.get('message')}")
        return None
    c, got, _ = s.template(tid)
    if got.get("config_json") and fingerprint(got["config_json"]) != fingerprint(cfg):
        cfg = got["config_json"]
        s.edit_template(tid, it.body(name, cfg, EX_DESC + fingerprint(cfg)))
        desc = EX_DESC + fingerprint(cfg)
    first = not ctx.assets.get("existing_seen", {}).get(key)
    prev_svc = (ctx.assets.get("existing_svc") or {}).get(key)
    readded = prev_svc and str(prev_svc) != str(it.svc_id)
    if first:
        r.put("B-01", key, "INFO", "first run: existing template created now; checked from the next run")
    elif not prev_svc:
        r.put("B-01", key, "INFO", "existing template not found; this account had no recorded integration id "
              "for it yet (first run with this check), so it cannot be told whether the integration was "
              "re-added. Created again; checked properly from the next run")
    elif readded:
        r.put("B-01", key, "INFO", f"the {it.label} integration was deleted and added again since the last "
              f"run (id {prev_svc} -> {it.svc_id}, the sanity job does this); the server deletes an "
              f"integration's templates with it, so the existing template was created again")
    else:
        r.put("B-01", key, "DEFECT", "existing template was LOST since the last run although its "
              "integration was not changed; created again")
    ctx.assets.setdefault("existing_svc", {})[key] = it.svc_id
    save_assets(ctx.assets)
    r.put("B-02", key, "INFO", "snapshot saved in the template for the next runs")
    return {"tid": str(tid), "marker": mk, "values": values, "mapping": mapping, "cfg": cfg,
            "created_now": True, "name": name, "desc": desc}


def _diff(a, b, pre=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in set(a) | set(b):
            d = _diff(a.get(k), b.get(k), f"{pre}.{k}" if pre else k)
            if d:
                return d
        return ""
    return "" if a == b else f"{pre}: was {str(a)[:60]} now {str(b)[:60]}"


def link_profile(ctx, mon, tids, every_event=False):
    c, p = ctx.s.profile(mon["np"])
    if not p:
        return False, f"profile unreadable (HTTP {c})"
    c, b = ctx.s.save_profile(mon["np"], p, templates=tids, every_event=every_event)
    c2, back = ctx.s.profile(mon["np"])
    got = sorted(map(str, back.get("notificationTemplates") or []))
    ok = got == sorted(map(str, tids)) and (bool(back.get("event_based_alert")) == bool(every_event))
    return ok, f"HTTP {c}; linked {got}"


def negative_checks(ctx):
    """A-11, A-12, NT_EDGE_020, NT_EDGE_021 (server side of each rule)."""
    s, r = ctx.s, ctx.res
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "X")
        base = minimal_values(it, mk)
        good = it.cfg(base)
        tries = [
            ("empty name", it.body("", good), True),
            ("description over 250 characters", it.body(f"QA NT Neg {mk}", good, "x" * 251), True),
            ("< in name", it.body(f"QA NT <b> {mk}", good), True),
            ("> in name", it.body(f"QA NT a>b {mk}", good), True),
            ('" in name', it.body(f'QA NT "q" {mk}', good), True),
            ("; in name", it.body(f"QA NT a;b {mk}", good), True),
            ("empty field data", it.body(f"QA NT Empty {mk}", {"defaultFields": {}}), True),
        ]
        dup_rows = None
        groups = it.td.get("customFields") or []
        if groups:
            g = groups[0]["name"]
            m = mapping_for(it)
            if m.get(g):
                dup_rows = {g: [m[g][0], m[g][0]]}
                tries.append(("same status twice in the mapping",
                              it.body(f"QA NT Dup {mk}", it.cfg(base, dup_rows)), True))
        mand = [n for n, f in it.fields().items() if f.get("mandatory")]
        if mand:
            v = dict(base)
            v.pop(mand[0], None)
            tries.append((f"required field '{mand[0]}' missing", it.body(f"QA NT Req {mk}", it.cfg(v)), True))
        drop = next((n for n, f in it.fields().items() if f.get("fieldType") == "dropdown"), None)
        if drop:
            bad = copy.deepcopy(good)
            bad["defaultFields"][drop] = {"type": it.fields()[drop].get("type"),
                                          "value": "NT_NOT_A_VALUE", "sendAs": it.fields()[drop].get("sendAs")}
            tries.append((f"unknown value in '{drop}'", it.body(f"QA NT Unk {mk}", bad), True))
        other = next((o for k, o in ctx.its.items() if o.type != it.type), None)
        if other:
            wrong = it.body(f"QA NT Wrong {mk}", other.cfg(minimal_values(other, mk)))
            tries.append((f"{other.label} fields on a {it.label} integration", wrong, True))
        problems, notes = [], []
        for label, body, must_refuse in tries:
            c, b, sec = s.add_template(body)
            tid = (b.get("data") or {}).get("template_id")
            if tid:
                s.delete_template(tid)
                (problems if label in ("empty name", "empty field data") or "name" in label
                 else notes).append(f"{label}: ACCEPTED by the server")
            else:
                msg = str(b.get("message") or "")
                notes.append(f"{label}: refused ({msg[:60]})")
                if "error occurred" in msg.lower() and len(msg) < 30:
                    problems.append(f"{label}: generic error '{msg}'")
        r.put("A-11", key, "DEFECT" if problems else "PASS",
              "; ".join(problems + notes)[:1500])
        # A-12 duplicate + long name
        nm = f"QA NT Dup Name {mk}"
        c1, b1, _ = s.add_template(it.body(nm, good))
        c2, b2, _ = s.add_template(it.body(nm, good))
        t1 = (b1.get("data") or {}).get("template_id")
        t2 = (b2.get("data") or {}).get("template_id")
        long_res = []
        for n in (255, 256, 400):
            c3, b3, _ = s.add_template(it.body(("QA NT L" + "x" * n)[:n], good))
            t3 = (b3.get("data") or {}).get("template_id")
            long_res.append(f"{n} chars: {'saved' if t3 else 'refused (' + str(b3.get('message'))[:40] + ')'}")
            if t3:
                s.delete_template(t3)
        for t in (t1, t2):
            if t:
                s.delete_template(t)
        crash = any(c in (500, None) for c in (c1, c2))
        r.put("A-12", key, "DEFECT" if crash else "INFO",
              f"same name twice: {'allowed' if t2 else 'refused (' + str(b2.get('message'))[:50] + ')'}; "
              + "; ".join(long_res))
        # NT_EDGE_021: & and ' in template name
        res21 = []
        for ch in ("&", "'"):
            c4, b4, _ = s.add_template(it.body(f"QA NT {ch} tmp {mk}", good))
            t4 = (b4.get("data") or {}).get("template_id")
            msg = str(b4.get("message") or "")
            res21.append(f"'{ch}': {'saved' if t4 else 'refused: ' + msg[:60]}")
            if t4:
                s.delete_template(t4)
        generic = any("error occurred" in x.lower() for x in res21)
        r.put("NT_EDGE_021", key, "DEFECT" if generic else "PASS", "; ".join(res21))


# ===================================================== verification ======
def verify_state(ctx, track, tpl, mon, state, since, cases, how="", expect_template=True):
    """After the monitor reached `state`, check each integration's ticket.
    cases: {integ: {"create": [ids], "fields": [ids], ...}} (per check)."""
    r = ctx.res
    rows_cache = {}

    def rows_now():
        if "rows" not in rows_cache:
            got = []
            for _ in range(4):
                got = alert_rows(ctx, mon, since)
                if got:
                    break
                time.sleep(20)
            rows_cache["rows"] = got
        return rows_cache["rows"]
    results = {}
    for key, it in ctx.its.items():
        t = tpl.get(key)
        if not t:
            continue
        cs = cases.get(key, {})
        marker = t["marker"]
        try:
            if key == "snowev":
                evs = wait_tickets(ctx, it, marker, since, events=True, fresh=True,
                                   timeout=90 if t.get("new_marker") else 330)
                if not evs and t.get("new_marker"):
                    marker = t["new_marker"]
                    evs = wait_tickets(ctx, it, marker, since, events=True, fresh=True)
                if state == "up":
                    deadline = time.time() + 240
                    while time.time() < deadline and not any(
                            str(x.get("severity")) in ("0", "5") for x in evs):
                        time.sleep(20)
                        evs = wait_tickets(ctx, it, marker, since, events=True, timeout=1, fresh=True)
                    clear = [x for x in evs if str(x.get("severity")) in ("0", "5")]
                    if clear:
                        evs = evs[:evs.index(clear[-1]) + 1]
                results[key] = evs
                if not evs:
                    for lst_name, lst in cs.items():
                        if isinstance(lst, list) and lst_name != "no_incident":
                            for cid in lst:
                                r.put(cid, key, "DEFECT", f"{state.upper()}: no ServiceNow event with the template text")
                    continue
                remember(it, marker, evs)
                e = evs[-1]
                tx = check_text(ctx, it, e, marker, mon["name"], state)
                core = [i for i in tx["issues"] if "placeholder" in i or "monitor name" in i]
                for cid in cs.get("create", []):
                    st = "PASS" if not core else "DEFECT"
                    r.put(cid, key, st, f"{state.upper()}: event created; {core or 'placeholders replaced'}"
                          + (f" (other text issues: {[i for i in tx['issues'] if i not in core]})"
                             if len(core) < len(tx['issues']) else ""), ref(ctx, it, e))
                good, bad = check_values(it, e, t.get("values"), t.get("mapping"), state)
                for cid in cs.get("fields", []):
                    r.put(cid, key, "DEFECT" if bad else "PASS",
                          f"{state.upper()}: {len(good)} values match; wrong: {bad or 'none'}", ref(ctx, it, e))
                for cid in cs.get("plain", []):
                    iss = N.text_issues(e.get("description", ""), True)
                    r.put(cid, key, "DEFECT" if iss else "PASS",
                          f"{state.upper()} event description: {iss or 'plain text'}", ref(ctx, it, e))
                if state == "up":
                    sev = str(e.get("severity"))
                    al = ctx.tools["snow"].alert(((e.get("alert") or {}).get("value")
                                                 if isinstance(e.get("alert"), dict) else e.get("alert")))
                    for cid in cs.get("close", []):
                        okc = sev in ("0", "5") and str(al.get("state", "")).lower() in ("closed", "", "4")
                        r.put(cid, key, "PASS" if sev in ("0", "5") else "DEFECT",
                              f"UP event severity {sev} (0 = Clear, 5 = OK); alert state {al.get('state') or 'n/a'}",
                              ref(ctx, it, e))
                for cid in cs.get("leak", []):
                    lk = foreign_markers(ctx, it, tx["text"])
                    r.put(cid, key, "DEFECT" if lk else "PASS",
                          f"other templates' text in this event: {lk or 'none'}", ref(ctx, it, e))
                for cid in cs.get("special", []):
                    r.put(cid, key, "PASS" if tx["special"]["quotes"] else "DEFECT",
                          f"quotes shown as entered: {tx['special']['quotes']}", ref(ctx, it, e))
                for cid in cs.get("upfmt", []):
                    desc_e = str(e.get("description", ""))
                    okf = ((t.get("new_marker") or "EDITED-V2") in desc_e or "EDITED-V2" in desc_e) \
                        if cs.get("edited") else marker in desc_e
                    r.put(cid, key, "PASS" if okf else "DEFECT",
                          f"UP event uses the {'edited ' if cs.get('edited') else ''}template content: {okf}",
                          ref(ctx, it, e))
                for cid in cs.get("no_incident", []):
                    inc = ctx.tools["snow"].find(marker, since)
                    r.put(cid, key, "DEFECT" if inc else "PASS",
                          f"incidents carrying the Events template: {len(inc)}")
                continue
            # ticket tools
            tool = ctx.tool(it)
            if state == "up":
                tk_rows = wait_tickets(ctx, it, marker, since - timedelta(minutes=30), want=1, timeout=120)
                if key != "snow" and len(tk_rows) > 1:
                    # 9 Dec (#12): a duplicate TROUBLE alert made two requests
                    # (30376, 30377); the UP closes the latest one, so check that one
                    # tk_rows = sorted(tk_rows, key=lambda x: int(x.get("id")) if str(x.get("id") or "").isdigit() else 0)
                    # 10 Dec (#14): SDP internal ids are not in creation order
                    # (30525 has a lower id than 30518), so sort by created time,
                    # then the request number; HaloITSM has neither, so its id decides
                    tk_rows = sorted(tk_rows, key=lambda x: (
                        int(((x.get("created_time") or {}).get("value")) or 0),
                        int(x.get("display_id")) if str(x.get("display_id") or "").isdigit() else 0,
                        int(x.get("id")) if str(x.get("id") or "").isdigit() else 0))
            else:
                tk_rows = wait_tickets(ctx, it, marker, since, fresh=True)
            if not tk_rows:
                mine, failed = alert_check(ctx, it, rows_now(), state)
                why = failed[0]["message"][:200] if failed else "no alert log row" if not mine else mine[-1]["message"][:200]
                for cid in cs.get("create", []) + cs.get("fields", []) + cs.get("close", []):
                    r.put(cid, key, "DEFECT", f"{state.upper()}{(' ' + how) if how else ''}: no ticket with the template "
                          f"text in {it.label}; alert log: {why}")
                continue
            t_full = full_ticket(ctx, it, tk_rows[-1])
            results[key] = t_full
            tref = ref(ctx, it, t_full)
            tid_ = t_full.get("sys_id") if key == "snow" else t_full.get("id")
            if state != "up":
                remember(it, marker, tk_rows)
                try:
                    NOTE_BASE[(key, str(tid_))] = len(tool.notes(tid_))
                except N.ToolError:
                    NOTE_BASE[(key, str(tid_))] = 0
                tx = check_text(ctx, it, t_full, marker, mon["name"], state)
                leak = foreign_markers(ctx, it, tx["text"])
                core = [i for i in tx["issues"] if "placeholder" in i or "monitor name" in i]
                other = [i for i in tx["issues"] if i not in core]
                for cid in cs.get("create", []):
                    st = "PASS" if not core and tx["marker"] else "DEFECT"
                    r.put(cid, key, st, f"{state.upper()}: ticket created from the template; "
                          f"{core or 'placeholders replaced'}"
                          + (f" (text issues reported in their own cases: {other})" if other else ""), tref)
                for cid in cs.get("order", []):
                    r.put(cid, key, "PASS" if tx["order_ok"] else "DEFECT",
                          f"blocks in order: {tx['order_ok']} {tx['out_of_order'] or ''}; "
                          f"blocks not shown (empty for this alert or dropped): {tx['missing_blocks'] or 'none'}"
                          + ("; first line shown twice" if tx["dup_first_line"] else ""), tref)
                for cid in cs.get("free", []):
                    r.put(cid, key, "PASS" if tx["free_ok"] else "DEFECT",
                          f"free-text lines missing from the ticket: {tx['free_missing'] or 'none'}", tref)
                for cid in cs.get("quotes", []):
                    q = [i for i in tx["issues"] if "HTML codes" in i]
                    r.put(cid, key, "DEFECT" if q else "PASS",
                          f"incident reason / quotes: {q or 'plain quotes'}", tref)
                for cid in cs.get("special", []):
                    sp = tx["special"]
                    wantk = "accents" if cid == "NT_EDGE_019" else "quotes"
                    r.put(cid, key, "PASS" if sp[wantk] else "DEFECT",
                          f"{wantk} shown as entered: {sp[wantk]}", tref)
                for cid in cs.get("plain", []):
                    pl = [i for i in tx["issues"] if "JSON" in i or "IPv4" in i or "HTML tags" in i]
                    r.put(cid, key, "DEFECT" if pl else "PASS", f"plain text: {pl or 'yes'}", tref)
                for cid in cs.get("leak", []):
                    r.put(cid, key, "DEFECT" if leak else "PASS",
                          f"other templates' text in this ticket: {leak or 'none'}", tref)
                good, bad = check_values(it, t_full, t.get("values"), t.get("mapping"), state)
                for cid in cs.get("fields", []):
                    r.put(cid, key, "DEFECT" if bad else "PASS",
                          f"{state.upper()}: {len(good)} values match; wrong: {bad or 'none'}", tref)
            else:
                notes, closed = [], False
                tid = t_full.get("sys_id") if key == "snow" else t_full.get("id")
                deadline = time.time() + 240
                while True:
                    try:
                        notes = tool.notes(tid)
                        t_full = full_ticket(ctx, it, tk_rows[-1])
                    except N.ToolError as e:
                        log(f"    notes read failed: {e}")
                    closed = tool.is_closed(t_full)
                    base = NOTE_BASE.get((key, str(tid)), 0)
                    new_notes = [n for n in notes if n.get("ts") and n["ts"] >= since - timedelta(seconds=30)] \
                        if any(n.get("ts") for n in notes) else notes[base:]
                    done = (new_notes and (closed or key == "snow")) or time.time() > deadline
                    if done:
                        break
                    time.sleep(20)
                timed = [n for n in notes if n.get("ts") and n["ts"] >= since - timedelta(seconds=30)]
                notes = timed if any(n.get("ts") for n in notes) else notes[NOTE_BASE.get((key, str(tid)), 0):]
                texty = [n for n in notes if len(n["text"].strip()) > 20]
                recent = (texty or notes or [{"text": ""}])[-1]["text"]
                if cs.get("edited"):
                    fmt = bool(t.get("new_marker")) and t["new_marker"] in recent or "EDITED-V2" in recent
                else:
                    fmt = t["marker"] in recent or label_of("MONITORNAME") + "\n" in recent
                for cid in cs.get("close", []):
                    if key == "snow":
                        r.put(cid, key, "PASS" if notes else "DEFECT",
                              f"UP work note added: {bool(notes)} ({len(notes)} notes); state {t_full.get('state')}", tref)
                    else:
                        r.put(cid, key, "PASS" if closed and notes else "DEFECT",
                              f"UP: closed {closed}, notes {len(notes)}", tref)
                for cid in cs.get("upfmt", []):
                    r.put(cid, key, "PASS" if fmt else "DEFECT",
                          f"UP note uses the {'edited ' if cs.get('edited') else ''}template content: {fmt}; "
                          f"note starts: {recent[:120]!r}", tref)
                for cid in cs.get("plain_up", []):
                    iss = N.text_issues(recent, key not in HTML_TOOLS)
                    pl = [i for i in iss if "JSON" in i or "HTML" in i]
                    r.put(cid, key, "DEFECT" if pl else "PASS", f"UP note plain text: {pl or 'yes'}", tref)
            for cid in cs.get("alertlog", []):
                mine, failed = alert_check(ctx, it, rows_now(), state)
                # 9 Dec (#12): the alert log row can come later than 80 s;
                # read the log again every 20 s for up to 3 more minutes
                deadline_al = time.time() + 180
                while not mine and time.time() < deadline_al:
                    time.sleep(20)
                    rows_cache["rows"] = alert_rows(ctx, mon, since)
                    mine, failed = alert_check(ctx, it, rows_cache["rows"], state)
                r.put(cid, key, "DEFECT" if failed else "PASS" if mine else "INCONCLUSIVE",
                      f"alert log rows {len(mine)}; failed: {[f['message'][:80] for f in failed] or 'none'}"
                      + ("" if mine else " (no alert log row after waiting about 4 minutes)"), tref)
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            for lst in cs.values():
                if isinstance(lst, list):
                    for cid in lst:
                        r.put(cid, key, "BLOCKED", f"{state.upper()}: check error: {e}")
    return results


def cs_for(keys, **kw):
    """Same case lists for each integration, filtered to what applies."""
    out = {}
    for k in keys:
        d = {}
        for name, ids in kw.items():
            if name == "edited":
                d[name] = ids
                continue
            d[name] = [i for i in ids if any(c[0] == i and C.applies(c, k) for c in C.CASES)]
        out[k] = d
    return out


# ========================================================= test button ===
def test_button_check(ctx, tpl, cid, track):
    s, r = ctx.s, ctx.res
    for key, it in ctx.its.items():
        t = tpl.get(key)
        if not t:
            continue
        since = N.now_utc()
        c, data, whole = s.test_button(it.svc_id, t["tid"])
        code = data.get("response_code")
        okc = isinstance(code, int) and 200 <= code < 300
        if not okc:
            r.put(cid, key, "DEFECT", f"test button: {data.get('title') or whole.get('message')} - "
                  f"{data.get('message')} (code {code})")
            continue
        rows = wait_tickets(ctx, it, t["marker"], since, events=(key == "snowev"), timeout=240)
        if not rows:
            r.put(cid, key, "DEFECT", f"test button said Success but no ticket with the template text in {it.label}")
            continue
        remember(it, t["marker"], rows)
        tk = full_ticket(ctx, it, rows[-1])
        good, bad = check_values(it, tk, t.get("values"), t.get("mapping"), "down")
        tx = check_text(ctx, it, tk, t["marker"], "", "down")
        iss = [i for i in tx["issues"] if "monitor name" not in i]
        r.put(cid, key, "DEFECT" if bad or not tx["marker"] else "PASS",
              f"Success; ticket has template text; {len(good)} values match; wrong: {bad or 'none'}"
              + (f"; text: {iss}" if iss else ""), ref(ctx, it, tk))


# ============================================================== tracks ===
def new_track(ctx):
    """Check A on monitor New + the sheet's real-alert cases."""
    s, r = ctx.s, ctx.res
    mon = ctx.assets["monitors"]["new"]
    tpl = create_templates(ctx, "new")
    ctx.new_tpl = tpl
    if not tpl:
        return
    keys = list(tpl)
    ok, d = link_profile(ctx, mon, [t["tid"] for t in tpl.values()])
    r.note(f"QA NT Profile New linked to the new templates: {ok} ({d})")
    code_profile_keep(ctx, mon, tpl)
    test_button_check(ctx, tpl, "A-03", "new")

    # --- consolidated DOWN by keyword (reason carries quotes) -------------
    since = N.now_utc()
    okd, d = drive(ctx, mon, "down", "kw")
    if not okd:
        for k in keys:
            r.put("A-04", k, "BLOCKED", f"monitor did not go DOWN ({d})")
    else:
        down1 = verify_state(ctx, "new", tpl, mon, "down", since, cs_for(
            keys,
            create=["A-04", "NT_SDP_021", "NT_SNOW_009", "NT_EVT_002", "NT_HALO_001", "NT_FS_007", "NT_FS_008"],
            fields=["NT_SDP_022", "NT_SDP_024", "NT_SNOW_010", "NT_SNOW_012", "NT_EVT_003", "NT_HALO_003"],
            order=["NT_SDP_026"], free=["NT_SDP_027"], quotes=["NT_SDP_028", "NT_FS_030"],
            special=["NT_EDGE_018"], plain=["NT_SNOW_014", "NT_SNOW_015"],
            leak=["NT_PROF_009"], alertlog=["NT_HALO_001"], no_incident=["NT_EVT_007"]))
        if "fs" in down1:
            code_fs_requester(ctx, down1["fs"], tpl["fs"])
        since = N.now_utc()
        drive(ctx, mon, "up")
        up1 = verify_state(ctx, "new", tpl, mon, "up", since, cs_for(
            keys, close=["A-04", "NT_SDP_025", "NT_SNOW_013", "NT_EVT_006", "NT_FS_027"],
            upfmt=["NT_SNOW_013", "NT_FS_028"], plain_up=["NT_SNOW_014", "NT_EVT_008"],
            plain=["NT_EVT_008"], no_incident=["NT_EVT_007"]))
        if "sdp" in up1:
            code_sdp_resolution(ctx, up1["sdp"], tpl["sdp"]["marker"])

    # --- TROUBLE by keyword -----------------------------------------------
    since = N.now_utc()
    if drive(ctx, mon, "trouble", "kw")[0]:
        verify_state(ctx, "new", tpl, mon, "trouble", since, cs_for(
            keys, create=["A-04"], fields=["A-04", "NT_SDP_023", "NT_SNOW_011", "NT_EVT_004"]))
    else:
        for k in keys:
            r.put("A-04", k, "BLOCKED", "monitor did not go TROUBLE")
    since = N.now_utc()
    drive(ctx, mon, "up")
    verify_state(ctx, "new", tpl, mon, "up", since, cs_for(keys, close=["A-04"]))

    # --- CRITICAL by response time ----------------------------------------
    since = N.now_utc()
    if drive(ctx, mon, "critical", "rt")[0]:
        verify_state(ctx, "new", tpl, mon, "critical", since, cs_for(
            keys, create=["A-04"], fields=["A-04", "NT_EVT_005"]))
        time.sleep(90)
        if "fs" in tpl:
            rows = alert_rows(ctx, mon, since)
            crit = [x for x in rows if x["to"] == ctx.its["fs"].svc_name and x["status"] == "3"]
            r.put("NT_FS_029", "fs", "PASS" if len(crit) <= 1 else "DEFECT",
                  f"CRITICAL alert rows for Freshservice: {len(crit)}")
    else:
        for k in keys:
            r.put("A-04", k, "BLOCKED", "monitor did not go CRITICAL")
    since = N.now_utc()
    drive(ctx, mon, "up")
    verify_state(ctx, "new", tpl, mon, "up", since, cs_for(keys, close=["A-04"]))

    # --- edit while a ticket is open (A-05, NT_EDIT_010..013, NT_FS_031) ---
    since = N.now_utc()
    if drive(ctx, mon, "down", "rt")[0]:
        verify_state(ctx, "new", tpl, mon, "down", since, cs_for(keys, create=["A-05"]))
        edited = {}
        for k, t in tpl.items():
            it = ctx.its[k]
            mk = ctx.mark(it, "E")
            values = rich_values(it, mk, "E")
            mapping = mapping_for(it, "E")
            cfg = it.cfg(values, mapping)
            c, b, sec = s.edit_template(t["tid"], it.body(f"QA NT New - {it.label} - {ctx.run}", cfg))
            if c != 200:
                r.put("A-05", k, "DEFECT", f"edit refused: HTTP {c} {b.get('message')}")
            edited[k] = dict(t, marker=mk, values=values, mapping=mapping, cfg=cfg, old_marker=t["marker"])
        since = N.now_utc()
        drive(ctx, mon, "up")
        old = {k: dict(v, marker=v["old_marker"], new_marker=v["marker"]) for k, v in edited.items()}
        verify_state(ctx, "new", old, mon, "up", since, cs_for(
            keys, upfmt=["NT_EDIT_010"], edited=True))
        tpl.update(edited)
        since = N.now_utc()
        if drive(ctx, mon, "down", "rt")[0]:
            verify_state(ctx, "new", tpl, mon, "down", since, cs_for(
                keys, create=["NT_EDIT_011", "A-05", "NT_FS_031"],
                fields=["NT_EDIT_012", "NT_EDIT_013", "NT_FS_031"]))
        since = N.now_utc()
        drive(ctx, mon, "up")
        verify_state(ctx, "new", tpl, mon, "up", since, cs_for(keys, close=["A-05"]))
    else:
        for k in keys:
            r.put("A-05", k, "BLOCKED", "monitor did not go DOWN")

    if ctx.full:
        routes(ctx, mon, tpl, keys)
        profile_mix(ctx, mon, tpl, keys)


def routes(ctx, mon, tpl, keys):
    r = ctx.res
    ok, d = link_profile(ctx, mon, [t["tid"] for t in tpl.values()], every_event=True)
    r.note(f"QA NT Profile New set to 'every event occurrence': {ok} ({d})")
    for cid_sdp, cid_ev, route in (("NT_SDP_029", "NT_EVT_009", ("down", "trouble", "critical")),
                                    ("NT_SDP_030", "NT_EVT_010", ("down", "critical", "trouble"))):
        start = N.now_utc()
        reached = []
        for st in route:
            reached.append(drive(ctx, mon, st, "rt")[0])
            time.sleep(45)
        reached.append(drive(ctx, mon, "up")[0])
        time.sleep(120)
        name = " > ".join(x.upper() for x in route + ("up",))
        if not all(reached):
            for k, cid in (("sdp", cid_sdp), ("snowev", cid_ev)):
                if k in tpl:
                    r.put(cid, k, "BLOCKED", f"{name}: monitor did not reach every state {reached}")
            continue
        if "sdp" in tpl:
            it = ctx.its["sdp"]
            rows = ctx.tools["sdp"].find(tpl["sdp"]["marker"], start)
            notes = []
            if rows:
                try:
                    notes = ctx.tools["sdp"].notes(rows[0]["id"])
                except N.ToolError:
                    pass
            t_full = full_ticket(ctx, it, rows[0]) if rows else {}
            closed = ctx.tools["sdp"].is_closed(t_full) if rows else False
            okr = len(rows) == 1 and len(notes) >= 3 and closed
            r.put(cid_sdp, "sdp", "PASS" if okr else "DEFECT",
                  f"{name}: requests {len(rows)} (want 1), notes {len(notes)} (want 3+), closed {closed}",
                  ctx.tools["sdp"].ref(rows[0]) if rows else None)
        if "snowev" in tpl:
            evs = ctx.tools["snow"].find_events(tpl["snowev"]["marker"], start)
            sev = [str(e.get("severity")) for e in evs]
            okr = len(evs) >= 4 and sev[-1] in ("0", "5")
            r.put(cid_ev, "snowev", "PASS" if okr else "DEFECT",
                  f"{name}: events {len(evs)} (want 4 or more, the last one Clear or OK); "
                  f"severities {sev}, last {sev[-1] if sev else 'none'}")
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()], every_event=False)


def profile_mix(ctx, mon, tpl, keys):
    """NT_PROF_008 (only SDP template linked) and NT_PROF_010 (none)."""
    r = ctx.res
    tick = [k for k in ("sdp", "snow", "halo", "fs") if k in tpl]
    for cid, linked in (("NT_PROF_008", ["sdp"]), ("NT_PROF_010", [])):
        tids = [tpl[k]["tid"] for k in linked if k in tpl]
        link_profile(ctx, mon, tids)
        since = N.now_utc()
        if not drive(ctx, mon, "down", "rt")[0]:
            for k in tick:
                r.put(cid, k, "BLOCKED", "monitor did not go DOWN")
            drive(ctx, mon, "up")
            continue
        time.sleep(60)
        for k in tick:
            it = ctx.its[k]
            if k in linked:
                rows = wait_tickets(ctx, it, tpl[k]["marker"], since)
                r.put(cid, k, "PASS" if rows else "DEFECT",
                      f"linked: ticket uses its template: {bool(rows)}",
                      ref(ctx, it, rows[-1]) if rows else None)
                continue
            rows = []
            deadline = time.time() + 300
            while time.time() < deadline and not rows:
                try:
                    rows = ctx.tool(it).find(mon["name"], since)
                except N.ToolError:
                    rows = []
                if not rows:
                    time.sleep(20)
            if not rows:
                r.put(cid, k, "DEFECT", "no ticket at all for the monitor (default content expected)")
                continue
            tk = full_ticket(ctx, it, rows[-1])
            text = ticket_text(it, tk)
            leak = [o.label for o2, o in ctx.its.items() if f"NT{ctx.run}{o2.upper()}" in text]
            r.put(cid, k, "DEFECT" if leak else "PASS",
                  f"default content; template text found: {leak or 'none'}", ref(ctx, it, tk))
        drive(ctx, mon, "up")
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()])


def delete_checks(ctx):
    """NT_DEL_006 / NT_DEL_007 / A-06 on the new templates."""
    s, r = ctx.s, ctx.res
    mon = ctx.assets["monitors"]["new"]
    tpl = getattr(ctx, "new_tpl", {}) or {}
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()])
    for k, t in tpl.items():
        c, b = s.delete_template(t["tid"])
        c2, got, _ = s.template(t["tid"])
        still = bool(got.get("template_id"))
        msg = str(b.get("message") or "")
        r.put("NT_DEL_006", k, "PASS" if still and c != 200 else "DEFECT",
              f"delete while linked: HTTP {c} '{msg[:80]}'; template still there: {still}")
    ok, d = link_profile(ctx, mon, [])
    for k, t in tpl.items():
        c, b = s.delete_template(t["tid"])
        c2, got, _ = s.template(t["tid"])
        gone = not got.get("template_id")
        for cid in ("NT_DEL_007", "A-06"):
            r.put(cid, k, "PASS" if gone else "DEFECT",
                  f"after removing it from the profile: delete HTTP {c}; gone from list: {gone}")


def existing_track(ctx):
    s, r = ctx.s, ctx.res
    mon = ctx.assets["monitors"]["existing"]
    tpl = create_templates(ctx, "existing")
    if not tpl:
        return
    keys = list(tpl)
    c, p = s.profile(mon["np"])
    linked = sorted(map(str, p.get("notificationTemplates") or []))
    want = sorted(t["tid"] for t in tpl.values())
    seen = ctx.assets.setdefault("existing_seen", {})
    for k in tpl:
        seen[k] = True
    # An integration re-added this run (the sanity job deletes and re-adds SDP OD)
    # loses its templates; seen on Jenkins 29 Nov: the profile then had NO links
    # at all. That is reported as a check (yellow), not as a template defect.
    recreated = [k for k, t in tpl.items() if t.get("created_now")]
    for k, t in tpl.items():
        if t.get("created_now"):
            r.put("B-07", k, "INFO", "existing template (re)created this run: linking it to QA NT Profile Existing now")
        elif t["tid"] in linked:
            r.put("B-07", k, "PASS", f"profile links {linked}; this template linked")
        elif recreated and not linked:
            r.put("B-07", k, "INCONCLUSIVE",
                  f"profile had NO template links at all; this happened together with the {', '.join(recreated)} "
                  "template being deleted (integration re-added by the sanity job). Re-linked now; check the next run.")
        else:
            r.put("B-07", k, "DEFECT", f"profile links {linked}; this template NOT linked")
    # keep links that are not ours (for example the GLPI trial template):
    # anything still existing whose name is not an existing template we manage
    our_names = {t["name"] for t in tpl.values()}
    keep = []
    for x in linked:
        if x in want:
            continue
        try:
            c, d, b = s.template(x)
        except Exception:  # noqa: BLE001
            d = {}
        nm = str(d.get("template_name") or d.get("name") or "")
        if d and nm and nm not in our_names:
            keep.append(x)
    want2 = sorted(set(want) | set(keep))
    if linked != want2:
        ok, d = link_profile(ctx, mon, want2)
        r.note(f"QA NT Profile Existing links set (kept {len(keep)} other link(s)): {ok} ({d})")
    save_assets(ctx.assets)
    # B-03: form data still valid in the tool
    for k, t in tpl.items():
        it = ctx.its[k]
        bad = []
        for f, v in (t.get("values") or {}).items():
            fdef = it.fields().get(f)
            if fdef and fdef.get("fieldType") == "dropdown" and v not in ("", None) and "$" not in str(v):
                if str(v) not in {str(o.get("value")) for o in it.opts(f)}:
                    bad.append(f"{f}={v}")
        r.put("B-03", k, "DEFECT" if bad else "PASS",
              f"form loaded {len(it.fields())} fields; saved values no longer offered: {bad or 'none'}")
    test_button_check(ctx, tpl, "B-04", "existing")
    since = N.now_utc()
    if drive(ctx, mon, "down", "kw")[0]:
        verify_state(ctx, "existing", tpl, mon, "down", since, cs_for(keys, create=["B-05"], fields=["B-05"]))
    else:
        for k in keys:
            r.put("B-05", k, "BLOCKED", "monitor did not go DOWN")
    since = N.now_utc()
    drive(ctx, mon, "up")
    verify_state(ctx, "existing", tpl, mon, "up", since, cs_for(keys, close=["B-05"]))
    since = N.now_utc()
    if drive(ctx, mon, "trouble", "kw")[0]:
        verify_state(ctx, "existing", tpl, mon, "trouble", since, cs_for(keys, create=["B-05"], fields=["B-05"]))
    since = N.now_utc()
    drive(ctx, mon, "up")
    verify_state(ctx, "existing", tpl, mon, "up", since, cs_for(keys, close=["B-05"]))
    if ctx.full:
        for k, t in tpl.items():
            it = ctx.its[k]
            v2 = dict(t["values"])
            v2[it.desc] = v2[it.desc] + "\nB-06 temporary edit"
            cfg2 = copy.deepcopy(t["cfg"])
            cfg2["defaultFields"][it.desc]["value"] = str(cfg2["defaultFields"][it.desc]["value"]) + "\nB-06 temporary edit"
            c1, b1, _ = s.edit_template(t["tid"], it.body(t["name"], cfg2, t["desc"]))
            c2, b2, _ = s.edit_template(t["tid"], it.body(t["name"], t["cfg"], t["desc"]))
            c3, got, _ = s.template(t["tid"])
            same = got.get("config_json") == t["cfg"]
            r.put("B-06", k, "PASS" if c1 == 200 and c2 == 200 and same else "DEFECT",
                  f"edit HTTP {c1}, change back HTTP {c2}; ends exactly as it started: {same}")


# ============================================ Full: test-button sweep ====
def sweep_rounds(it):
    """Rounds of {field: value}. Dependency families are swept member by
    member (parents filled from dependentValues, children left empty);
    other dropdowns value by value. Round r sets every field's r-th item."""
    fams = families(it)
    in_fam = {m for f in fams for m in f}
    lanes = {}
    for fam in fams:
        lane = []
        for member in fam:
            for o in it.opts(member):
                a = resolve(it, member, o.get("value"))
                for child in fam:
                    if child not in a:
                        a[child] = ""
                lane.append((f"{member}={o.get('label')}", a, (member, str(o.get("value")))))
        lanes["+".join(fam)] = lane
    for n, f in it.fields().items():
        if n in in_fam or f.get("fieldType") not in ("dropdown", "checkbox"):
            continue
        if f.get("fieldType") == "checkbox":
            lanes[n] = [(f"{n}=true", {n: True}, (n, "True")), (f"{n}=false", {n: False}, (n, "False"))]
            continue
        lanes[n] = [(f"{n}={o.get('label')}", {n: o.get("value")}, (n, str(o.get("value"))))
                    for o in it.opts(n)]
    maps = []
    for g in it.td.get("customFields") or []:
        for a in N.group_outputs(it.td, g["name"]):
            vals = out_values(it, g["name"], a["name"])
            if vals:
                maps.append((g["name"], a["name"], vals))
    n_rounds = max([len(v) for v in lanes.values()] + [len(m[2]) for m in maps] + [1])
    rounds = []
    for i in range(n_rounds):
        vals, labels, mapping_down, keys = {}, [], {}, []
        for lane in lanes.values():
            if i < len(lane):
                labels.append(lane[i][0])
                vals.update(lane[i][1])
                keys.append(lane[i][2])
        for g, f, v in maps:
            if i < len(v):
                mapping_down.setdefault(g, {})[f] = v[i]["value"]
                labels.append(f"DOWN {f}={v[i].get('label')}")
                keys.append((f"DOWN {f}", str(v[i]["value"])))
        rounds.append((vals, mapping_down, labels, keys))
    return rounds


FS_FIELD_CASE = {"type": "NT_FS_009", "source": "NT_FS_010", "status": "NT_FS_011",
                 "group_id": "NT_FS_013", "responder_id": "NT_FS_014",
                 "department_id": "NT_FS_016", "sub_category": "NT_FS_017",
                 "category": "NT_FS_017", "item_category": "NT_FS_018",
                 "DOWN urgency": "NT_FS_021", "DOWN impact": "NT_FS_022",
                 "DOWN priority": "NT_FS_023"}


def sweep_track(ctx):
    """Every value of every field, via the Test button, on a 'QA NT Sweep'
    template per integration (not linked to any profile)."""
    s, r = ctx.s, ctx.res
    for key, it in ctx.its.items():
        try:
            sweep_one(ctx, it)
        except Exception as e:  # noqa: BLE001
            log(traceback.format_exc())
            r.put("A-07", key, "BLOCKED", f"sweep error: {e}")
    if "fs" in ctx.its:
        fs_extras(ctx, ctx.its["fs"])


def sweep_one(ctx, it):
    s, r = ctx.s, ctx.res
    key = it.key
    base = minimal_values(it, "X")
    base.update({k: v for k, v in rich_values(it, "X").items() if k not in (it.title, it.desc)})
    rounds = sweep_rounds(it)
    mk0 = ctx.mark(it, "S")
    name = f"QA NT Sweep - {it.label} - {ctx.run}"
    c, b, _ = s.add_template(it.body(name, it.cfg(minimal_values(it, mk0))))
    tid = (b.get("data") or {}).get("template_id")
    if not tid:
        r.put("A-07", key, "BLOCKED", f"sweep template refused: HTTP {c} {b.get('message')}")
        return
    r.note(f"{it.label}: value sweep, {len(rounds)} rounds through the Test button")
    sent = []
    since = N.now_utc()

    def fire(values, mapping_down, tag):
        mk = f"{mk0}{tag}"
        v = dict(base)
        v.update(values)
        if it.title:
            v[it.title] = f"[{mk}] $MONITORNAME is $STATUS"
        v[it.desc] = f"[{mk}] sweep round\nMonitor\n$MONITORNAME"
        v = {a: b2 for a, b2 in v.items() if b2 not in ("", None)}
        mapping = None
        if mapping_down:
            mapping = {g: [("down", outs)] for g, outs in mapping_down.items()}
        cfg = it.cfg(v, mapping)
        c1, b1, _ = s.edit_template(tid, it.body(name, cfg))
        if c1 != 200:
            return {"mk": mk, "values": v, "mapping": mapping, "saved": False,
                    "why": f"save refused: {b1.get('message')}"}
        c2, data, whole = s.test_button(it.svc_id, tid)
        code = data.get("response_code")
        return {"mk": mk, "values": v, "mapping": mapping, "saved": True,
                "ok": isinstance(code, int) and 200 <= code < 300,
                "why": f"{data.get('title') or whole.get('message')} {data.get('message') or ''}".strip()}

    for i, (vals, mdown, labels, keys) in enumerate(rounds):
        res = fire(vals, mdown, f"R{i}")
        res["labels"] = labels
        res["keys"] = keys
        res["changed"] = vals
        res["mdown"] = mdown
        sent.append(res)
    tool = ctx.tool(it)

    def read_back():
        time.sleep(60)
        got = {}
        rows = tool.find_events(mk0, since) if key == "snowev" else tool.find(mk0, since)
        for t in rows:
            txt = ticket_text(it, t)
            for x in sent + retests:
                if f"[{x['mk']}]" in txt:
                    got[x["mk"]] = t
        return got

    retests = []
    try:
        found = read_back()
    except N.ToolError as e:
        r.put("A-07", key, "BLOCKED", f"could not read tickets back: {e}")
        return
    per_field = {lab.split("=")[0]: [] for x in sent for lab in x["labels"]}

    def check_round(x, t, labels):
        t = full_ticket(ctx, it, t)
        good, bad = check_values(it, t, x["changed"], x["mapping"], "down")
        for lab in labels:
            fld = lab.split("=")[0]
            fname = fld.replace("DOWN ", "")
            hit = [b2 for b2 in bad if b2.split(":")[0].replace("down ", "") == fname]
            if hit:
                per_field[fld].append(f"{lab}: {hit[0]}")

    bad_rounds = [x for x in sent if x["mk"] not in found]
    for x in sent:
        if x["mk"] in found:
            check_round(x, found[x["mk"]], x["labels"])
    # 1) each value of a failed ticket is tested ON ITS OWN, once
    tested = {}
    for x in bad_rounds:
        for (fld, val) in x.get("keys", []):
            if (fld, val) in tested or val in ("", "None"):
                continue
            if fld.startswith("DOWN "):
                f2 = fld[5:]
                g = next((g for g, o in (x["mdown"] or {}).items() if f2 in o), None)
                one = fire({}, {g: {f2: (x["mdown"] or {})[g][f2]}}, f"I{len(tested)}") if g else {"ok": True}
            else:
                one = fire(resolve(it, fld, x["changed"].get(fld, val)), {}, f"I{len(tested)}")
            tested[(fld, val)] = one
    culprit = {k: v for k, v in tested.items() if not v.get("ok")}
    culprits = [f"{f}={v}: {x.get('why')}" for (f, v), x in culprit.items()]
    # 2) failed tickets are sent again WITHOUT the bad values, so the other
    #    values in them are still proven
    for i, x in enumerate(bad_rounds):
        keep = [(lab, k) for lab, k in zip(x["labels"], x.get("keys", [])) if k not in culprit]
        bad_lab = [lab for lab, k in zip(x["labels"], x.get("keys", [])) if k in culprit]
        vals = {f: v for f, v in x["changed"].items() if (f, str(v)) not in culprit}
        md = {}
        for g, outs in (x["mdown"] or {}).items():
            o2 = {f2: v2 for f2, v2 in outs.items() if (f"DOWN {f2}", str(v2)) not in culprit}
            if o2:
                md[g] = o2
        for lab in bad_lab:
            k = dict(zip(x["labels"], x.get("keys", [])))[lab]
            per_field[lab.split("=")[0]].append(f"{lab}: breaks the ticket ({culprit[k].get('why', '')[:90]})")
        if not keep:
            continue
        y = fire(vals, md, f"T{i}")
        y["labels"] = [lab for lab, _ in keep]
        y["changed"] = {f: v for f, v in vals.items()}
        retests.append(y)
    if retests:
        found.update(read_back())
        for y in retests:
            if y["mk"] in found:
                check_round(y, found[y["mk"]], y["labels"])
            else:
                for lab in y["labels"]:
                    per_field[lab.split("=")[0]].append(
                        f"{lab}: no ticket even without the bad values ({y.get('why', '')[:90]})")
    summary_bad = {f: v for f, v in per_field.items() if v}
    total = len(sent)
    r.put("A-07", key, "DEFECT" if summary_bad else "PASS",
          f"{total} tickets ({total - len(bad_rounds)} first time, {len(retests)} re-sent without the bad "
          f"values); values that break the ticket: {culprits or 'none'}; other problems: "
          f"{ {k: [p for p in v if 'breaks the ticket' not in p][:3] for k, v in summary_bad.items() if any('breaks the ticket' not in p for p in v)} or 'none'}")
    fams = families(it)
    if fams:
        famf = {m for f in fams for m in f}
        fb = {k: v for k, v in summary_bad.items() if k in famf}
        r.put("A-08", key, "DEFECT" if fb else "PASS",
              f"linked families {[ '+'.join(f) for f in fams]}; problems: {fb or 'none'}")
    else:
        r.put("A-08", key, "INFO", "this form has no linked fields")
    if key == "fs":
        for fld, cid in FS_FIELD_CASE.items():
            probs = summary_bad.get(fld, [])
            seen = any(fld == lab.split("=")[0] for x in sent for lab in x["labels"])
            if not seen:
                r.put(cid, "fs", "BLOCKED", f"no values offered for {fld}")
                continue
            r.put(cid, "fs", "DEFECT" if probs else "PASS",
                  f"every {fld} value: {len(probs)} problems {probs[:4] or ''}")
        if "NT_FS_002" not in {k[0] for k in r.rows if k[1] == "fs"}:
            pass
        bad_types = [c2 for c2 in culprits if c2.startswith("type=")]
        r.put("NT_FS_002", "fs", "DEFECT" if bad_types else "PASS",
              f"Type values that fail in Freshservice: {bad_types or 'none'}")
        cat_probs = [p for p in per_field.get("category", []) if "breaks the ticket" not in p]
        cat_rounds = sum(1 for x in sent for lab in x["labels"] if lab.startswith("category="))
        r.put("NT_FS_019", "fs", "PASS" if cat_rounds and not cat_probs else "DEFECT",
              f"category without sub category: {cat_rounds} values; problems: {cat_probs[:3] or 'none'}")
        nocat = fire({"category": "", "sub_category": "", "item_category": ""}, {}, "NOCAT")
        time.sleep(40)
        got = [t for t in tool.find(nocat["mk"], since)] if nocat.get("ok") else []
        r.put("NT_FS_020", "fs", "PASS" if got else "DEFECT",
              f"ticket without category: {'created' if got else 'not created: ' + str(nocat.get('why'))}",
              tool.ref(got[0]) if got else None)
        ctx.fs_sweep = (tid, name, fire, base)
    else:
        s.delete_template(tid)


def fs_extras(ctx, it):
    """NT_FS_012, 015, 026, 032-037 (Freshservice specials)."""
    s, r, fs = ctx.s, ctx.res, ctx.tools["fs"]
    tid, name, fire, base = getattr(ctx, "fs_sweep", (None,) * 4)
    if not tid:
        for cid in ("NT_FS_012", "NT_FS_015", "NT_FS_026", "NT_FS_032", "NT_FS_033",
                    "NT_FS_034", "NT_FS_035", "NT_FS_036", "NT_FS_037"):
            r.put(cid, "fs", "BLOCKED", "Freshservice sweep template missing")
        return
    since = N.now_utc()
    closed = pick(it, "status", ["5", "Closed"])
    x12 = fire({"type": "Major Incident", "status": closed}, {}, "MIC")
    r.put("NT_FS_012", "fs", "PASS" if x12.get("ok") or "syntax error" not in x12.get("why", "").lower() else "DEFECT",
          f"Major Incident + Closed: {'ticket created' if x12.get('ok') else x12.get('why')}")
    resp = it.fields().get("responder_id") or {}
    pair = None
    for o in N.leaf_values(resp.get("allowedValues")):
        gl = (o.get("dependentValues") or {}).get("group_id") or []
        if gl:
            pair = (gl[0], o.get("value"))
            break
    if pair:
        x15 = fire({"group_id": pair[0], "responder_id": pair[1]}, {}, "GA")
        time.sleep(40)
        rows = fs.find(x15["mk"], since)
        t = fs.ticket(rows[0]["id"]) if rows else {}
        okp = rows and str(t.get("group_id")) == str(pair[0]) and str(t.get("responder_id")) == str(pair[1])
        r.put("NT_FS_015", "fs", "PASS" if okp else "DEFECT",
              f"group {pair[0]} + agent {pair[1]}: ticket {'has both' if okp else 'missing'}",
              rows[0]["id"] if rows else None)
    else:
        r.put("NT_FS_015", "fs", "INCONCLUSIVE",
              "no Freshservice group has members, so a valid Group + Agent pair does not exist (Freshservice setup)")
    pv = out_values(it, "priority", "priority")
    if pv:
        x26 = fire({"type": "Incident"}, {"priority": {"priority": pv[-1]["value"]}}, "PM")
        time.sleep(40)
        rows = fs.find(x26["mk"], since)
        t = fs.ticket(rows[0]["id"]) if rows else {}
        r.put("NT_FS_026", "fs", "INFO",
              f"Incident with priority {pv[-1].get('label')}: ticket priority {t.get('priority')} "
              f"(Freshservice may recalculate it from Urgency x Impact)", rows[0]["id"] if rows else None)
    # extra fields: custom key / value rows and additional fields
    try:
        ff = fs.form_fields()
    except N.ToolError:
        ff = []
    custom = [f for f in ff if not f.get("default_field")]
    cdf = [{"key": f["name"], "value": "NT-25", "type": "string"} for f in custom[:2]]
    x32 = fire({}, {}, "CDF") if False else None
    v = dict(base)
    mk = ctx.mark(it, "CDF")
    v.update({it.title: f"[{mk}] $MONITORNAME is $STATUS", it.desc: f"[{mk}] custom rows"})
    s.edit_template(tid, it.body(name, it.cfg(v, custom_default=cdf)))
    s.test_button(it.svc_id, tid)
    adds = {}
    by = {f["name"]: f for f in ff}
    for nm in ("planned_start_date", "planned_end_date"):
        if nm in by:
            adds[nm] = (datetime.now() + timedelta(days=2 if "end" in nm else 1)).strftime("%Y-%m-%dT10:00:00Z")
    if "planned_effort" in by:
        adds["planned_effort"] = "2h"
    for f in custom:
        if "business" in f["name"] or "impact" in f["name"] or "major" in f["name"]:
            ch = f.get("choices") or []
            adds[f["name"]] = (ch[0].get("value") if ch and isinstance(ch[0], dict) else "NT $MONITORNAME")
    mk2 = ctx.mark(it, "ADD")
    v2 = dict(base)
    v2.update({it.title: f"[{mk2}] $MONITORNAME is $STATUS", it.desc: f"[{mk2}] additional fields"})
    add_cfg = {}
    for nm, val in adds.items():
        if nm in by and not by[nm].get("default_field"):
            add_cfg[nm] = val
    cfg = it.cfg(v2)
    for nm, val in adds.items():
        custom_f = nm in by and not by[nm].get("default_field")
        cfg["additionalFields"][nm] = {"type": "String", "value": val,
                                       "sendAs": {"field": "custom_fields", "type": "groupedObject"}
                                       if custom_f else {"field": "name", "type": "String"}}
    s.edit_template(tid, it.body(name, cfg))
    s.test_button(it.svc_id, tid)
    time.sleep(50)
    rows1 = fs.find(mk, since)
    t1 = fs.ticket(rows1[0]["id"]) if rows1 else {}
    got_c = {f["key"]: (t1.get("custom_fields") or {}).get(f["key"]) for f in cdf}
    r.put("NT_FS_032", "fs", "PASS" if cdf and all(str(vv) == "NT-25" for vv in got_c.values()) else
          ("BLOCKED" if not cdf else "DEFECT"),
          f"custom rows sent {[c['key'] for c in cdf] or 'none (no custom fields in Freshservice)'}; ticket shows {got_c}",
          rows1[0]["id"] if rows1 else None)
    rows2 = fs.find(mk2, since)
    t2 = fs.ticket(rows2[0]["id"]) if rows2 else {}
    cf = t2.get("custom_fields") or {}

    def shown(nm):
        return t2.get(nm) if nm in t2 else cf.get(nm)
    biz = {nm: shown(nm) for nm in adds if nm not in ("planned_start_date", "planned_end_date", "planned_effort")}
    r.put("NT_FS_033", "fs", "PASS" if biz and all(biz.values()) else ("BLOCKED" if not biz else "DEFECT"),
          f"business impact / major incident fields: {biz or 'not on this Freshservice form'}",
          rows2[0]["id"] if rows2 else None)
    pd = {nm: shown(nm) for nm in ("planned_start_date", "planned_end_date") if nm in adds}
    pd_ok = pd and all(str(shown(nm) or "")[:10] == adds[nm][:10] for nm in pd)
    r.put("NT_FS_034", "fs", "PASS" if pd_ok else ("BLOCKED" if not pd else "DEFECT"),
          f"planned dates sent {[adds.get(n) for n in pd]}; ticket shows {list(pd.values())}",
          rows2[0]["id"] if rows2 else None)
    if "planned_effort" in adds:
        r.put("NT_FS_035", "fs", "PASS" if str(shown("planned_effort") or "").lower() == "2h" else "DEFECT",
              f"planned effort: ticket shows {shown('planned_effort')}", rows2[0]["id"] if rows2 else None)
    else:
        r.put("NT_FS_035", "fs", "BLOCKED", "planned_effort is not on this Freshservice form")
    # NT_FS_036: Freshservice's real reason
    agents = it.opts("responder_id")
    groups_ = it.opts("group_id")
    if agents and groups_:
        x36 = fire({"group_id": groups_[0]["value"], "responder_id": agents[0]["value"]}, {}, "ERR")
        why = x36.get("why", "")
        if x36.get("ok"):
            r.put("NT_FS_036", "fs", "INFO", "Freshservice accepted the pair, so no rejection to check")
        else:
            generic = "syntax error in the url" in why.lower()
            r.put("NT_FS_036", "fs", "DEFECT" if generic else "PASS", f"message shown: {why[:200]}")
    else:
        r.put("NT_FS_036", "fs", "BLOCKED", "no group / agent values offered")
    # NT_FS_037: hammer the test button until the limit
    s.edit_template(tid, it.body(name, it.cfg(minimal_values(it, ctx.mark(it, "LIM")))))
    msg = ""
    for i in range(30):
        c, b = s.w("PUT", f"/integration/thirdparty_service/template_trigger_test/{it.svc_id}/{tid}", {})
        if str(b.get("error_code")) == "1115":
            msg = str(b.get("message") or "")
            break
    clear = msg and any(w in msg.lower() for w in ("limit", "try", "minute", "later", "exceed"))
    r.put("NT_FS_037", "fs", "PASS" if clear else ("INFO" if not msg else "DEFECT"),
          f"limit reached after {i + 1} quick tests; message: {msg or 'no limit hit in 30 tries'}")
    time.sleep(70)
    s.delete_template(tid)


# ===================================== Full: TROUBLE / CRITICAL values ===
def values_track(ctx):
    """NT_FS_024 / NT_FS_025 and every mapping value on real TROUBLE and
    CRITICAL alerts, on monitor Values."""
    s, r = ctx.s, ctx.res
    mon = ctx.assets["monitors"]["values"]
    tpl, rounds = {}, 0
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "V")
        values = rich_values(it, mk)
        c, b, _ = s.add_template(it.body(f"QA NT Values - {it.label} - {ctx.run}", it.cfg(values, mapping_for(it))))
        tid = (b.get("data") or {}).get("template_id")
        if tid:
            tpl[key] = {"tid": str(tid), "marker": mk, "values": values}
            for g in it.td.get("customFields") or []:
                for a in N.group_outputs(it.td, g["name"]):
                    if a["name"] != "assignment_group":
                        rounds = max(rounds, len(out_values(it, g["name"], a["name"])))
    if not tpl:
        return
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()])
    # every mapping value gets its own real TROUBLE and CRITICAL round
    # (ServiceNow assignment group, 51 values, is covered on DOWN by the sweep)
    probs = {k: {"trouble": [], "critical": []} for k in tpl}
    for i in range(rounds):
        for key, t in tpl.items():
            it = ctx.its[key]
            mapping = {}
            for g in it.td.get("customFields") or []:
                rows = []
                for st in ("down", "trouble", "critical"):
                    outs = {}
                    for a in N.group_outputs(it.td, g["name"]):
                        vals = out_values(it, g["name"], a["name"])
                        if vals:
                            outs[a["name"]] = vals[i % len(vals)]["value"]
                    rows.append((st, outs))
                if not (it.key == "snow" and g["name"] == "priority"):
                    mapping[g["name"]] = rows
            mk = f"{ctx.mark(it, 'V')}{i}"
            values = dict(t["values"])
            if it.title:
                values[it.title] = f"[{mk}] $MONITORNAME is $STATUS"
            values[it.desc] = description(mk)
            s.edit_template(t["tid"], it.body(f"QA NT Values - {it.label} - {ctx.run}", it.cfg(values, mapping)))
            t.update(marker=mk, values=values, mapping=mapping)
        for st in ("trouble", "critical"):
            since = N.now_utc()
            if not drive(ctx, mon, st, "rt")[0]:
                for k in tpl:
                    probs[k][st].append(f"round {i}: monitor did not reach {st}")
                drive(ctx, mon, "up")
                continue
            for key, t in tpl.items():
                it = ctx.its[key]
                rows = wait_tickets(ctx, it, t["marker"], since, events=(key == "snowev"))
                if not rows:
                    probs[key][st].append(f"round {i}: no ticket")
                    continue
                tk = full_ticket(ctx, it, rows[-1])
                good, bad = check_values(it, tk, {}, t["mapping"], st)
                if bad:
                    probs[key][st].append(f"round {i}: {bad[:3]}")
            up_at = N.now_utc()
            drive(ctx, mon, "up")
            # 10 Dec (#14): the monitor showed UP at 14:00:46 but the UP alert
            # reached the integrations only at 14:02:10, after the next TROUBLE
            # (14:01:54), so that TROUBLE updated the old request instead of
            # making a new one. Wait for every UP row before the next round.
            waiting = [ctx.its[k].svc_name for k in tpl]
            deadline_up = time.time() + 180
            while waiting and time.time() < deadline_up:
                rows_up = alert_rows(ctx, mon, up_at - timedelta(seconds=30))
                waiting = [n for n in waiting
                           if not any(r["to"] == n and " is up" in r["message"].lower() for r in rows_up)]
                if waiting:
                    time.sleep(20)
            if waiting:
                log(f"    round {i} {st}: no UP alert log row after 3 minutes for {waiting}")
            time.sleep(30)
    for key, p in probs.items():
        for st, cid in (("trouble", "NT_FS_024"), ("critical", "NT_FS_025")):
            if key == "fs":
                r.put(cid, "fs", "DEFECT" if p[st] else "PASS",
                      f"{rounds} rounds of {st.upper()} values: {p[st] or 'all values seen in the ticket'}")
        r.put("A-07", key, "DEFECT" if p["trouble"] or p["critical"] else "PASS",
              f"TROUBLE / CRITICAL mapping values over {rounds} real-alert rounds: "
              f"{(p['trouble'] + p['critical'])[:4] or 'all seen'}")
    link_profile(ctx, mon, [])
    for t in tpl.values():
        s.delete_template(t["tid"])


# ===================================== code review cases (1 Dec) =========
# NT_CODE_001..015: behaviours found by reading the product code, not in
# the QA sheet. Only "QA NT ..." items are used; anything a case changes is
# put back at the end of the case, anything it creates is deleted.
CODE_TOKENS4 = ("$NOTREAL", "$monitorname", "$STATUS_X")
HIDDEN5 = ("MONITOR_ID", "GROUP_TAGS", "FAILED_ATTRIBUTES", "INCIDENT_TIME_ISO", "ALERT_TIME_ISO")
FAKE_ID = "123456789012345"


def code_description(mk, with4=True):
    parts = [f"[{mk}] Code review checks"]
    if with4:
        parts.append("U4: $NOTREAL and $monitorname and $STATUS_X end4")
    parts += ["MID: $MONITOR_ID", "GT: $GROUP_TAGS", "FA: $FAILED_ATTRIBUTES",
              "ITI: $INCIDENT_TIME_ISO", "ATI: $ALERT_TIME_ISO",
              "KEEP006A free text line\nFailed child:\n$FAILED_CHILD_RESOURCE\nKEEP006D after the empty value",
              f"END-{mk}"]
    return "\n\n".join(parts)


def split_text(it, t):
    """(subject, description) of a ticket, HTML removed."""
    title = str(t.get(it.title) or "") if it.title else ""
    full = ticket_text(it, t)
    desc = full[len(title) + 1:] if it.title else full
    if it.key in HTML_TOOLS:
        return N.strip_html(title), N.strip_html(desc)
    return title, desc


def ok_code(data):
    code = data.get("response_code")
    return isinstance(code, int) and 200 <= code < 300


def svc_ids(d):
    out = []
    for k in ("thirdparty_service_id", "thirdparty_services", "service_ids"):
        v = d.get(k)
        if isinstance(v, (str, int)):
            v = [v]
        for x in v or []:
            out.append(str(x.get("service_id") if isinstance(x, dict) else x))
    return sorted(set(out))


def snow_body(d):
    return {k: v for k, v in d.items() if k not in ("service_id", "service_status", "is_edit_allowed")}


def code_leftovers(ctx):
    """A run stopped in the middle of NT_CODE_008 / NT_CODE_009 may have left
    TROUBLE alerts off on our own integration, or the temporary integration."""
    s, a = ctx.s, ctx.assets
    pend = a.pop("code008_restore", None)
    if pend:
        c, b = s.w("GET", f"/integration/service_now/{pend['sid']}")
        d = b.get("data") or {}
        if d:
            body = snow_body(d)
            body["trouble_alert"] = True if pend.get("trouble_alert") is None else pend["trouble_alert"]
            c2, _ = s.w("PUT", f"/integration/service_now/{pend['sid']}", body)
            ctx.res.note(f"put back TROUBLE alerts on {d.get('name')} (left off by a stopped run): HTTP {c2}")
    tmp = a.pop("code_temp_service", None)
    if tmp:
        c, _ = s.w("DELETE", f"/integration/thirdparty_service/{tmp}")
        ctx.res.note(f"removed the temporary integration {tmp} left by a stopped run: HTTP {c}")
    if pend or tmp:
        save_assets(a)


# ------------------------------------------------------ every run (B) ---
def code_profile_keep(ctx, mon, tpl):
    """NT_CODE_001: a profile update that does not send the template list
    must keep the profile's template links (ProfileHandlerUtil deletes all
    links and adds back only what is sent)."""
    s, r = ctx.s, ctx.res
    c, p = s.profile(mon["np"])
    if not p:
        for k in tpl:
            r.put("NT_CODE_001", k, "BLOCKED", f"profile unreadable (HTTP {c})")
        return
    before = sorted(map(str, p.get("notificationTemplates") or []))
    body = copy.deepcopy(p)
    body.pop("notificationTemplates", None)
    cu, bu = s.save_profile(mon["np"], body)
    c2, back = s.profile(mon["np"])
    after = sorted(map(str, back.get("notificationTemplates") or []))
    lost = [x for x in before if x not in after]
    for k, t in tpl.items():
        gone = t["tid"] in lost
        st = "DEFECT" if gone else "PASS" if cu == 200 else "BLOCKED"
        r.put("NT_CODE_001", k, st,
              f"profile saved through the API without the template list (HTTP {cu}"
              f"{'' if cu == 200 else ' ' + str(bu.get('message'))[:60]}): template links before "
              f"{len(before)}, after {len(after)}; this template {'LOST its link' if gone else 'still linked'}")
    if lost:
        ok, d = link_profile(ctx, mon, before)
        r.note(f"QA NT Profile New links put back after NT_CODE_001: {ok} ({d})")


def code_sdp_resolution(ctx, tk, marker):
    """NT_CODE_003: SDP OD resolution on UP is plain text."""
    r = ctx.res
    try:
        text = ctx.tools["sdp"].resolution(tk.get("id"))
    except N.ToolError as e:
        r.put("NT_CODE_003", "sdp", "BLOCKED", f"resolution unreadable: {e}")
        return
    text = N.strip_html(text).strip()
    raw = text.startswith("{") or '"content"' in text or '"resolution"' in text
    st = "DEFECT" if not text or raw else "PASS"
    r.put("NT_CODE_003", "sdp", st,
          f"UP resolution is {'EMPTY' if not text else 'RAW JSON' if raw else 'plain text'}; "
          f"has the template text: {marker in text}; starts: {text[:120]!r}", ctx.tools["sdp"].ref(tk))


def code_fs_requester(ctx, tk, t):
    """NT_CODE_012: who the Freshservice ticket is raised by."""
    r, it = ctx.res, ctx.its["fs"]
    rid = tk.get("requester_id")
    try:
        email = ctx.tools["fs"].requester_email(rid) if rid else None
    except N.ToolError:
        email = None
    fld = next((n for n in ("requester_id", "email", "requester") if n in it.fields()), None)
    want = (t.get("values") or {}).get(fld) if fld else None
    who = email or (f"requester id {rid}" if rid else "no requester")
    if want:
        okr = str(want) in (str(rid), str(email))
        r.put("NT_CODE_012", "fs", "PASS" if okr else "DEFECT",
              f"template requester {want}; ticket raised by {who}", ref(ctx, it, tk))
        return
    dflt = bool(email) and "noreply@site24x7.com" in email.lower()
    r.put("NT_CODE_012", "fs", "INFO",
          f"template sets no requester{'' if fld else ' (the form offers no requester field)'}; "
          f"ticket raised by {who}" + (" (the Site24x7 default)" if dflt else ""), ref(ctx, it, tk))


def code_audit(ctx):
    """NT_CODE_015: audit entries of the New templates (made, edited and
    deleted in this run)."""
    s, r = ctx.s, ctx.res
    tpl = getattr(ctx, "new_tpl", {}) or {}
    if not tpl:
        return
    time.sleep(20)
    for k, t in tpl.items():
        it = ctx.its[k]
        name = f"QA NT New - {it.label} - {ctx.run}"
        rows = []
        for _ in range(4):
            try:
                rows = s.audit_rows(t["tid"], ctx.started)
            except Exception as e:  # noqa: BLE001
                log(f"    audit log read failed: {e}")
                rows = []
            if {"Create", "Update", "Delete"} <= {x["action"] for x in rows}:
                break
            time.sleep(30)
        acts = [x["action"] for x in rows]
        probs = [f"no {a} entry" for a in ("Create", "Update", "Delete") if a not in acts]
        no_name = [x["action"] for x in rows if x["name"] != name]
        if no_name:
            probs.append(f"entries without the template name: {no_name}")
        r.put("NT_CODE_015", k, "DEFECT" if probs else "PASS",
              f"audit log entries: {acts or 'none'}; {'; '.join(probs) or 'each has the template name'}")


# ---------------------------------------------------------- Full (F) ----
def code_track(ctx):
    """NT_CODE_002, 004 to 011, 013, 014 on monitor New, after the other
    tracks are done (nothing else uses that monitor then)."""
    s = ctx.s
    mon = ctx.assets["monitors"]["new"]
    made = []
    big = threading.Thread(target=_safe, args=(ctx, lambda c: code_large(c, made)), name="code_large")
    big.start()          # Test-button only: runs next to the real-alert cycles
    try:
        tpl = code_templates(ctx, made)
        if tpl:
            code_cycle_text(ctx, mon, tpl)
            code_two_templates(ctx, mon, tpl, made)
            code_trouble_off(ctx, mon, tpl)
            big.join()
            code_test_unmapped(ctx, tpl)
            code_temp_integration(ctx, mon, tpl, made)
        big.join()
        code_api_errors(ctx, mon)
    finally:
        big.join()
        link_profile(ctx, mon, [])
        for tid in made:
            s.delete_template(tid)


def code_large(ctx, made):
    """NT_CODE_002: about 7 KB of template data (the database column is 1024
    characters, the read-back is capped at 6594, the API allows 200 KB)."""
    s, r = ctx.s, ctx.res
    filler = "\n".join(f"Line {i:03d}: large template filler text to pass the size limits." for i in range(1, 121))
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "L")
        v = minimal_values(it, mk)
        v[it.desc] = f"[{mk}] Large template start\n{filler}\nEND-{mk}"
        cfg = it.cfg(v)
        size = len(json.dumps(cfg))
        c, b, sec = s.add_template(it.body(f"QA NT Large - {it.label} - {ctx.run}", cfg))
        tid = (b.get("data") or {}).get("template_id")
        if not tid:
            msg = str(b.get("message") or "")
            generic = c in (500, None) or not msg or ("error occurred" in msg.lower() and len(msg) < 30)
            r.put("NT_CODE_002", key, "DEFECT" if generic else "INFO",
                  f"{size} characters of template data refused: HTTP {c} '{msg[:100]}'")
            continue
        made.append(str(tid))
        c2, got, _ = s.template(tid)
        cj = got.get("config_json")
        same = cj == cfg
        back = len(cj if isinstance(cj, str) else json.dumps(cj)) if cj is not None else 0
        since = N.now_utc()
        c3, data, whole = s.test_button(it.svc_id, tid)
        rows = wait_tickets(ctx, it, mk, since, events=(key == "snowev"), timeout=240) if ok_code(data) else []
        tk = full_ticket(ctx, it, rows[-1]) if rows else {}
        _, desc = split_text(it, tk) if rows else ("", "")
        probs, note = [], ""
        if not same:
            probs.append(f"read back DIFFERS: sent {size} characters, got {back}")
        if not rows:
            probs.append(f"test button: {data.get('message') or whole.get('message')} "
                         f"(code {data.get('response_code')}); no ticket with the template")
        elif f"END-{mk}" not in desc:
            if DEF[key]["tool"] == "snow" and len(desc) >= 3900:
                note = f"ticket text cut at {len(desc)} characters by the ServiceNow field size (not Site24x7)"
            else:
                probs.append(f"ticket text cut: {len(desc)} characters, the end line is missing")
        st = "DEFECT" if probs else "INFO" if note else "PASS"
        r.put("NT_CODE_002", key, st,
              f"{size} characters saved in {sec}s; read back {'complete' if same else 'NOT complete'}; "
              f"{'; '.join(probs + ([note] if note else [])) or 'ticket has every line'}",
              ref(ctx, it, tk) if rows else None)


def code_templates(ctx, made):
    """One 'QA NT Code' template per integration for NT_CODE_004 / 005 /
    006 / 014. If the server refuses the unknown placeholders at save, that
    is NT_CODE_004's result and the rest is saved without them."""
    s, r = ctx.s, ctx.res
    out = {}
    for key, it in ctx.its.items():
        mk = ctx.mark(it, "C")
        mapping = mapping_for(it)
        if key == "snowev":     # NT_CODE_014: DOWN row only, no UP / other rows
            mapping = {g: [row for row in rows if row[0] == "down"] for g, rows in mapping.items()}
        name = f"QA NT Code - {it.label} - {ctx.run}"
        tid, with4 = None, True
        for with4 in (True, False):
            values = rich_values(it, mk)
            if it.title:
                values[it.title] = (f"[{mk}] $NOTREAL $monitorname $STATUS_X $MONITORNAME" if with4
                                    else f"[{mk}] $MONITORNAME is $STATUS")
            values[it.desc] = code_description(mk, with4)
            cfg = it.cfg(values, mapping)
            c, b, _ = s.add_template(it.body(name, cfg))
            tid = (b.get("data") or {}).get("template_id")
            if tid:
                break
            if with4:
                msg = str(b.get("message") or "")
                generic = c in (500, None) or not msg or ("error occurred" in msg.lower() and len(msg) < 30)
                r.put("NT_CODE_004", key, "DEFECT" if generic else "PASS",
                      f"template with unknown placeholders refused at save: HTTP {c} '{msg[:100]}'")
        if not tid:
            for cid in ("NT_CODE_005", "NT_CODE_006", "NT_CODE_007", "NT_CODE_011") + \
                    (("NT_CODE_014",) if key == "snowev" else ()):
                r.put(cid, key, "BLOCKED", f"code template refused: HTTP {c} {b.get('message')}")
            continue
        made.append(str(tid))
        out[key] = {"tid": str(tid), "marker": mk, "values": values, "mapping": mapping,
                    "cfg": cfg, "with4": with4, "name": name}
    return out


def code_cycle_text(ctx, mon, tpl):
    """One real DOWN / UP: NT_CODE_004, 005, 006 on DOWN, NT_CODE_014 on UP."""
    r = ctx.res
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()])
    since = N.now_utc()
    if not drive(ctx, mon, "down", "rt")[0]:
        for k, t in tpl.items():
            for cid in ("NT_CODE_004", "NT_CODE_005", "NT_CODE_006"):
                if cid != "NT_CODE_004" or t["with4"]:
                    r.put(cid, k, "BLOCKED", "monitor did not go DOWN")
            if k == "snowev":
                r.put("NT_CODE_014", k, "BLOCKED", "monitor did not go DOWN")
        drive(ctx, mon, "up")
        return
    for k, t in tpl.items():
        it = ctx.its[k]
        rows = wait_tickets(ctx, it, t["marker"], since, events=(k == "snowev"), fresh=True)
        if not rows:
            for cid in ("NT_CODE_004", "NT_CODE_005", "NT_CODE_006"):
                if cid != "NT_CODE_004" or t["with4"]:
                    r.put(cid, k, "DEFECT", f"DOWN: no ticket with the code template text in {it.label}")
            continue
        remember(it, t["marker"], rows)
        tk = full_ticket(ctx, it, rows[-1])
        tref = ref(ctx, it, tk)
        title, desc = split_text(it, tk)
        # NT_CODE_004
        if t["with4"]:
            def left(txt):
                out = [x for x in CODE_TOKENS4 if x in txt]
                if "DOWN_X" in txt:
                    out.append("$STATUS_X shown as DOWN_X")
                return out
            lt, ld = left(title), left(desc)
            u4 = re.search(r"U4:[ \t]*([^\n]*)", desc)
            r.put("NT_CODE_004", k, "DEFECT" if lt or ld else "PASS",
                  (f"subject: {lt or 'clean'} ({title[:90]!r}); " if it.title else "")
                  + f"description: {ld or 'clean'} (line shown: {u4.group(1)[:90] if u4 else 'removed'!r})", tref)
        # NT_CODE_005
        probs = [f"${p} not replaced" for p in HIDDEN5 if "$" + p in desc]
        m = re.search(r"MID:[ \t]*(\S+)", desc)
        if not m or m.group(1) != str(mon["mid"]):
            probs.append(f"$MONITOR_ID gave {m.group(1) if m else 'nothing'}, expected {mon['mid']}")
        for lab, p in (("ITI", "INCIDENT_TIME_ISO"), ("ATI", "ALERT_TIME_ISO")):
            m = re.search(lab + r":[ \t]*(\S+)", desc)
            if not (m and re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", m.group(1))):
                probs.append(f"${p} gave {m.group(1) if m else 'nothing'} (ISO time expected)")
        extra = []
        for lab in ("GT", "FA"):
            m = re.search(lab + r":[ \t]*([^\n]*)", desc)
            extra.append(f"{lab}={m.group(1)[:40]!r}" if m else f"{lab} line removed (empty)")
        r.put("NT_CODE_005", k, "DEFECT" if probs else "PASS",
              f"{'; '.join(probs) or 'MONITOR_ID and the ISO times replaced'}; {', '.join(extra)}", tref)
        # NT_CODE_006
        a, d = "KEEP006A" in desc, "KEEP006D" in desc
        lab = "Failed child:" in desc
        m = re.search(r"Failed child:[ \t]*\n[ \t]*([^\n]+)", desc)
        nxt = m.group(1).strip() if m else ""
        # The line after the label is our own text when the value is empty:
        # KEEP006D (kept) or END-<marker> (KEEP006D was removed). Only any
        # other text is a real value (J9, 8 Dec: END- was misread as a value).
        child = "" if nxt.startswith(("KEEP006D", "END-")) else nxt
        if child:
            r.put("NT_CODE_006", k, "INCONCLUSIVE",
                  f"$FAILED_CHILD_RESOURCE had a value ({child[:60]!r}), so the empty case did not happen", tref)
        else:
            r.put("NT_CODE_006", k, "PASS" if a and d else "DEFECT",
                  f"line above the label kept: {a}; line after the empty value kept: {d}; "
                  f"label 'Failed child:' {'kept' if lab else 'removed (label of an empty value)'}", tref)
    since = N.now_utc()
    drive(ctx, mon, "up")
    if "snowev" in tpl:
        ev, t = ctx.its["snowev"], tpl["snowev"]
        deadline, evs = time.time() + 300, []
        while time.time() < deadline:
            evs = wait_tickets(ctx, ev, t["marker"], since, events=True, timeout=1)
            if any(str(x.get("severity")) in ("0", "5") for x in evs):
                break
            time.sleep(20)
        sev = [str(x.get("severity")) for x in evs]
        okc = any(x in ("0", "5") for x in sev)
        r.put("NT_CODE_014", "snowev", "PASS" if okc else "DEFECT",
              f"template has a DOWN row only; UP events {len(evs)}, severities {sev or 'none'} "
              f"(0 = Clear, 5 = OK): alert {'cleared' if okc else 'NOT cleared'}")


def code_two_templates(ctx, mon, tpl, made):
    """NT_CODE_007: two templates of one integration in one profile."""
    s, r = ctx.s, ctx.res
    second = {}
    for k, t in tpl.items():
        it = ctx.its[k]
        mk2 = ctx.mark(it, "T2")
        v = minimal_values(it, mk2)
        v[it.desc] = f"[{mk2}] second template of the same integration"
        c, b, _ = s.add_template(it.body(f"QA NT Second - {it.label} - {ctx.run}", it.cfg(v, mapping_for(it))))
        tid2 = (b.get("data") or {}).get("template_id")
        if not tid2:
            r.put("NT_CODE_007", k, "BLOCKED", f"second template refused: HTTP {c} {b.get('message')}")
            continue
        made.append(str(tid2))
        second[k] = {"tid": str(tid2), "marker": mk2}
    if not second:
        return
    c, p = s.profile(mon["np"])
    tids = [tpl[k]["tid"] for k in tpl] + [x["tid"] for x in second.values()]
    cs, bs = s.save_profile(mon["np"], p, templates=tids)
    c2, back = s.profile(mon["np"])
    got = set(map(str, back.get("notificationTemplates") or []))
    both = {k for k in second if tpl[k]["tid"] in got and second[k]["tid"] in got}
    for k in second:
        if k not in both:
            r.put("NT_CODE_007", k, "PASS",
                  f"the API did not keep both templates of one integration (save HTTP {cs} "
                  f"'{str(bs.get('message'))[:60]}'; linked {sorted(got)})")
    if not both:
        return
    since = N.now_utc()
    reached = drive(ctx, mon, "down", "rt")[0]
    for k in both:
        it = ctx.its[k]
        if not reached:
            r.put("NT_CODE_007", k, "BLOCKED", "monitor did not go DOWN")
            continue
        ev = k == "snowev"
        r1 = wait_tickets(ctx, it, tpl[k]["marker"], since, events=ev, fresh=True, timeout=200)
        r2 = wait_tickets(ctx, it, second[k]["marker"], since, events=ev, fresh=True, timeout=60 if r1 else 200)
        remember(it, tpl[k]["marker"], r1)
        remember(it, second[k]["marker"], r2)
        if not r1 and not r2:
            st, d = "DEFECT", "no ticket from either template"
        elif r1 and r2:
            st, d = "DEFECT", "BOTH templates applied (two tickets for one alert)"
        elif r2:
            st, d = "PASS", "only the newest template applied (the screen also keeps the newest)"
        else:
            st, d = "INFO", "only the OLDER template applied; the screen would keep the newest"
        tk = full_ticket(ctx, it, (r2 or r1)[-1]) if (r1 or r2) else None
        r.put("NT_CODE_007", k, st, f"both linked; DOWN: {d}", ref(ctx, it, tk) if tk else None)
    drive(ctx, mon, "up")
    link_profile(ctx, mon, [t["tid"] for t in tpl.values()])


def code_trouble_off(ctx, mon, tpl):
    """NT_CODE_008: our own 'QA NT ServiceNow Incident' with TROUBLE alerts
    off. The setting is put back at the end (also after a stopped run)."""
    s, r = ctx.s, ctx.res
    it, t = ctx.its.get("snow"), tpl.get("snow")
    if not it or not t:
        return
    sid = it.svc_id
    c, b = s.w("GET", f"/integration/service_now/{sid}")
    d = b.get("data") or {}
    if not d:
        r.put("NT_CODE_008", "snow", "BLOCKED", f"integration unreadable (HTTP {c})")
        return
    body = snow_body(d)
    orig = d.get("trouble_alert")
    ctx.assets["code008_restore"] = {"sid": sid, "trouble_alert": orig}
    save_assets(ctx.assets)
    try:
        body["trouble_alert"] = False
        c1, b1 = s.w("PUT", f"/integration/service_now/{sid}", body)
        c2, b2 = s.w("GET", f"/integration/service_now/{sid}")
        now_off = (b2.get("data") or {}).get("trouble_alert") in (False, "false", 0, "0")
        if c1 != 200 or not now_off:
            r.put("NT_CODE_008", "snow", "BLOCKED",
                  f"could not switch TROUBLE alerts off: HTTP {c1} {str(b1.get('message'))[:80]}")
            return
        r.note(f"{it.svc_name}: TROUBLE alerts switched OFF for NT_CODE_008 (was {orig})")
        link_profile(ctx, mon, [x["tid"] for x in tpl.values()])
        since = N.now_utc()
        if not drive(ctx, mon, "trouble", "kw")[0]:
            r.put("NT_CODE_008", "snow", "BLOCKED", "monitor did not go TROUBLE")
            return
        time.sleep(150)
        try:
            incs = ctx.tools["snow"].find(t["marker"], since)
        except N.ToolError as e:
            r.put("NT_CODE_008", "snow", "BLOCKED", f"ServiceNow unreadable: {e}")
            return
        with SEEN_LOCK:
            old = SEEN.get(("snow", t["marker"]), set())
        incs = [x for x in incs if row_id(x) not in old]
        mine = [x for x in alert_rows(ctx, mon, since) if x["to"] == it.svc_name]
        r.put("NT_CODE_008", "snow", "DEFECT" if incs else "PASS",
              f"TROUBLE with the integration's TROUBLE alerts off and a TROUBLE mapping row: "
              f"incidents {len(incs)} (want 0); alert log rows for {it.svc_name}: {len(mine)}",
              incs[0].get("number") if incs else None)
    finally:
        body["trouble_alert"] = True if orig is None else orig
        c3, _ = s.w("PUT", f"/integration/service_now/{sid}", body)
        r.note(f"{it.svc_name}: TROUBLE alerts put back to {body['trouble_alert']} (HTTP {c3})")
        if c3 == 200:
            ctx.assets.pop("code008_restore", None)
            save_assets(ctx.assets)
        drive(ctx, mon, "up")


def code_test_unmapped(ctx, tpl):
    """NT_CODE_011: Test button with a template of another integration."""
    s, r = ctx.s, ctx.res
    for k in tpl:
        it = ctx.its[k]
        other = next((o for o in tpl if ctx.its[o].type != it.type), None)
        if not other:
            r.put("NT_CODE_011", k, "BLOCKED", "needs a second integration type in this run")
            continue
        c, data, whole = s.test_button(it.svc_id, tpl[other]["tid"])
        msg = data.get("message") or whole.get("message")
        if ok_code(data):
            r.put("NT_CODE_011", k, "DEFECT",
                  f"Test on {it.label} with the {ctx.its[other].label} template said Success "
                  f"(a normal test alert was sent instead of an error): {str(msg)[:80]}")
        else:
            r.put("NT_CODE_011", k, "PASS",
                  f"Test on {it.label} with the {ctx.its[other].label} template refused: "
                  f"{str(msg)[:100]} (code {data.get('response_code') or c})")


def code_temp_integration(ctx, mon, tpl, made):
    """NT_CODE_013 and NT_CODE_009 on a temporary ServiceNow Incident
    integration 'QA NT Temp - <run>', deleted by the case itself."""
    s, r = ctx.s, ctx.res
    it, t = ctx.its.get("snow"), tpl.get("snow")
    if not it or not t:
        return
    c, b = s.w("GET", f"/integration/service_now/{it.svc_id}")
    d = b.get("data") or {}
    body = {k: v for k, v in snow_body(d).items() if k != "type"}
    body.update({"name": f"QA NT Temp - {ctx.run}", "is_incident_api": 1, "selection_type": 2,
                 "monitors": [ctx.assets["monitors"]["values"]["mid"]]})
    c, b = s.w("POST", "/integration/service_now", body)
    tmp = str((b.get("data") or {}).get("service_id") or "")
    if not tmp:
        for cid in ("NT_CODE_013", "NT_CODE_009"):
            r.put(cid, "snow", "BLOCKED", f"could not add the temporary integration: HTTP {c} {b.get('message')}")
        return
    ctx.assets["code_temp_service"] = tmp
    save_assets(ctx.assets)
    r.note(f"created temporary integration QA NT Temp - {ctx.run} ({tmp})")
    try:
        # NT_CODE_013: move the template to the temporary integration
        b13 = it.body(t["name"], t["cfg"])
        b13["thirdparty_service_id"] = [tmp]
        c1, b1, _ = s.edit_template(t["tid"], b13)
        c2, got, _ = s.template(t["tid"])
        back = svc_ids(got)
        since = N.now_utc()
        cn, dn, wn = s.test_button(tmp, t["tid"])
        rn = wait_tickets(ctx, it, t["marker"], since, fresh=True, timeout=240) if ok_code(dn) else []
        remember(it, t["marker"], rn)
        since = N.now_utc()
        co, do, wo = s.test_button(it.svc_id, t["tid"])
        ro = wait_tickets(ctx, it, t["marker"], since, fresh=True, timeout=120) if ok_code(do) else []
        remember(it, t["marker"], ro)
        probs = []
        if c1 != 200:
            probs.append(f"edit refused: HTTP {c1} {str(b1.get('message'))[:60]}")
        if back and (tmp not in back or it.svc_id in back):
            probs.append(f"read back integrations {back} (want only {tmp})")
        if not rn:
            probs.append(f"new integration's Test: {dn.get('message') or wn.get('message')}; no ticket with the template")
        if ro:
            probs.append("the OLD integration still used the template")
        old = ("refused" if not ok_code(do) else "Success with default content (see NT_CODE_011)") if not ro else "used the template"
        r.put("NT_CODE_013", "snow", "DEFECT" if probs else "PASS",
              f"template moved to the temporary integration; {'; '.join(probs) or 'the new integration uses it'}; "
              f"old integration's Test: {old}", ref(ctx, it, full_ticket(ctx, it, rn[-1])) if rn else None)
        s.edit_template(t["tid"], it.body(t["name"], t["cfg"]))     # put it back
        # NT_CODE_009: delete the integration while its template is linked
        mk9 = ctx.mark(it, "D9")
        b9 = it.body(f"QA NT TempDel - {ctx.run}", it.cfg(minimal_values(it, mk9)))
        b9["thirdparty_service_id"] = [tmp]
        c9, bb9, _ = s.add_template(b9)
        tid9 = str((bb9.get("data") or {}).get("template_id") or "")
        if not tid9:
            r.put("NT_CODE_009", "snow", "BLOCKED", f"template on the temporary integration refused: HTTP {c9} {bb9.get('message')}")
            return
        okl, dl = link_profile(ctx, mon, [tid9, t["tid"]])
        started = N.now_utc()
        cd, bd = s.w("DELETE", f"/integration/thirdparty_service/{tmp}")
        if cd == 200:
            ctx.assets.pop("code_temp_service", None)
            save_assets(ctx.assets)
        time.sleep(5)
        cg, g9, _ = s.template(tid9)
        gone = not g9.get("template_id")
        cp, p = s.profile(mon["np"])
        links = set(map(str, p.get("notificationTemplates") or []))
        probs = []
        if cd != 200:
            probs.append(f"integration delete HTTP {cd} {str(bd.get('message'))[:60]}")
        if not gone:
            probs.append("its template is still there")
            made.append(tid9)
        if tid9 in links:
            probs.append("the profile still links the deleted template")
        if t["tid"] not in links:
            probs.append("the OTHER template lost its profile link")
        try:
            acts = [x["action"] for x in s.audit_rows(tid9, started)]
        except Exception:  # noqa: BLE001
            acts = []
        r.put("NT_CODE_009", "snow", "DEFECT" if probs else "PASS",
              f"both templates linked first ({okl}); integration deleted: "
              f"{'; '.join(probs) or 'its template and its link are gone, the other link stays'}; "
              f"audit Delete entry for the template: {'yes' if 'Delete' in acts else 'no'}")
    finally:
        left = ctx.assets.pop("code_temp_service", None)
        if left:
            s.w("DELETE", f"/integration/thirdparty_service/{left}")
            save_assets(ctx.assets)


def code_api_errors(ctx, mon):
    """NT_CODE_010: wrong API calls get a clear error, never 500, and
    leave nothing behind."""
    s, r = ctx.s, ctx.res
    if not ctx.its:
        return
    first = next(iter(ctx.its.values()))
    shared, notes = [], []
    gb = first.body(f"QA NT Ghost - {ctx.run}", first.cfg(minimal_values(first, ctx.mark(first, "G"))))
    c, b, _ = s.edit_template(FAKE_ID, gb)
    tries = [("edit an unknown id", c, b)]
    c, b = s.delete_template(FAKE_ID)
    tries.append(("delete an unknown id", c, b))
    c, d, b = s.template(FAKE_ID)
    tries.append(("read an unknown id", c, b))
    for label, c, b in tries:
        msg = str(b.get("message") or "")[:60]
        if c in (None, 500):
            shared.append(f"{label}: HTTP {c} '{msg}'")
        elif 200 <= c < 300:
            shared.append(f"{label}: HTTP {c} accepted / no error")
        else:
            notes.append(f"{label}: HTTP {c} '{msg}'")
    c, p = s.profile(mon["np"])
    before = sorted(map(str, p.get("notificationTemplates") or []))
    cp, bp = s.save_profile(mon["np"], p, templates=[FAKE_ID])
    c2, back = s.profile(mon["np"])
    after = sorted(map(str, back.get("notificationTemplates") or []))
    if FAKE_ID in after:
        shared.append("profile saved with a template id that does not exist")
    elif cp in (None, 500):
        shared.append(f"profile with an unknown template id: HTTP {cp} '{str(bp.get('message'))[:60]}'")
    else:
        notes.append(f"profile with an unknown template id: HTTP {cp} '{str(bp.get('message'))[:60]}'")
    if after != before:
        notes.append(f"profile links changed {before} -> {after}, put back")
        link_profile(ctx, mon, before)
    for k, it in ctx.its.items():
        b0 = it.body(f"QA NT NoInteg - {ctx.run}", it.cfg(minimal_values(it, ctx.mark(it, "O"))))
        b0["thirdparty_service_id"] = []
        c, b, _ = s.add_template(b0)
        tid = (b.get("data") or {}).get("template_id")
        own, notes_k = [], ""
        if tid:
            own.append("template SAVED without an integration (orphan, deleted now)")
            s.delete_template(tid)
        elif c in (None, 500):
            own.append(f"no integration id: HTTP {c} '{str(b.get('message'))[:60]}'")
        else:
            notes_k = f"no integration id: HTTP {c} '{str(b.get('message'))[:60]}'"
        probs = own + shared
        r.put("NT_CODE_010", k, "DEFECT" if probs else "PASS",
              "; ".join(probs + ([notes_k] if notes_k else []) + notes)[:1500])


# ================================================== EVT_011 (last) =======
def evt_switch(ctx):
    s, r = ctx.s, ctx.res
    ev = ctx.its.get("snowev")
    if not ev:
        return
    mon = ctx.assets["monitors"]["new"]
    c, b = s.w("GET", f"/integration/service_now/{ev.svc_id}")
    d = b.get("data") or {}
    body = {k: v for k, v in d.items() if k not in ("service_id", "service_status", "is_edit_allowed")}
    try:
        body["is_incident_api"] = 1
        c1, b1 = s.w("PUT", f"/integration/service_now/{ev.svc_id}", body)
        if c1 != 200:
            r.put("NT_EVT_011", "snowev", "BLOCKED", f"could not switch to Incident: HTTP {c1} {b1.get('message')}")
            return
        mk = ctx.mark(ev, "SW")
        it = ctx.its.get("snow")
        cfg_it = it or ev
        tv = minimal_values(cfg_it, mk) if it else {}
        tid = None
        if it:
            body_t = {"template_name": f"QA NT Switch - {ctx.run}", "description": "NT pipeline, safe to delete",
                      "thirdparty_type": 11, "thirdparty_service_id": [ev.svc_id],
                      "config_json": it.cfg(tv)}
            c2, b2, _ = s.add_template(body_t)
            tid = (b2.get("data") or {}).get("template_id")
        link_profile(ctx, mon, [tid] if tid else [])
        since = N.now_utc()
        drive(ctx, mon, "down", "rt")
        time.sleep(60)
        incs = ctx.tools["snow"].find(mk, since)
        evs = ctx.tools["snow"].find_events(mk, since)
        r.put("NT_EVT_011", "snowev", "PASS" if incs and not evs else "DEFECT",
              f"after switching to Incident: incidents with the Incident template {len(incs)}, events {len(evs)}",
              incs[0].get("number") if incs else None)
        drive(ctx, mon, "up")
        link_profile(ctx, mon, [])
        if tid:
            s.delete_template(tid)
    finally:
        body["is_incident_api"] = 2
        s.w("PUT", f"/integration/service_now/{ev.svc_id}", body)


# ================================================================ main ===
def not_run(ctx):
    keys = list(ctx.its) or ctx.args.integrations
    for (case, integ, should) in C.catalog(ctx.args.integrations, ctx.args.level):
        if (case[0], integ) in ctx.res.rows:
            continue
        if not should:
            continue
        ctx.res.put(case[0], integ, "BLOCKED", "NOT RUN: no result was written for this case")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nt-integrations", default="sdp,snow,snowev,halo,fs")
    ap.add_argument("--nt-level", default="full", choices=("full", "basic"))
    a, _ = ap.parse_known_args()
    a.integrations = [x.strip() for x in a.nt_integrations.split(",") if x.strip() in DEF]
    a.level = a.nt_level
    ctx = Ctx(a)
    log(f"NT pipeline {ctx.run}: {', '.join(a.integrations)} | level {a.level} | {ctx.s.grid}")
    try:
        setup(ctx)
        form_checks(ctx)
        accent_check(ctx)
        if N.env("NT_ONLY") == "setup":
            raise SystemExit(0)
        if ctx.full:
            negative_checks(ctx)
            html_check(ctx)
        threads = [threading.Thread(target=_safe, args=(ctx, f), name=f.__name__)
                   for f in ([new_track, existing_track] + ([sweep_track, values_track] if ctx.full else []))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        delete_checks(ctx)
        _safe(ctx, code_audit)
        if ctx.full:
            _safe(ctx, code_track)
            evt_switch(ctx)
    except Exception as e:  # noqa: BLE001
        log(traceback.format_exc())
        ctx.res.note(f"RUN STOPPED: {e}")
        ctx.res.meta["stopped"] = str(e)
    finally:
        for role, mon in (ctx.assets.get("monitors") or {}).items():
            try:
                drive(ctx, mon, "up")
            except Exception:  # noqa: BLE001
                pass
        not_run(ctx)
        ctx.res.meta["finished"] = datetime.now().isoformat(timespec="seconds")
        ctx.res.save()
    worst = max((RANK[r["status"]] for r in ctx.res.rows.values()), default=0)
    log(f"done: {len(ctx.res.rows)} results -> {OUT}")
    rc = 0 if worst <= RANK["INFO"] else 1 if worst <= RANK["INCONCLUSIVE"] else 2
    if rc == 0 and ctx.res.meta.get("uncovered"):
        rc = 1   # a new NT integration on the account: build turns YELLOW so it is seen
        log("new integration with Notification Template found, not covered yet -> build YELLOW")
    sys.exit(rc)


def _safe(ctx, fn):
    try:
        fn(ctx)
    except Exception as e:  # noqa: BLE001
        log(traceback.format_exc())
        ctx.res.note(f"{fn.__name__} stopped: {e}")


if __name__ == "__main__":
    main()
