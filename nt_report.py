#!/usr/bin/env python3
"""
nt_report.py - turn accounts/<acct>/nt_results.json into one SHORT page.

  reports/nt_report_<time>.html   the report (also copied to nt_latest.html)
  reports/nt_junit.xml            for the Jenkins test trend

Page layout (short on purpose):
  1. Verdict line
  2. One row per integration: New template / Existing template / sheet cases
  3. Issues: one row per problem (the same problem on several integrations
     is ONE row), new problems first, then known defects
  4. Every case, folded per integration (click to open)
"""
import html
import re
import json
import os
import shutil
import sys
from datetime import datetime
from xml.sax.saxutils import escape

import nt_cases as C

HERE = os.path.dirname(os.path.abspath(__file__))
ACCOUNT = os.environ.get("S247_ACCOUNT", "automation")
ADIR = os.path.join(HERE, "accounts", ACCOUNT)
SRC = os.environ.get("NT_RESULTS") or os.path.join(ADIR, "nt_results.json")
OUTD = os.path.join(ADIR, "reports")
LABEL = {"sdp": "SDP OD", "snow": "ServiceNow Incident", "snowev": "ServiceNow Events",
         "halo": "HaloITSM", "fs": "Freshservice", "glpi": "GLPI (trial)"}
RANK = {"PASS": 0, "INFO": 1, "KNOWN": 2, "INCONCLUSIVE": 3, "BLOCKED": 4, "DEFECT": 5}
WORD = {"PASS": "Pass", "DEFECT": "Defect", "BLOCKED": "Blocked", "INCONCLUSIVE": "Check",
        "KNOWN": "Known defect", "INFO": "Info"}


def e(x):
    return html.escape(str(x if x is not None else ""))


def chip(st):
    return f'<span class="c {st.lower()}">{WORD.get(st, st)}</span>'


def worst(rows):
    w = max((r["status"] for r in rows), key=lambda s: RANK[s], default="PASS")
    # 9 Dec: Info only records what happened (no pass/fail rule), so a column
    # with only Pass and Info shows a green Pass chip; each case still says Info
    return "PASS" if w == "INFO" else w


def main():
    try:
        data = json.load(open(SRC, encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[BLOCKER] no NT results ({exc})")
        sys.exit(2)
    meta, rows = data.get("meta", {}), data.get("results", [])
    integs = [i for i in meta.get("integrations", []) if i in LABEL]
    cases = {c[0]: c for c in C.CASES}
    sheet_ids = {c[0] for c in C.CASES if c[0].startswith("NT_") and not c[0].startswith("NT_CODE_")}
    code_ids = {c[0] for c in C.CASES if c[0].startswith("NT_CODE_")}

    # ---- verdict
    bad = [r for r in rows if r["status"] in ("DEFECT", "BLOCKED")]
    chk = [r for r in rows if r["status"] in ("INCONCLUSIVE", "KNOWN")]
    # 9 Dec: be honest. Behaviour QA accepted as "not a bug", behaviour not
    # decided yet, and results corrected by hand after the run are listed
    # in their own sections and change the banner.
    def seen(r):
        return " | ".join(d.split("] ", 1)[-1] for d in r["details"])
    reviewed = [r for r in rows if "checked by QA, not a bug" in seen(r)]
    open_rows = [r for r in rows if r["id"] == "NT_CODE_007" and "OLDER template applied" in seen(r)]
    open_notes = list(meta.get("open_notes") or [])
    corrected = [r for r in rows if "test corrected" in seen(r) or "re-checked 9 Dec" in seen(r)]
    not_tested = [LABEL[k] for k in ("sdp", "snow", "snowev", "halo", "fs") if k not in integs]
    n_open = len({r["id"] for r in open_rows}) + len(open_notes)
    if not meta.get("finished"):
        verdict, vc = "RUN IN PROGRESS - first-level view, more cases still running", "warn"
    elif meta.get("stopped"):
        verdict, vc = f"RUN STOPPED: {meta['stopped']}", "bad"
    elif bad:
        verdict, vc = f"NOT OK - {len({r['id'] for r in bad})} problem(s) need a look", "bad"
    elif chk:
        verdict, vc = "OK - only known defects / checks", "warn"
    elif meta.get("uncovered"):
        verdict, vc = "OK - all tested cases pass, but a NEW integration with Notification Template needs adding (see below)", "warn"
    elif n_open:
        verdict, vc = (f"NO FAILURES in the main template features - {len({r['id'] for r in reviewed})} behaviour(s) "
                       f"reviewed by QA as not a bug, {n_open} item(s) still open (see below)"), "warn"
    else:
        verdict, vc = "ALL PASS", "good"
    total = len(rows)
    passed = sum(1 for r in rows if r["status"] in ("PASS", "INFO"))

    # ---- one row per integration
    summ = []
    tickets_all = 0
    for i in integs:
        mine = [r for r in rows if r["integ"] == i]
        a = [r for r in mine if r["id"].startswith("A-")]
        b = [r for r in mine if r["id"].startswith("B-")]
        tp = sum(1 for r in mine if r["status"] in ("PASS", "INFO"))
        # tickets checked: every ticket a case looked at, plus the value-sweep tickets (A-07)
        tk = {t for r in mine for t in r.get("tickets", [])}
        sweep = 0
        for r in mine:
            if r["id"] == "A-07":
                for d in r["details"]:
                    m = re.search(r"\] (\d+) tickets \(", d)
                    if m:
                        sweep += int(m.group(1))
        n_tk = len(tk) + sweep
        tickets_all += n_tk
        summ.append(
            f"<tr><td><b>{e(LABEL[i])}</b><div class='s'>{e((meta.get('integration_names') or {}).get(i, ''))}</div></td>"
            f"<td>{chip(worst(mine)) if mine else '-'}</td>"
            f"<td>{chip(worst(a)) if a else '-'}</td><td>{chip(worst(b)) if b else '-'}</td>"
            f"<td><b>{tp} of {len(mine)}</b> <span class='s'>pass</span></td>"
            f"<td>{n_tk}</td></tr>")

    # ---- issues, merged across integrations
    groups = {}
    for r in rows:
        if r["status"] in ("PASS", "INFO"):
            continue
        last = r["details"][-1]
        key = (r["id"], r["status"])
        g = groups.setdefault(key, {"id": r["id"], "status": r["status"], "integs": [],
                                    "seen": last, "tickets": []})
        g["integs"].append(LABEL.get(r["integ"], r["integ"]))
        g["tickets"] += [f"{LABEL.get(r['integ'], r['integ'])} {t}" for t in r["tickets"][:2]]
    order = sorted(groups.values(), key=lambda g: (-RANK[g["status"]], g["id"]))

    def issue_rows(sel):
        out = []
        for g in order:
            if not sel(g["status"]):
                continue
            who = "all ticked integrations" if len(g["integs"]) == len(integs) > 1 else ", ".join(g["integs"])
            seen = g["seen"].split("] ", 1)[-1]
            out.append(f"<tr><td>{chip(g['status'])}</td><td><b>{e(g['id'])}</b><div class='s'>{e(who)}</div></td>"
                       f"<td>{e(cases.get(g['id'], ('', '', (), ''))[3])}</td>"
                       f"<td>{e(seen[:260])}<div class='s'>{e(', '.join(g['tickets'][:4]))}</div></td></tr>")
        return "".join(out)
    new_rows = issue_rows(lambda s: s in ("DEFECT", "BLOCKED", "INCONCLUSIVE"))
    known_rows = issue_rows(lambda s: s == "KNOWN")

    def plain_rows(sel_rows, pick):
        grp = {}
        for r in sel_rows:
            g = grp.setdefault(r["id"], {"integs": [], "seen": pick(r)})
            g["integs"].append(LABEL.get(r["integ"], r["integ"]))
        out = []
        for cid, g in sorted(grp.items()):
            who = "all ticked integrations" if len(g["integs"]) == len(integs) > 1 else ", ".join(g["integs"])
            out.append(f"<tr><td><b>{e(cid)}</b><div class='s'>{e(who)}</div></td>"
                       f"<td>{e(cases.get(cid, ('', '', (), ''))[3])}</td><td>{e(g['seen'][:300])}</td></tr>")
        return "".join(out)

    def last_with(r, word):
        for d in reversed(r["details"]):
            if word in d:
                return d.split("] ", 1)[-1]
        return r["details"][-1].split("] ", 1)[-1]
    reviewed_rows = plain_rows(reviewed, lambda r: last_with(r, "checked by QA, not a bug"))
    open_html = plain_rows(open_rows, lambda r: last_with(r, "OLDER") + " - not decided yet: is the older template the right one?")
    open_html += "".join(f"<tr><td><b>Run note</b></td><td></td><td>{e(n)}</td></tr>" for n in open_notes)
    corrected_rows = plain_rows(corrected, lambda r: last_with(r, "9 Dec"))

    # ---- every case, folded per integration
    by = {(r["id"], r["integ"]): r for r in rows}
    folds = []
    for i in integs:
        lines = []
        for c in C.CASES:
            if i not in c[2]:
                continue
            r = by.get((c[0], i))
            if not r:
                lines.append(f"<tr><td class='id'>{e(c[0])}</td><td>{e(c[3])}</td><td class='s'>"
                             f"{'still running' if not meta.get('finished') else 'not in this level'}</td><td></td></tr>")
                continue
            tk = ", ".join(r["tickets"][:3])
            lines.append(f"<tr><td class='id'>{e(c[0])}</td><td>{e(c[3])}</td><td>{chip(r['status'])}</td>"
                         f"<td class='s'>{e(r['details'][-1].split('] ', 1)[-1][:180])}"
                         f"{(' · ' + e(tk)) if tk else ''}</td></tr>")
        n = sum(1 for c in C.CASES if i in c[2] and by.get((c[0], i), {}).get("status") in ("PASS", "INFO"))
        tot = sum(1 for c in C.CASES if i in c[2] and (c[0], i) in by)
        folds.append(f"<details><summary><b>{e(LABEL[i])}</b> - {n} of {tot} pass (click to see every case)</summary>"
                     f"<table><tr><th>Case</th><th>What is checked</th><th>Result</th><th>What was seen</th></tr>"
                     f"{''.join(lines)}</table></details>")

    events = "".join(f"<li>{e(x)}</li>" for x in data.get("events", []))
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Notification Template Report</title>
<style>
:root{{--bg:#fff;--fg:#1d2330;--mut:#667085;--line:#e4e7ec;--card:#f6f7f9;--g:#0f7b3f;--gb:#e7f6ec;
--b:#b42318;--bb:#fdecea;--w:#9a6700;--wb:#fff6db;--i:#175cd3;--ib:#e8f0fe}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#12151b;--fg:#e6e8ec;--mut:#98a2b3;--line:#2a2f3a;
--card:#1a1e26;--g:#5fd38d;--gb:#173323;--b:#ff8a80;--bb:#3a1d1b;--w:#f5c451;--wb:#3a3117;--i:#8ab4ff;--ib:#1b2740}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:1100px;margin:0 auto;padding:18px 16px 50px}}
h1{{font-size:20px;margin:0}} h2{{font-size:15px;margin:22px 0 6px}}
.s{{color:var(--mut);font-size:12px}} .v{{margin:12px 0;padding:10px 14px;border-radius:8px;font-weight:700}}
.v.good{{background:var(--gb);color:var(--g)}} .v.bad{{background:var(--bb);color:var(--b)}} .v.warn{{background:var(--wb);color:var(--w)}}
.wrap{{overflow-x:auto}} table{{border-collapse:collapse;width:100%}}
th,td{{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}}
th{{background:var(--card);font-size:11px;text-transform:uppercase;color:var(--mut)}}
.c{{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;font-weight:600;white-space:nowrap}}
.pass{{background:var(--gb);color:var(--g)}} .defect,.blocked{{background:var(--bb);color:var(--b)}}
.known,.inconclusive{{background:var(--wb);color:var(--w)}} .info{{background:var(--ib);color:var(--i)}}
details{{border:1px solid var(--line);border-radius:8px;margin:6px 0;padding:6px 10px}} summary{{cursor:pointer}}
td.id{{white-space:nowrap;font-weight:600}}
</style></head><body><main>
<h1>Notification Template Report</h1>
<div class="s">{e(meta.get('account'))} · {e(meta.get('grid'))} · level {e(meta.get('level'))} · {e(meta.get('job'))} {e(meta.get('build'))}
 · {e(meta.get('started'))} to {e(meta.get('finished'))} · {passed} of {total} results pass</div>
<div class="v {vc}">{e(verdict)}</div>
{('<div class="v warn">New integration(s) with Notification Template support found, NOT covered by this pipeline yet: '
  + e(', '.join(meta.get('uncovered'))) + '</div>') if meta.get('uncovered') else ''}
<div class="wrap"><table><tr><th>Integration</th><th>Overall</th><th>New template (A-)</th><th>Existing template (B-)</th><th>Total test cases</th><th>Tickets checked</th></tr>
{''.join(summ)}</table></div>
<div class="s">Overall = worst result of every case for that tool. Total test cases = every case run for that tool in this {e(meta.get('level'))} run ({passed} of {total} pass in all): new template, existing template, QA sheet cases and extra checks from the product code. Tickets checked = tickets / events opened in the tool and compared ({tickets_all} in all), including the value sweep through the Test button.</div>
<h2>Needs a look</h2>
<div class="wrap"><table><tr><th>Result</th><th>Case</th><th>What is checked</th><th>What was seen</th></tr>
{new_rows or "<tr><td colspan=4>Nothing - every case passed.</td></tr>"}</table></div>
<h2>Known defects, seen again</h2>
<div class="wrap"><table><tr><th>Result</th><th>Case</th><th>What is checked</th><th>What was seen</th></tr>
{known_rows or "<tr><td colspan=4>None.</td></tr>"}</table></div>
<h2>Open - not decided yet</h2>
<div class="wrap"><table><tr><th>Case</th><th>What is checked</th><th>What was seen</th></tr>
{open_html or "<tr><td colspan=3>None.</td></tr>"}</table></div>
<h2>Seen, reviewed by QA as not a bug</h2>
<div class="s">These behaviours still happen. They show Pass because QA reviewed them and accepted them; they were not proven against the product rules.</div>
<div class="wrap"><table><tr><th>Case</th><th>What is checked</th><th>What was seen</th></tr>
{reviewed_rows or "<tr><td colspan=3>None.</td></tr>"}</table></div>
<h2>Corrected after the run</h2>
<div class="wrap"><table><tr><th>Case</th><th>What is checked</th><th>Why and evidence</th></tr>
{corrected_rows or "<tr><td colspan=3>None.</td></tr>"}</table></div>
{('<h2>Not tested in this run</h2><div>' + e(', '.join(not_tested)) + '</div>') if not_tested else ''}
<h2>Every case</h2>
{''.join(folds)}
<details><summary class="s">Run log</summary><ul class="s">{events}</ul></details>
<p class="s">New template = made, tested and deleted in this run (A-..). Existing template = kept on the account
and tested every run (B-..). Sheet cases use the ids of "Notification Template - QA". Code review cases (NT_CODE_..) come from reading the product code (1 Dec). Check = could not be
decided automatically; Known defect = product issue already reported.</p>
</main></body></html>"""
    os.makedirs(OUTD, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = os.path.join(OUTD, f"nt_report_{stamp}.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    shutil.copyfile(out, os.path.join(OUTD, "nt_latest.html"))
    tc = []
    for r in rows:
        name = escape(f"{r['id']} {LABEL.get(r['integ'], r['integ'])}")
        msg = escape(r["details"][-1][:500])
        if r["status"] in ("DEFECT", "BLOCKED"):
            tc.append(f'<testcase classname="NT.{r["integ"]}" name="{name}"><failure message="{msg}"/></testcase>')
        elif r["status"] in ("INCONCLUSIVE", "KNOWN"):
            tc.append(f'<testcase classname="NT.{r["integ"]}" name="{name}"><skipped message="{msg}"/></testcase>')
        else:
            tc.append(f'<testcase classname="NT.{r["integ"]}" name="{name}"/>')
    with open(os.path.join(OUTD, "nt_junit.xml"), "w", encoding="utf-8") as fh:
        fh.write(f'<?xml version="1.0" encoding="UTF-8"?><testsuite name="Notification Template" '
                 f'tests="{len(rows)}" failures="{len(bad)}">{"".join(tc)}</testsuite>')
    print(f"  [OK] NT report: {out}")
    print(f"       latest  : {os.path.join(OUTD, 'nt_latest.html')}")


if __name__ == "__main__":
    main()
