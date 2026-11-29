#!/usr/bin/env python3
"""
Site24x7 ITSM Automation — STAGE 5 : ONE COMMAND, ONE REPORT
============================================================

WHAT THIS DOES
    Runs the whole proven flow end to end and turns it into a report you
    can hand to a developer without editing anything by hand.

        stage2b_cycle.py    drive a real alert cycle  (UP -> problem -> UP)
        stage3_verify.py    verify from Site24x7 Alert Logs
        stage4_tickets.py   verify inside each ITSM tool

    Then writes three files into ./reports/ :

        report_<timestamp>.html   for humans / developers
        report_<timestamp>.json   for machines
        junit_<timestamp>.xml     for Jenkins

THE IMPORTANT PART — PASS vs FAIL vs BLOCKED
    A test suite that reports its own broken credentials as an application
    bug is worse than no suite at all. Every integration lands in exactly
    one bucket:

        PASS         ticket created and closed. Working as designed.
        DEFECT       the product misbehaved. A developer must act.
        BLOCKED      WE could not test it (expired cookie, bad ITSM
                     credentials, tool unreachable). NOT a product bug.
        KNOWN        a real problem already triaged — see known_issues.json
        INCONCLUSIVE nothing conclusive in the window. Re-run or widen.

    In the JUnit XML, DEFECT becomes a <failure>. BLOCKED and KNOWN become
    <skipped>. That way an expired session cookie can never turn a Jenkins
    build red and send somebody chasing a bug that does not exist.

USAGE
    Always start through itsm.py -- it picks the grid and account, sets
    every environment variable and refreshes the login cookie first.
    Extra flags are passed straight through to this script:

    python3 itsm.py -g <grid> -a <account>                # full run
    python3 itsm.py -g <grid> -a <account> --skip-cycle   # reuse last cycle
    python3 itsm.py -g <grid> -a <account> --report-only  # rebuild report
    python3 itsm.py -g <grid> -a <account> --dry-run      # plan only

OPTIONAL: known_issues.json
    Put this next to the script to stop already-triaged problems from
    shouting at you every run. Integration names are matched loosely.

        {
          "PagerDuty Automation": "Invalid routing key - config, out of scope"
        }

SAFETY
    This script changes nothing by itself. All monitor changes happen
    inside stage2b_cycle.py, which keeps its own backup-and-restore.
    Reads no secrets, prints no secrets, writes no secrets.
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.sax.saxutils as sx
from datetime import datetime, timedelta, timezone

# Where the CODE lives. The working directory may be a per-account data
# folder, so sibling scripts must be found relative to this file, not cwd.
HERE = os.path.dirname(os.path.abspath(__file__))


def script(name):
    p = os.path.join(HERE, name)
    return p if os.path.isfile(p) else name


STAGE0_RESULT = "stage0_trigger_test.json"
STAGE2_RESULT = "stage2b_result.json"
STAGE3_RESULT = "ticket_verification.json"
STAGE4_RESULT = "stage4_results.json"
KNOWN_ISSUES = "known_issues.json"
# THE INTEGRATION SCOPE FILE. Lists the ONLY integrations this suite is
# responsible for — the hard-coded / mentioned integrations the script
# follows. Anything not named here is ignored everywhere: not trigger-
# tested, not ticket-checked, and never shown in the report, even if it is
# live in the account and raising its own tickets. Optional: when absent,
# every live integration is reported (the old, unfiltered behaviour).
SCOPE_FILE = "scope.json"
REPORT_DIR = "reports"

PASS = "PASS"
DEFECT = "DEFECT"
BLOCKED = "BLOCKED"
KNOWN = "KNOWN"
INCONCLUSIVE = "INCONCLUSIVE"


def log(m=""):
    print(m, flush=True)


def section(t):
    log("\n" + "=" * 70)
    log(t)
    log("=" * 70)


# ==========================================================================
# running the stages
# ==========================================================================

def run_stage(label, argv, dry_run=False):
    """Run one stage, streaming its output live. Returns a result dict."""
    section(label)
    log("  $ " + " ".join(argv))
    if dry_run:
        log("  [DRY RUN] not executed")
        return {"label": label, "cmd": argv, "skipped": True,
                "returncode": None}

    started = datetime.now()
    try:
        proc = subprocess.run(argv, check=False)
        rc = proc.returncode
    except FileNotFoundError:
        log(f"  [BLOCKER] {argv[1]} not found in this folder.")
        return {"label": label, "cmd": argv, "returncode": None,
                "error": f"{argv[1]} not found",
                "seconds": 0, "blocked": True}
    except KeyboardInterrupt:
        log("\n  [ABORTED] you pressed Ctrl+C")
        raise

    secs = (datetime.now() - started).total_seconds()
    log(f"\n  -> exit code {rc}   ({secs:.0f}s)")
    return {"label": label, "cmd": argv, "returncode": rc, "seconds": secs}


# s247_login.js lives in the SAME folder as this script (itsm.py passes the
# exact path in S247_LOGIN_JS). The old default pointed at ~/Documents/qg/,
# which does not exist on the Jenkins server and is not where the suite
# keeps it on the laptop either -- so auto re-login could never work.
LOGIN_JS = os.environ.get("S247_LOGIN_JS") or os.path.join(HERE,
                                                            "s247_login.js")


def relogin_cmd(extra=""):
    """The exact command a human should run to refresh this account's
    cookie. Built from the account/grid itsm.py chose -- never hard-coded."""
    acct = os.environ.get("S247_ACCOUNT") or "<account>"
    grid = os.environ.get("S247_GRID_NAME")
    cmd = f"python3 itsm.py -a {acct}" + (f" -g {grid}" if grid else "")
    return cmd + (f" {extra}" if extra else "")


def open_in_browser(path):
    """Open a file in the default browser, on Mac, Linux or Windows.

    Returns True only if an opener was actually started. On a server with
    no desktop (Jenkins) there is no opener, and we say so plainly instead
    of pretending the report was opened.
    """
    import shutil
    if sys.platform == "darwin":
        opener = ["open"]                    # macOS
    elif sys.platform.startswith("win"):
        try:
            os.startfile(path)               # noqa: S606 (Windows only)
            return True
        except OSError:
            return False
    else:
        opener = ["xdg-open"]                # Linux desktop
    if not shutil.which(opener[0]):
        return False
    try:
        subprocess.Popen(opener + [path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def reload_session():
    """Mint a fresh cookie and load it into this process.

    Two people share each account. When the other person logs out, the
    server kills the session and our cookie dies MID-RUN -- often after
    the 15-minute cycle has already happened. Losing that run to someone
    else's logout is unacceptable, so recover instead of reporting it.
    """
    if not os.path.isfile(LOGIN_JS):
        log(f"  [!! ] cannot auto-recover: {LOGIN_JS} not found.")
        log("        s247_login.js must sit next to run_all.py, or")
        log("        S247_LOGIN_JS must point at it.")
        return False
    log(f"  Re-minting the session cookie with {LOGIN_JS} ...")
    try:
        r = subprocess.run(["node", LOGIN_JS], capture_output=True, text=True,
                           timeout=300, stdin=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        log(f"  [!! ] login script failed: {exc}")
        return False
    if r.returncode != 0:
        log(f"  [!! ] could not log back in automatically "
            f"(s247_login.js exit {r.returncode}).")
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-400:]
        if tail:
            log("        login script said: " + tail.replace("\n", " | "))
        log("        Somebody may have logged the account out. Run:")
        log(f"          {relogin_cmd('--login-only')}")
        return False

    path = os.environ.get("S247_SESSION_FILE", ".session.env")
    if not os.path.isfile(path):
        log(f"  [!! ] login succeeded but the cookie file {path} was not "
            f"written.")
        return False
    n = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                os.environ[k.strip()] = v
                n += 1
    log(f"  [OK ] new session loaded ({n} value(s)) — retrying")
    return n > 0


def load_json(path):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:  # noqa: BLE001
        log(f"  [WARN] could not read {path}: {exc}")
        return None


def cycle_not_driven_reason(cycle):
    """Return a plain-English reason if the alert cycle never put ANY
    monitor into a problem state (so no alert fired and no ticket can
    exist), otherwise None.

    Built only from what stage2b actually recorded -- verdict, error,
    phase-0 statuses and any failed status reads -- so the report states
    the real cause instead of guessing "dead session cookie".
    """
    if not isinstance(cycle, dict):
        return None
    verdict = str(cycle.get("verdict") or "")
    transitions = cycle.get("transitions")
    problem_moves = [t for t in (transitions or [])
                     if str(t.get("state") or "").lower() != "up"]
    if verdict == "PASS" or problem_moves:
        return None
    # An old stage2b result has no "transitions" key at all; only trust an
    # explicit BLOCKED verdict in that case.
    if transitions is None and not verdict.startswith("BLOCKED"):
        return None

    parts = [f"The alert cycle ended with verdict {verdict or 'UNKNOWN'} and "
             f"no monitor ever reached DOWN or TROUBLE, so no alert fired "
             f"and no ticket could be created"]
    phase0 = (cycle.get("phases") or {}).get("0_all_up") or {}
    status = phase0.get("status") or {}
    if status:
        names = {str(m.get("monitor_id")): (m.get("name") or m.get("monitor_id"))
                 for m in (cycle.get("monitors") or [])}
        seen = ", ".join(f"{names.get(str(k), k)}={v}"
                         for k, v in status.items())
        parts.append(f"Monitor status at the end of the 'all UP' wait "
                     f"({phase0.get('secs')}s): {seen}")
    errs = cycle.get("status_read_errors") or []
    if errs:
        codes = sorted({str(e.get("http")) for e in errs})
        parts.append(f"{len(errs)} monitor-status read(s) FAILED (HTTP "
                     f"{', '.join(codes)}) — the grid or the OAuth token was "
                     f"not answering, which usually means the grid was "
                     f"restarting or unhealthy")
    if cycle.get("error"):
        parts.append(f"The alert cycle stopped with: {cycle['error']}")
    if "threshold profile" in str(cycle.get("error") or ""):
        parts.append("Site24x7 accepted the monitor change (HTTP 200) but did "
                     "not save it — see the start-of-run 'Monitor changes not "
                     "saved' check")
    if "threshold profile" in str(cycle.get("error") or ""):
        parts.append("This is a PRODUCT problem on this build (monitor changes "
                     "are not saved), not an integration, login or cookie problem")
    else:
        parts.append("This is NOT an integration defect and NOT a session-cookie "
                     "problem. Check the monitors are UP in the Site24x7 UI and "
                     "the grid is healthy, then re-run")
    return ". ".join(p.rstrip(".") for p in parts) + "."


def file_age_minutes(path):
    if not os.path.isfile(path):
        return None
    delta = datetime.now().timestamp() - os.path.getmtime(path)
    return delta / 60.0


INTEGRATIONS_FILE = "integrations.json"


# Which third-party apps this suite can log into and verify a ticket in.
# Everything else still gets DELIVERY verified from the Alert Logs -- we
# just cannot open the destination and read the ticket back.
ITSM_VERIFIABLE = ("servicenow", "service-now", "snow", "zoho desk",
                   "zohodesk", "servicedesk plus", "sdp", "haloitsm",
                   "halo itsm", "halo", "pagerduty", "topdesk", "top desk",
                   "itoc360", "glpi")


# Site24x7 returns the third-party app as a NUMERIC id and its own UI
# only translates the ones it knows (it shows a bare "43" for HALO). These
# four were read off the account's own Integrations page, matched against
# the ids the API returned for the same rows -- not guessed. Extend it by
# dropping a third_party_apps.json next to the account data:
#     { "43": "HaloITSM", "11": "ServiceNow" }
APP_IDS = {
    "4": "ServiceDesk Plus Cloud",
    "11": "ServiceNow",
    "20": "Zoho Desk",
    "43": "HaloITSM",
    "1": "PagerDuty",
    # The ids below come from the product's own source, not guesses:
    #   Web_Mon  ThirdPartyServices.java  (SLACK 5, ZCLIQ 18, TELEGRAM 21,
    #                                      DISCORD 26)
    #   s247_Integrations ServiceType.java (TOPDESK = 45)
    # The old entry "48": "TOPdesk" was wrong -- the account reports TOPdesk
    # as 45, which is why reports showed "app id 45 (name unknown)".
    "45": "TOPdesk",
    "51": "GLPI",
    "5": "Slack",
    "18": "Zoho Cliq",
    "21": "Telegram",
    "26": "Discord",
    "9": "Microsoft Teams",
    # New framework (s247_Integrations ServiceType / integration-template),
    # confirmed live on the automation account 3 Nov 2026.
    "46": "Mattermost",
    "47": "iTOC360",
}

# COLLABORATION tools: they post a message for every state change and never
# create a ticket. Each state the monitor went through (TROUBLE, DOWN, UP)
# must have its own delivery row, so a missing TROUBLE alert is a defect even
# when DOWN and UP arrived. Decided by the app type, never the name.
# Site24x7's own reference for a delivery when the tool's ticket id is not
# stored: WH_<service_id>_<epoch ms>. Never a ticket number in the tool.
INTERNAL_REF_RE = re.compile(r"^WH_\d+_\d+$")

COLLAB_APPS = ("Slack", "Discord", "Microsoft Teams", "Zoho Cliq", "Telegram",
               "Mattermost")


def app_ids():
    extra = load_json("third_party_apps.json")
    if isinstance(extra, dict):
        merged = dict(APP_IDS)
        merged.update({str(k): str(v) for k, v in extra.items()})
        return merged
    return APP_IDS


def app_label(entry):
    """What to show in an APP column. Never a bare id."""
    t = str(entry.get("type") or "").strip()
    if t and not t.isdigit():
        return t
    ident = str(entry.get("type_id") or t or "").strip()
    known = app_ids().get(ident)
    if known:
        return known
    if ident:
        return f"app id {ident} (name unknown)"
    return "(app type not reported)"


def is_itsm(entry):
    """Classify by the APP TYPE, never by the integration's name.

    "WebHook Sanity HALO" is a webhook, not HALO. Matching on names is how
    a ServiceNow integration called "Snow HALO Sanity" ended up being sent
    to the HALO adapter earlier. The type is what Site24x7 itself says the
    integration is, so use that.
    """
    t = str(entry.get("type") or "").lower().strip()
    if t and not t.isdigit():
        return any(k in t for k in ITSM_VERIFIABLE)
    # numeric id -> resolve through the app map before falling back
    ident = str(entry.get("type_id") or t or "").strip()
    known = app_ids().get(ident)
    if known:
        return any(k in known.lower() for k in ITSM_VERIFIABLE)
    # No usable type -- fall back to the NAME. Exclusions first, because
    # "WebHook Sanity HALO" is a webhook however much HALO is in its name.
    n = str(entry.get("name") or "").lower()
    for bad in ("webhook", "cliq", "alarmsone", "slack",
                "teams", "analytics", "pub/sub", "application manager"):
        if bad in n:
            return False
    NAME_HINTS = ("servicenow", "service-now", "snow", "desk", "sdp",
                  "servicedesk", "halo", "pagerduty", "pager duty")
    return any(k in n for k in NAME_HINTS)


def collab_app(entry):
    """'Slack' / 'Discord' / ... for a collaboration integration, else None."""
    if not entry:
        return None
    label = app_label(entry)
    return label if label in COLLAB_APPS else None


def _ms_to_local(raw):
    """Alert-log _zl_timestamp (epoch ms) -> 'YYYY-MM-DD HH:MM:SS' local."""
    try:
        return datetime.fromtimestamp(int(raw) / 1000).strftime(
            "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return str(raw or "")


def expected_states_for(cycle, monitor_id):
    """The states one monitor went through in this cycle, in order, e.g.
    ['TROUBLE', 'DOWN', 'UP'] or ['DOWN', 'TROUBLE', 'UP']. The baseline UP
    before the first problem state sends no alert, so it is dropped."""
    seq = [str(t.get("observed_status") or "").upper()
           for t in ((cycle or {}).get("transitions") or [])
           if str(t.get("key") or t.get("monitor_id")) == str(monitor_id)]
    while seq and seq[0] == "UP":
        seq.pop(0)
    return [x for x in seq if x]


def collab_check(app, entry, expected):
    """One step per expected state: was it delivered, and was it clean?
    Returns (bucket, headline, detail, info)."""
    deliveries = list(entry.get("deliveries") or [])
    steps, missing, failed = [], [], []
    used = set()
    for state in expected:
        row = next((i for i, d in enumerate(deliveries)
                    if i not in used and d.get("status") == state), None)
        if row is None:
            missing.append(state)
            steps.append({"state": state, "ok": False, "sent_at": None,
                          "message": None,
                          "why": f"no {state} alert was sent to {app}"})
            continue
        used.add(row)
        d = deliveries[row]
        ok = not d.get("failed")
        if not ok:
            failed.append(state)
        steps.append({"state": state, "ok": ok,
                      "sent_at": _ms_to_local(d.get("time_raw")),
                      "message": d.get("message"),
                      "why": None if ok else "Site24x7 logged a FAILED delivery"})
    extra = [d for i, d in enumerate(deliveries) if i not in used]
    route = " → ".join(expected)
    info = {"app": app, "route": route, "steps": steps,
            "extra_rows": [{"status": d.get("status"),
                            "sent_at": _ms_to_local(d.get("time_raw")),
                            "message": d.get("message")} for d in extra],
            "channel_check": "not read back — the hook URL can only post, "
                             "so the message was not re-read from the "
                             "channel (needs a read-only key)"}
    if not expected:
        return (INCONCLUSIVE, f"{app}: the cycle recorded no state changes "
                f"for this monitor", "Nothing to compare the deliveries "
                f"against. Re-run the cycle.", info)
    if missing or failed:
        bad = ", ".join([f"{x} not sent" for x in missing]
                        + [f"{x} failed" for x in failed])
        return (DEFECT, f"{app} did NOT get every alert ({bad})",
                f"The monitor went {route}. {app} must receive one alert per "
                f"state. Site24x7's Alert Logs show: "
                + "; ".join(f"{x['state']} — "
                            + (f"sent {x['sent_at']}" if x["ok"]
                               else x["why"]) for x in steps) + ".", info)
    return (PASS, f"{app} received every alert ({route})",
            f"The monitor went {route} and Site24x7's Alert Logs show one "
            f"successful {app} delivery for each state: "
            + "; ".join(f"{x['state']} at {x['sent_at']}" for x in steps)
            + ".", info)


ITOC_APP = "iTOC360"


def _local_to_utc_iso(text):
    """stage2b's local 'YYYY-MM-DD HH:MM:SS' -> UTC ISO for iTOC360's API."""
    try:
        return (datetime.strptime(text, "%Y-%m-%d %H:%M:%S").astimezone(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def read_itoc360(mid, since, until, fresh, key=None):
    """Read this monitor's alerts INSIDE iTOC360 (itoc360_alerts.js) and keep
    them in itoc360_<key or mid>.json. --report-only reuses the saved file."""
    path = f"itoc360_{key or mid}.json"
    s_utc = _local_to_utc_iso(since)
    if fresh and s_utc:
        argv = ["node", script("itoc360_alerts.js"), "--monitor-id", str(mid),
                "--since", s_utc, "--out", path]
        u_utc = _local_to_utc_iso(until) if until else None
        if u_utc:
            argv += ["--until", u_utc]
        for attempt in (1, 2):
            try:
                subprocess.run(argv, timeout=300)
            except (OSError, subprocess.TimeoutExpired) as exc:
                log(f"  [WARN] iTOC360 read failed: {exc}")
                break
            data = load_json(path) or {}
            # iTOC360 can record the recovery a little after Site24x7 sends
            # it; give an unresolved alert one more minute before judging.
            still_open = [a for a in data.get("alerts") or []
                          if a.get("status") != "RESOLVE"]
            if attempt == 1 and data.get("ok") and still_open:
                log("  [wait] an iTOC360 alert is not resolved yet — "
                    "re-reading in 60s")
                time.sleep(60)
                continue
            break
    return load_json(path)


def _iso_to_local(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")) \
            .astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(text or "")


def itoc360_check(data, expected):
    """Verdict from what iTOC360 itself recorded: one event per state the
    monitor went through, and every alert resolved at the end.
    Returns (bucket, headline, detail, info)."""
    if not data:
        return (BLOCKED, "iTOC360 was not read in this run",
                "The in-tool check did not run, so iTOC360 was not verified. "
                "Not a product verdict.", None)
    if not data.get("ok"):
        return (BLOCKED, "Could not read inside iTOC360",
                f"{data.get('message')}. Not a product verdict.", None)
    alerts = data.get("alerts") or []
    events = sorted(((ev, a) for a in alerts for ev in a.get("events") or []),
                    key=lambda x: str(x[0].get("created_at") or ""))
    route = " → ".join(expected)
    steps, missing, used = [], [], set()
    for state in expected:
        hit = next((i for i, (ev, a) in enumerate(events)
                    if i not in used and str(ev.get("status") or "").upper()
                    == state), None)
        if hit is None:
            missing.append(state)
            steps.append({"state": state, "ok": False, "sent_at": None,
                          "message": None,
                          "why": f"no {state} event recorded in iTOC360"})
            continue
        used.add(hit)
        ev, a = events[hit]
        steps.append({"state": state, "ok": True,
                      "sent_at": _iso_to_local(ev.get("created_at")),
                      "message": f"{ev.get('type')} event in iTOC360 alert "
                                 f"{a.get('id')}",
                      "why": None})
    info = {"app": ITOC_APP, "route": route, "steps": steps,
            "time_label": "Recorded in iTOC360 at",
            "msg_label": "What iTOC360 recorded",
            "alerts": [{"id": a.get("id"), "status": a.get("status"),
                        "created": _iso_to_local(a.get("created_at")),
                        "resolved": _iso_to_local(a.get("resolved_at"))
                        if a.get("resolved_at") else None} for a in alerts]}
    ids = ", ".join(a.get("id") for a in alerts)
    if not alerts:
        return (DEFECT, "Site24x7 sent the alerts, but iTOC360 has NO alert "
                "for this monitor",
                f"The monitor went {route}. iTOC360 was searched for alerts "
                f"with this MONITOR_ID created in the cycle window and none "
                f"exist, so the alerts never became iTOC360 alerts.", info)
    if missing:
        return (DEFECT, f"iTOC360 is missing events ({', '.join(missing)})",
                f"The monitor went {route}. iTOC360 alert(s) {ids} hold: "
                + "; ".join(f"{x['state']} — "
                            + (f"recorded {x['sent_at']}" if x["ok"]
                               else x["why"]) for x in steps) + ".", info)
    open_ = [a for a in alerts if a.get("status") != "RESOLVE"]
    if open_:
        return (DEFECT, "iTOC360 alert NOT resolved after the monitor "
                "recovered",
                f"The monitor went {route} and iTOC360 recorded every event, "
                f"but alert(s) {', '.join(a.get('id') for a in open_)} are "
                f"still '{open_[0].get('status')}' instead of RESOLVE.", info)
    return (PASS, f"Alert created and resolved inside iTOC360 ({route})",
            f"Read inside iTOC360: alert(s) {ids} for this monitor recorded "
            + "; ".join(f"{x['state']} at {x['sent_at']}" for x in steps)
            + ", and the alert is RESOLVE.", info)


def _real_integrations(data):
    """Only genuine integration records: every one has a service_id. An
    older capture also swept in network interfaces (82 switch ports on
    tpt1), which then showed up as 85 INCONCLUSIVE rows."""
    if not isinstance(data, dict):
        return []
    return [i for i in (data.get("integrations") or [])
            if i.get("name") and (i.get("raw") or {}).get("service_id")]


def load_integration_records():
    recs = _real_integrations(load_json(INTEGRATIONS_FILE))
    return recs or None


def load_live_integrations():
    """Names of integrations that CURRENTLY exist in this account.

    Alert Logs are history. An integration deleted last week still has
    rows there, so without this the report lists it as live -- which is
    misleading and makes the whole report suspect. Returns None when the
    list has not been captured, in which case nothing is filtered and the
    report says so.
    """
    names = [str(i.get("name"))
             for i in _real_integrations(load_json(INTEGRATIONS_FILE))]
    return set(names) if names else None


def load_scope():
    """The integration scope — the ONLY integrations this suite follows.

    Returns a dict with two sets:
        {"names": {lowercased names/patterns}, "service_ids": {ids}}
    or None when scope.json is absent (meaning: no filter, report every
    live integration — the original behaviour).

    This is the single source of truth for "which integrations do we care
    about". The script fires trigger tests, checks tickets and reports ONLY
    for these. A new integration someone adds to the automation account —
    even one that creates its own tickets in ITSM — is deliberately ignored
    unless it is listed here, because it is not part of what this script is
    responsible for.
    """
    # CUSTOM TEST (Jenkins job S247-Integrations-Custom-Test, or set by
    # hand): S247_TEST_INTEGRATIONS="Slack Sanity,Snow*" narrows THIS run to
    # those integrations. Not set (the sanity job) = unchanged behaviour.
    custom = [n.strip().lower() for n in
              os.environ.get("S247_TEST_INTEGRATIONS", "").split(",") if n.strip()]
    if custom:
        return {"names": set(custom), "service_ids": set()}
    data = load_json(SCOPE_FILE)
    if not isinstance(data, dict):
        return None
    names = {str(n).strip().lower()
             for n in (data.get("integration_names") or []) if str(n).strip()}
    sids = {str(s).strip()
            for s in (data.get("service_ids") or []) if str(s).strip()}
    if not names and not sids:
        return None
    return {"names": names, "service_ids": sids}


def _name_in_scope(name, scope_names):
    """Case-insensitive match of an integration name against the scope list.
    Supports '*' wildcards so e.g. 'Pager Duty*' matches 'Pager Duty
    Automation'."""
    import fnmatch
    n = str(name or "").strip().lower()
    if not n:
        return False
    for pat in scope_names:
        if n == pat or fnmatch.fnmatch(n, pat):
            return True
    return False


def in_scope(name, scope):
    """True when this integration is one the suite is responsible for.

    When no scope file is configured (scope is None), everything is in
    scope — the suite reverts to its original unfiltered behaviour.
    """
    if scope is None:
        return True
    return _name_in_scope(name, scope.get("names") or set())


def integration_status(name, recs):
    """Return the integration's status string from integrations.json.

    Possible returns:
        'active'     — live and enabled
        'suspended'  — exists but suspended in Site24x7
        'deleted'    — was in alert logs but NOT in integrations.json (removed)
        'unknown'    — integrations.json not captured, can't tell
    """
    if recs is None:
        return "unknown"
    for r in recs:
        if str(r.get("name") or "") == name:
            st = str(r.get("status") or "").lower().strip()
            if st in ("inactive", "suspended", "disabled", "0"):
                return "suspended"
            # service_status from raw: 0=Active, 1=Suspended (Site24x7)
            raw = r.get("raw") or {}
            svc_st = str(raw.get("service_status") or "").strip()
            if svc_st == "1":
                return "suspended"
            return "active"
    # Not found in integrations.json at all — must have been deleted
    return "deleted"


def _host(url):
    """'https://dev1.service-now.com/' -> 'dev1.service-now.com'."""
    from urllib.parse import urlparse
    u = str(url or "").strip()
    if not u:
        return ""
    return (urlparse(u if "://" in u else "https://" + u).hostname or "").lower()


def load_known_issues():
    data = load_json(KNOWN_ISSUES)
    if not isinstance(data, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in data.items()}


def known_note(integration, known):
    # Exact name only. A substring match let an entry for "Desk Sanity"
    # also silence an unrelated integration called "Sanity".
    return known.get((integration or "").strip().lower())


# ==========================================================================
# classification — the heart of the report
# ==========================================================================

def classify(stage3_entry, stage4_entry, known, integ_status="active"):
    """Return (bucket, headline, detail). Never guesses in the product's
    favour, and never blames the product for our own access problems.

    integ_status: 'active' | 'suspended' | 'deleted' | 'unknown'
        Passed in from integrations.json so the report can immediately
        say "this integration was DELETED" or "this integration is SUSPENDED"
        rather than showing confusing INCONCLUSIVE or DEFECT results for
        something that no longer exists.
    """
    integ = stage3_entry.get("integration", "unknown")
    v3 = str(stage3_entry.get("verdict", ""))
    v4 = str((stage4_entry or {}).get("verdict", ""))
    blocked4 = bool((stage4_entry or {}).get("blocked"))

    # ── DELETED ─────────────────────────────────────────────────────────────
    # The integration existed when the alert cycle ran (so it produced rows)
    # but has since been REMOVED from the account. We still show whatever
    # data we have, but the headline says it was deleted so the tester is
    # not confused about why it no longer appears in the UI.
    if integ_status == "deleted":
        note = known_note(integ, known)
        bucket = KNOWN if note else INCONCLUSIVE
        return (bucket,
                "⚠️  Integration was DELETED from this account",
                (f"'{integ}' no longer exists in the Site24x7 account. "
                 f"The findings below are from the alert log rows captured "
                 f"BEFORE it was deleted — they are historical, not current. "
                 f"To test this integration again, re-add it in Site24x7 and "
                 f"re-run the suite."
                 + (f" KNOWN: {note}" if note else "")))

    # ── SUSPENDED ────────────────────────────────────────────────────────────
    # The integration exists but is suspended (service_status=1 in S247).
    # A suspended integration receives no alerts — so zero rows and no
    # tickets is EXPECTED, not a defect. Report it clearly.
    if integ_status == "suspended":
        note = known_note(integ, known)
        bucket = KNOWN if note else BLOCKED
        return (bucket,
                "⏸️  Integration is SUSPENDED in Site24x7",
                (f"'{integ}' is currently SUSPENDED. While suspended it "
                 f"receives no alert deliveries, creates no tickets, and "
                 f"produces no alert log rows. This is expected — re-activate "
                 f"the integration in Site24x7 (Third-Party Integrations → "
                 f"Edit → Activate) and re-run the suite to test it."
                 + (f" KNOWN: {note}" if note else "")))

    note = known_note(integ, known)
    tool_blocked = blocked4 or v4.startswith("BLOCKED")
    no_adapter = v4 in ("NOT CONFIGURED", "NO ADAPTER")
    tool_unavailable = tool_blocked or no_adapter

    caveat = ""
    if tool_unavailable:
        why = ((stage4_entry or {}).get("blocker_detail")
               or v4 or "tool not reachable")
        caveat = (f" NOTE: the destination tool could not be checked ({why}), "
                  f"so the ticket's CURRENT state was not independently "
                  f"confirmed. Re-run once access is restored.")

    # --- 1. product-side evidence outranks any tool-side gap --------------
    # Site24x7's OWN alert logs are independent evidence. If they show the
    # product misbehaved, that finding stands even when we cannot log into
    # the destination tool to confirm it. Downgrading a proven defect to
    # BLOCKED because our ITSM password expired would hide a real bug.
    if v3.startswith("FAIL never closed"):
        bucket = KNOWN if note else DEFECT
        created = stage3_entry.get("created_ticket_ids") or []
        # stage3 writes statuses_seen as TEXT ("UP", "DOWN", "TROUBLE") via
        # its ALERT_STATUS map, not as the numeric codes from the raw log.
        # Accept both forms so this can never silently miss a recovery row.
        seen = {str(s).strip().upper()
                for s in (stage3_entry.get("statuses_seen") or [])}
        failed_st = {str(x).strip().upper()
                     for x in (stage3_entry.get("failed_statuses") or [])}
        # An UP row that FAILED is not a delivered recovery. Reporting a
        # failed delivery as "the tool ignored the recovery" sends a
        # developer to the wrong system entirely.
        delivered = bool(seen & {"UP", "1"}) and not (failed_st & {"UP", "1"})
        recovery_failed = bool(failed_st & {"UP", "1"})
        problem_states = sorted(seen & {"DOWN", "TROUBLE", "CRITICAL",
                                        "0", "2", "3"})
        state_note = (f" Problem states delivered in this cycle: "
                      f"{', '.join(problem_states)}." if problem_states else "")

        # A successful close/update outranks failed rows. Zoho Desk resolves
        # by UPDATE on UP, and one 404 among several rows must not turn a
        # working integration into a failure -- the ticket demonstrably
        # closed.
        # Also check matched_on_up_ticket_ids: stage3's ServiceNow sys_id
        # cross-reference fix may have moved the UP row into closed_on_up
        # after the verdict string was already set — re-check here so we
        # never emit DEFECT when the lifecycle is actually complete.
        resolved = (stage3_entry.get("matched_ticket_ids")
                    or stage3_entry.get("matched_on_up_ticket_ids"))
        if resolved:
            ids = ", ".join(map(str, resolved))
            return (PASS, "Ticket created and resolved",
                    f"Ticket(s) {ids} were created on the problem alert and "
                    f"resolved on recovery. "
                    + (f"{stage3_entry.get('failed_rows')} row(s) in this "
                       f"cycle did fail, but the lifecycle completed, so the "
                       f"integration works. "
                       if stage3_entry.get("failed_rows") else "")
                    + caveat)

        if recovery_failed:
            headline = ("Recovery DELIVERY FAILED — ticket left open")
            evidence = (
                f"A ticket was created on the problem alert "
                f"({', '.join(map(str, created)) or 'id not in logs'}), but "
                f"the recovery alert FAILED to reach this integration "
                f"({stage3_entry.get('failed_rows', '?')} failed row(s) in "
                f"this cycle). The ticket is open because the close never "
                f"arrived — this is a DELIVERY problem, not the tool "
                f"ignoring a recovery. Fix delivery first; only then can "
                f"the close behaviour be judged.")
            reasons = stage3_entry.get("failed_reasons") or {}
            if reasons:
                evidence += " Error Site24x7 logged: " + "; ".join(
                    f"{st} → {why}" for st, why in sorted(reasons.items()))
            return (bucket, headline,
                    (note + " " if note else "") + evidence + state_note
                    + caveat)

        if delivered:
            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — ServiceNow.java behaviour on recovery:
            #
            # TWO code paths exist on UP alert depending on configuration:
            #
            # PATH A — closeRequest() is called (action_on_availability != 0):
            #   → HTTP PUT to ServiceNow changes ticket state to Resolved(6)
            #     or Closed(7) or a custom state
            #   → alertLogMsg gets "(Operation : Close , Ticket Id: INCxxxx)"
            #   → stage3 correctly sees an Operation:Close row → PASS
            #
            # PATH B — MANUAL_CLOSE(0) configured (action_on_availability = 0):
            #   → closeRequest() is entirely SKIPPED (the if-guard fails)
            #   → addNotes() is called instead → HTTP PUT adds a work-note
            #   → alertLogMsg gets " (Work Notes)" — NO Operation tag, NO
            #     ticket id appended (ServiceNow.java line 892 skips it when
            #     status==UP)
            #   → stage3 UP row: no op tag, RequestMessageId = sys_id UUID
            #
            # The sys_id cross-reference fix in stage3 should have resolved
            # PATH B into a PASS create+update@UP verdict. If we are still
            # here with FAIL never closed AND delivered=True AND it's
            # ServiceNow, something more specific is wrong:
            #   • The UP work-note row's sys_id didn't match any CREATE row's
            #     sys_id (cross-cycle ticket — UP row from a PREVIOUS cycle's
            #     ticket appearing in this window)
            #   • OR the integration genuinely did not close the ticket and
            #     the work-note itself is from a different alert cycle
            #
            # In all cases we report accurately — not as DEFECT when the
            # configuration (MANUAL_CLOSE) intentionally skips the close.
            # ----------------------------------------------------------------
            integ_name = stage3_entry.get("integration", "")
            is_sn = ("servicenow" in integ_name.lower()
                     or "service now" in integ_name.lower()
                     or "service-now" in integ_name.lower())

            # Check updated_ticket_ids — if an update was recorded for any
            # created ticket, the UP work-note was delivered and acted on.
            # This is the MANUAL_CLOSE(0) behaviour: ticket not closed but
            # recovery work-note was posted. Report as PASS with a note.
            updated = stage3_entry.get("updated_ticket_ids") or []
            matched_up_by_update = set(created) & set(updated)

            if is_sn and matched_up_by_update:
                # ServiceNow addNotes() path: ticket created, UP work-note
                # posted. The ticket was not closed because action_on_
                # availability = MANUAL_CLOSE(0). This is CORRECT BEHAVIOUR
                # for that configuration — not a product defect.
                matched_ids = ", ".join(sorted(matched_up_by_update))
                return (PASS,
                        "Ticket created and UP work-note posted (ServiceNow "
                        "action_on_availability = MANUAL_CLOSE)",
                        f"Full lifecycle confirmed for this configuration. "
                        f"Site24x7 created ticket(s) {matched_ids} on the "
                        f"problem alert and successfully posted a recovery "
                        f"work-note on UP. The ticket was intentionally NOT "
                        f"closed/resolved — this is correct behaviour when "
                        f"'Action on Recovery' is set to Manual Close in the "
                        f"Site24x7 → Third-Party Integrations → ServiceNow "
                        f"config. Web_Mon calls addNotes() on recovery (not "
                        f"closeRequest()) when action_on_availability=0, which "
                        f"posts the work-note but does not change the ticket "
                        f"state. Tool-side check: {v4 or 'not run'}."
                        + state_note + caveat)

            if is_sn:
                # UP was delivered (a UP row exists) but we could NOT match
                # the UP row's ticket to any created ticket. Most likely the
                # UP row belongs to a ticket from a PREVIOUS cycle that fell
                # inside our window. This IS a genuine finding.
                headline = ("Recovery alert delivered — UP work-note row "
                            "exists but could not be matched to a ticket "
                            "created in THIS cycle")
                evidence = (
                    f"Site24x7 created ticket(s) "
                    f"({', '.join(map(str, created)) or 'id not in logs'}) "
                    f"and a UP/recovery row appeared in the alert logs. "
                    f"However the UP work-note row's ticket identifier (sys_id "
                    f"in RequestMessageId) could not be cross-referenced to any "
                    f"ticket created in this specific cycle window — the UP row "
                    f"may belong to a ticket from a PREVIOUS alert cycle whose "
                    f"recovery fell inside our window. "
                    f"Action: widen the verification window or re-run the cycle "
                    f"with a clean account to isolate the finding. "
                    f"ServiceNow config to check: Site24x7 → Third-Party "
                    f"Integrations → ServiceNow → 'Action on Recovery' "
                    f"(action_on_availability). If set to Manual Close(0), "
                    f"recovery posts a work-note only — the ticket stays open "
                    f"by design."
                    + state_note)
            else:
                headline = ("Recovery alert WAS delivered, but the ticket "
                            "was still not closed")
                evidence = (
                    f"Site24x7 created a ticket on the problem alert "
                    f"({', '.join(map(str, created)) or 'id not in logs'}) and "
                    f"then delivered the recovery: an UP row for this integration "
                    f"appears in the alert logs for the same cycle. The tool "
                    f"accepted that recovery but issued no Close and no Update "
                    f"against the ticket. Other integrations in the same cycle "
                    f"logged 'Operation : Close' or 'Operation : Update' for the "
                    f"identical recovery alert, so the fault is on the "
                    f"integration's side, not in Site24x7's delivery."
                    + state_note)
        else:
            headline = "Ticket created but UP alert NOT delivered"
            evidence = (
                f"Site24x7 delivered the problem alert and a ticket was "
                f"created ({', '.join(map(str, created)) or 'id not in logs'}), "
                f"but NO UP/recovery row for this integration appears in the "
                f"alert logs — the recovery alert was never sent to this "
                f"integration. Check the integration's 'Send Recovery Alert' "
                f"setting in Site24x7 → Third-Party Integrations."
                + state_note)
        return (bucket, headline,
                (note + " " if note else "") + evidence + caveat)

    if v3.startswith("FAIL delivery error"):
        bucket = KNOWN if note else DEFECT
        return (bucket,
                "Delivery to the third-party tool failed",
                (note + " " if note else "") +
                f"Site24x7 recorded a failed delivery. No ticket was ever "
                f"created. Failed rows in window: "
                f"{stage3_entry.get('failed_rows', '?')}."
                + ("".join(f" {st} → {why.strip()[:160]};" for st, why in
                           sorted((stage3_entry.get("failed_reasons")
                                   or {}).items()))))

    # --- 1b. product-side PROOF of a complete lifecycle outranks a missing
    #         or blocked tool-side check, exactly as a product-side FAIL does
    #         above. -----------------------------------------------------------
    #
    # Site24x7's OWN Alert Logs are independent, authoritative evidence. When
    # they show a full create→recovery lifecycle (PASS create+close, or
    # PASS create+update@UP for tools that resolve by updating), the
    # integration demonstrably WORKED. A tool-side read that could not run
    # (NOT CONFIGURED / NO ADAPTER) or was blocked (bad creds, tool
    # unreachable) is the ABSENCE of a second, bonus confirmation — it is NOT
    # evidence of a failure. Turning a proven PASS into BLOCKED just because
    # the optional tool-side read did not run is highly misleading: the
    # Alert Logs already prove the ticket was created and recovered.
    #
    # This mirrors the "FAIL never closed outranks tool gap" rule above:
    # product-side evidence (Layer 2) wins over a tool-side gap (Layer 3) in
    # BOTH directions — a proven failure stays a failure, and a proven pass
    # stays a pass. The tool-side check, when available, only ADDS
    # confirmation; when unavailable it is noted as a caveat, never a block.
    s24_proves_lifecycle = (v3.startswith("PASS create+close")
                            or v3.startswith("PASS create+update@UP"))
    if s24_proves_lifecycle and tool_unavailable:
        why = ((stage4_entry or {}).get("blocker_detail") or v4
               or "tool-side read did not run")
        if v3.startswith("PASS create+update@UP"):
            created = stage3_entry.get("created_ticket_ids") or []
            matched_up = stage3_entry.get("matched_on_up_ticket_ids") or []
            ids = ", ".join(map(str, matched_up or created)) or "id in logs"
            return (PASS, "Ticket created, then resolved by update on UP",
                    f"Site24x7's own Alert Logs independently prove the full "
                    f"lifecycle: ticket {ids} was CREATED on the problem alert "
                    f"and RESOLVED by an update on recovery (UP). This tool "
                    f"resolves by updating the ticket rather than issuing an "
                    f"explicit Close — correct behaviour, not a miss. "
                    f"The optional tool-side read-back was not available this "
                    f"run ({why}), so the ticket's CURRENT state in the tool "
                    f"was not independently re-confirmed — but the Alert Logs "
                    f"already prove it worked. Add the tool credentials to "
                    f".itsm.env for an extra confirmation layer.")
        created = stage3_entry.get("created_ticket_ids") or []
        matched = stage3_entry.get("matched_ticket_ids") or []
        ids = ", ".join(map(str, matched or created)) or "id in logs"
        return (PASS, "Ticket created and closed",
                f"Site24x7's own Alert Logs independently prove the full "
                f"lifecycle: ticket {ids} was CREATED on the problem alert "
                f"and CLOSED on recovery. The optional tool-side read-back "
                f"was not available this run ({why}), so the ticket's "
                f"CURRENT state in the tool was not independently "
                f"re-confirmed — but the Alert Logs already prove it worked. "
                f"Add the tool credentials to .itsm.env for an extra "
                f"confirmation layer.")

    # --- 2. our own access problems, where nothing else is proven ---------
    if tool_blocked:
        detail = (stage4_entry or {}).get("blocker_detail", v4)
        return (BLOCKED,
                "Could not verify inside the tool",
                f"Site24x7 side says: {v3 or 'no data'}. "
                f"Tool-side check was blocked: {detail}. "
                f"This is a TEST HARNESS access problem, not a product "
                f"defect. Fix the credentials and re-run to get a verdict.")

    if no_adapter:
        if note:
            return (KNOWN, "Triaged issue, no tool-side check available",
                    f"{note} Site24x7 side says: {v3 or 'no data'}.")
        return (BLOCKED,
                "No tool-side verification configured",
                f"Site24x7 side says: {v3 or 'no data'}. "
                f"Tool-side check reported '{v4}', so the ticket was never "
                f"confirmed inside the destination tool.")

    # --- 2b. the destination tool CONTRADICTS Site24x7 -------------------
    # FIX (false PASS): the Alert Logs only prove Site24x7 SENT something.
    # When the tool itself, reachable and queried correctly, has no such
    # ticket, the customer got nothing -- that is a DEFECT, never a PASS.
    # (Before, "Full lifecycle confirmed. Tool-side check: FAIL none found"
    # was reported as PASS.)
    if v4.startswith("FAIL") or v4.startswith("NOT FOUND"):
        bucket = KNOWN if note else DEFECT
        logged = (stage3_entry.get("created_ticket_ids")
                  or stage3_entry.get("updated_ticket_ids") or [])
        return (bucket,
                "Site24x7 logged the alert, but NO ticket exists in the tool",
                (note + " " if note else "")
                + f"Site24x7's Alert Logs show {stage3_entry.get('rows', '?')} "
                  f"delivery row(s) for this integration"
                + (f" (ticket id(s) logged: {', '.join(map(str, logged))})"
                   if logged else " with no ticket id")
                + f", but the destination tool, queried directly, has no "
                  f"matching ticket for this monitor in this cycle "
                  f"(tool-side check: {v4}). The alert never became a ticket "
                  f"for the customer.")

    if v4.startswith("PARTIAL"):
        return (INCONCLUSIVE, "Only some logged tickets exist in the tool",
                f"Site24x7 side says: {v3 or 'no data'}. Tool-side check: "
                f"{v4}. Open the tickets listed below in the tool to see "
                f"which one is missing.")

    # --- 3. everything else ----------------------------------------------
    if v3.startswith("PASS create+close"):
        created = stage3_entry.get("created_ticket_ids") or []
        matched = stage3_entry.get("matched_ticket_ids") or []
        extra = [t for t in created if t not in matched]
        extra_note = ""
        if extra:
            statuses = sorted({str(s) for s in
                               (stage3_entry.get("statuses_seen") or [])})
            extra_note = (
                f" NOTE: {len(created)} ticket(s) were created in total "
                f"({', '.join(map(str, created))}). Site24x7 creates one "
                f"ticket per alert event — e.g. a DOWN and a subsequent "
                f"TROUBLE each open a separate ticket. Alert statuses seen "
                f"in this cycle: {', '.join(statuses) or 'unknown'}. "
                f"Only the ticket matched to a recovery row "
                f"({', '.join(map(str, matched))}) is counted as the "
                f"lifecycle proof. The other ticket(s) "
                f"({', '.join(map(str, extra))}) belong to the earlier "
                f"alert event(s) in the same cycle — this is expected "
                f"behaviour, NOT a duplicate ticket defect."
            )
        return (PASS, "Ticket created and closed",
                f"Full lifecycle confirmed. Tool-side check: "
                f"{v4 or 'not run'}." + extra_note)

    if v3.startswith("PASS create+update@UP"):
        created = stage3_entry.get("created_ticket_ids") or []
        matched_up = stage3_entry.get("matched_on_up_ticket_ids") or []
        extra = [t for t in created if t not in matched_up]
        extra_note = ""
        if extra:
            statuses = sorted({str(s) for s in
                               (stage3_entry.get("statuses_seen") or [])})
            extra_note = (
                f" NOTE: {len(created)} ticket(s) were created in total "
                f"({', '.join(map(str, created))}). Site24x7 opens one "
                f"ticket per alert event — e.g. DOWN and TROUBLE are "
                f"separate events and each one creates its own ticket. "
                f"Alert statuses seen in this cycle: "
                f"{', '.join(statuses) or 'unknown'}. "
                f"The ticket matched to the UP recovery row is "
                f"{', '.join(map(str, matched_up))} — that is the one "
                f"proven to have been created AND resolved in this cycle. "
                f"The other ticket(s) ({', '.join(map(str, extra))}) were "
                f"created on earlier alert events within the same cycle. "
                f"This is expected Site24x7 behaviour — NOT a duplicate "
                f"ticket defect."
            )
        return (PASS, "Ticket created, then resolved by update on UP",
                f"This tool resolves by updating the ticket when the monitor "
                f"recovers rather than issuing an explicit Close. That is "
                f"correct behaviour for this integration, not a miss. "
                f"Tool-side check: {v4 or 'not run'}." + extra_note)

    if v3.startswith("INFO update only"):
        # The window caught an UPDATE row but not the CREATE. This means
        # a ticket WAS created (proven by the update) but in a prior alert
        # cycle. The ticket ID is real and useful — show it so the tester
        # can look it up. Never show "none recorded" when we have the id.
        updated_ids = stage3_entry.get("updated_ticket_ids") or []
        real_ids = [t for t in updated_ids
                    if str(t).lower() not in ("null", "none", "undefined",
                                              "nan", "0", "-", "n/a")]
        id_note = (f" Ticket ID(s) seen in update row(s): "
                   f"{', '.join(real_ids)}." if real_ids else "")
        return (INCONCLUSIVE, "Updates seen, no creation in this window",
                "The window caught an UPDATE (recovery) row for this "
                "integration but no CREATE row. The ticket was created in "
                "a prior alert cycle — the window probably starts after it. "
                "Re-run with a wider --hours to capture the full lifecycle."
                + id_note)

    # Alerts were delivered (rows, no failures) but Site24x7 wrote no ticket
    # id into its Alert Log. Stage 4 then found the ticket in the tool by
    # this monitor's name + the cycle window, so judge on THAT evidence
    # instead of telling the tester to "re-run" (which never helps: the id
    # is missing from the product's log, not from our window).
    rows_n = int(stage3_entry.get("rows") or 0)
    failed_n = int(stage3_entry.get("failed_rows") or 0)
    tool_ids = ", ".join(str(t.get("ticket_id"))
                         for t in (stage4_entry or {}).get("tickets") or [])
    gap = (" Note for developers: Site24x7 did not write the ticket id into "
           "its Alert Log rows for this integration (no 'Operation / Ticket "
           "Id' in the message, empty RequestMessageId), so the ticket was "
           "found by searching the tool instead.")
    if rows_n and not failed_n and v4 == "OK all resolved":
        return (PASS, "Ticket created and closed (found in the tool)",
                f"Site24x7 delivered every alert ({rows_n} row(s), 0 failed) "
                f"and the tool shows this cycle's ticket(s) {tool_ids} "
                f"closed." + gap)
    if rows_n and not failed_n and v4.startswith("REVIEW"):
        integ_l = integ.lower()
        # Decide by the TOOL stage4 resolved (from CommunicationMode), not
        # only the name: tpt's ServiceNow integration is called "Snow".
        if (stage4_entry or {}).get("tool") == "ServiceNow" \
                or "servicenow" in integ_l or "service now" in integ_l \
                or "service-now" in integ_l:
            return (INCONCLUSIVE, "Ticket created; still open after recovery",
                    f"ServiceNow has this cycle's ticket(s) {tool_ids} still "
                    f"open after the recovery alert was delivered. That is "
                    f"CORRECT if the integration's 'Action on Recovery' is "
                    f"Manual Close, and a DEFECT otherwise -- check that "
                    f"setting in Site24x7 → Third-Party Integrations → "
                    f"ServiceNow." + gap)
        return (KNOWN if note else DEFECT,
                "Recovery delivered, but the ticket is still OPEN",
                (note + " " if note else "")
                + f"Site24x7 delivered every alert ({rows_n} row(s), 0 "
                  f"failed), but the tool still shows ticket(s) {tool_ids} "
                  f"open after the monitor recovered." + gap)

    return (INCONCLUSIVE,
            f"No conclusive result ({v3 or 'no Site24x7 data'})",
            f"Site24x7 side: {v3 or 'no data'}; tool-side check: "
            f"{v4 or 'not run'}. Neither source proved the lifecycle. Check "
            f"this monitor's tickets in the tool by hand.")


def build_findings(stage3, stage4, known, live_recs=None,
                   trigger_blocked=None, scope=None, expected_states=None,
                   itoc360=None):
    s4_by_integ = {}
    for e in (stage4 or {}).get("results", []):
        s4_by_integ[str(e.get("integration", "")).lower()] = e

    trigger_blocked = trigger_blocked or set()
    findings = []
    seen_integrations = set()
    for e in (stage3 or {}).get("results", []):
        integ = e.get("integration", "unknown")
        # SCOPE GATE: only report integrations this suite is responsible
        # for. An out-of-scope integration (e.g. one added to the account
        # that raises its own tickets) is skipped entirely — not trigger-
        # tested, not ticket-checked, not shown in the report.
        if not in_scope(integ, scope):
            continue
        seen_integrations.add(integ)
        s4 = s4_by_integ.get(str(integ).lower())
        # Determine live status: deleted/suspended/active/unknown
        integ_st = integration_status(integ, live_recs)
        bucket, headline, detail = classify(e, s4, known, integ_status=integ_st)

        # CHAT / NOTIFICATION channels (Slack, Discord, Telegram, Teams,
        # webhooks...) never create a ticket, so "no tool-side verification"
        # is not a gap for them -- the Alert Logs ARE the full proof. Decided
        # by the APP TYPE from the live integration list (is_itsm), never by
        # a hard-coded name.
        rec = next((r for r in (live_recs or [])
                    if str(r.get("name", "")).lower() == str(integ).lower()), None)
        notify_only = rec is not None and not is_itsm(rec)

        # The suite can only read back the ServiceNow instance its .itsm.env
        # points at. If the integration sends to a different instance, "no
        # ticket found" is our blind spot, not a product defect (tpt1's
        # "Snow CMDB Sync" still sent to dev396954 on 3 Nov).
        if rec is not None and bucket in (DEFECT, INCONCLUSIVE) \
                and (s4 or {}).get("tool") == "ServiceNow":
            sent_to = _host((rec.get("raw") or {}).get("instance_url"))
            checked = _host(os.environ.get("SNOW_URL"))
            if sent_to and checked and sent_to != checked:
                bucket = BLOCKED
                headline = ("Integration sends to a different ServiceNow "
                            "instance than the suite checks")
                detail = (f"'{integ}' sends tickets to {sent_to}, but the "
                          f"suite reads tickets from {checked} (SNOW_URL), so "
                          f"its tickets cannot be verified. Point the "
                          f"integration at {checked} in Site24x7 (or change "
                          f"SNOW_URL) and re-run. Not a product verdict.")

        # ServiceNow with "Action on Recovery" = Manual Close (0) leaves the
        # ticket open ON PURPOSE. The integration's own config says so, so
        # decide from it instead of guessing from the integration NAME
        # ("Snow Sanity" was reported as a DEFECT on 3 Nov).
        open_by_design = (
            "Ticket created; still open after recovery",
            "Recovery alert WAS delivered, but the ticket was still not closed",
            "Recovery alert delivered — UP work-note row exists but could not "
            "be matched to a ticket created in THIS cycle")
        if rec is not None and bucket in (DEFECT, INCONCLUSIVE) \
                and headline in open_by_design \
                and (s4 or {}).get("tool") == "ServiceNow" \
                and not int(e.get("failed_rows") or 0) \
                and str((rec.get("raw") or {}).get("action_on_availability")) == "0":
            bucket = PASS
            headline = ("Ticket created; recovery delivered — left open by "
                        "design (Action on Recovery = Manual Close)")
            detail = (f"'{integ}' is configured with Action on Recovery = "
                      f"Manual Close, so Site24x7 posts the recovery to the "
                      f"ticket and leaves it open for a person to close. The "
                      f"problem alert created the ticket and the recovery was "
                      f"delivered with no failed rows. " + detail)
        if notify_only and integ_st == "active" and bucket == BLOCKED \
                and headline == "No tool-side verification configured":
            rows_n = int(e.get("rows") or 0)
            failed_n = int(e.get("failed_rows") or 0)
            if rows_n and not failed_n:
                bucket = PASS
                headline = "Alert delivered (chat / notification tool — no ticket)"
                detail = (f"'{integ}' is a chat / notification integration: it "
                          f"posts a message and never creates a ticket. Site24x7's "
                          f"Alert Logs show {rows_n} delivery row(s) for this cycle "
                          f"and 0 failures, so every alert reached it. There is no "
                          f"ticket to read back, so no tool-side check is needed.")
            elif failed_n:
                bucket = DEFECT
                headline = "Alert delivery FAILED (chat / notification tool)"
                detail = (f"'{integ}' is a chat / notification integration. "
                          f"Site24x7's Alert Logs show {failed_n} FAILED delivery "
                          f"row(s) out of {rows_n} in this cycle, so some alerts "
                          f"did not reach it.")
        # FALSE-PASS GUARD: an ITSM integration that does not store the
        # tool's ticket id (iTOC360: store_request_id=false) gets a Site24x7
        # INTERNAL reference in the Alert Log, "WH_<service_id>_<time>". It is
        # not a ticket number in the tool, so it proves only that Site24x7
        # sent the alert. Without a read-back inside the tool that is never a
        # PASS (iTOC360 was reported PASS this way on 3 Nov 2026).
        ref_ids = (list(e.get("created_ticket_ids") or [])
                   + list(e.get("updated_ticket_ids") or []))
        tool_v = str((s4 or {}).get("verdict") or "").upper()
        if rec is not None and is_itsm(rec) and bucket == PASS and ref_ids \
                and all(INTERNAL_REF_RE.match(str(t)) for t in ref_ids) \
                and (not tool_v or "NO ADAPTER" in tool_v
                     or "NOT CONFIGURED" in tool_v):
            app_nm = app_label(rec)
            bucket = BLOCKED
            headline = (f"Sent to {app_nm}, but NOT yet confirmed inside "
                        f"{app_nm}")
            detail = (f"Site24x7's Alert Logs show the alerts were sent to "
                      f"'{integ}' ({', '.join(sorted(e.get('statuses_seen') or []))}) "
                      f"with no failures. But {app_nm} does not return its "
                      f"ticket number to Site24x7, so the Alert Log only "
                      f"holds Site24x7's own internal reference "
                      f"({', '.join(sorted(set(ref_ids)))}), not a {app_nm} "
                      f"ticket. Whether the ticket was created and resolved "
                      f"inside {app_nm} has not been checked. Needs read "
                      f"access to {app_nm} to verify. Not a product verdict.")
        # iTOC360: the verdict comes from iTOC360 itself (alert + one event
        # per state + resolved), read by itoc360_alerts.js. Replaces the
        # Alert-Log-only result above, including the false-PASS guard.
        itoc_info = None
        if rec is not None and app_label(rec) == ITOC_APP \
                and integ_st == "active" and not known_note(integ, known) \
                and expected_states is not None:
            bucket, headline, detail, itoc_info = itoc360_check(
                itoc360, expected_states)
        # COLLABORATION (Slack, Discord, ...): any delivery row was enough
        # above. Here every state the monitor went through must have its own
        # successful delivery, so a missing TROUBLE alert is caught.
        collab = None
        app = collab_app(rec)
        if app and integ_st == "active" and not known_note(integ, known) \
                and expected_states is not None:
            bucket, headline, detail, collab = collab_check(
                app, e, expected_states)
        # TRIGGER TEST override: a GENUINE pre-flight FAIL (wrong API key,
        # expired OAuth, bad instance URL, dead destination) means the
        # integration was broken from the start, so a lifecycle "defect" for
        # it cannot be trusted — reclassify to BLOCKED.
        #
        # BUT: never bury a DEMONSTRATED lifecycle PASS. If the alert logs +
        # tool-side check independently prove the full create→resolve cycle
        # happened (matched_ticket_ids / matched_on_up_ticket_ids present, and
        # classify() returned PASS), the integration is provably healthy and
        # the "trigger test" entry was almost certainly a stale/old-run
        # artefact. Overriding real, dated evidence with a BLOCKED banner would
        # be the very false-negative we are fixing. In that case we KEEP the
        # PASS and attach a non-blocking caveat instead.
        if integ in trigger_blocked:
            lifecycle_proof = bool(
                e.get("matched_ticket_ids")
                or e.get("matched_on_up_ticket_ids"))
            lifecycle_passed = (bucket == PASS) and lifecycle_proof

            if lifecycle_passed:
                detail = (
                    detail
                    + " NOTE: the Stage 0 pre-flight trigger test for "
                    f"'{integ}' did not pass from the harness, but the "
                    f"lifecycle evidence above (alert-log rows cross-"
                    f"referenced with the destination tool) independently "
                    f"proves the full create→resolve cycle completed for "
                    f"this integration. A trigger-test pre-flight failure is "
                    f"not allowed to override real, dated lifecycle proof — "
                    f"the verdict stays PASS. If you expected the pre-flight "
                    f"to pass too, confirm the OAuth 'admin' scope / session "
                    f"cookie used by stage0_trigger_test.py.")
                # bucket / headline stay as the PASS classify() produced.
            elif known_note(integ, known):
                # Owner has marked this integration as a known, tracked
                # issue: keep it visible but grey, not a BLOCKED alarm.
                bucket = KNOWN
                headline = "Known issue — not tested in this run"
                detail = (f"KNOWN: {known_note(integ, known)} (Stage 0 "
                          f"trigger test also failed.)")
            else:
                before_bucket, before_headline = bucket, headline
                bucket = BLOCKED
                headline = ("⛔ Pre-flight trigger test FAILED — integration "
                            "misconfigured")
                detail = (
                    f"The Stage 0 pre-flight trigger test fired "
                    f"'PUT trigger_test/{integ}' BEFORE the alert lifecycle "
                    f"started, and it FAILED. This means the integration was "
                    f"not correctly configured at the time of the test run — "
                    f"wrong API key, expired OAuth token, incorrect instance "
                    f"URL, or a connectivity issue to the destination tool. "
                    f"The lifecycle DID still run (other integrations needed "
                    f"testing), but any lifecycle result for '{integ}' cannot "
                    f"be trusted because the integration was already broken. "
                    f"Fix the integration in Site24x7 → Third-Party "
                    f"Integrations → Edit, then re-run stage0_trigger_test.py "
                    f"to confirm it passes before running the full lifecycle "
                    f"again. [Lifecycle result before override: "
                    f"{before_bucket} — {before_headline}]"
                )
        created_ids = list(e.get("created_ticket_ids") or [])
        closed_ids = list(e.get("closed_ticket_ids") or [])
        matched_ids = list(e.get("matched_ticket_ids") or [])
        db_evidence = dict(e.get("webmon_db_evidence") or
                           (s4 or {}).get("webmon_db_evidence") or {})
        # FIX: when Site24x7 writes no ticket id into its Alert Log (SDP,
        # ServiceNow on some alerts), stage4 finds the ticket in the tool by
        # monitor name + cycle window -- but the report still printed "none
        # recorded". Ticket ids are what a developer debugs with, so show
        # them, labelled with where they came from.
        if not created_ids:
            for t in ((s4 or {}).get("tickets") or []):
                tid = t.get("ticket_id")
                if not (tid and t.get("found_by")):
                    continue
                created_ids.append(tid)
                if t.get("open") is False:
                    closed_ids.append(tid)
                    matched_ids.append(tid)
                db_evidence[tid] = {
                    "ticket_id_source": "found in tool (not in Alert Log)",
                    "cassandra_field": f"{(s4 or {}).get('tool')} search "
                                       f"(monitor name + cycle window)",
                    "cassandra_value": tid, "operation": "create",
                    "alert_status": t.get("status")}
        # EVERY integration lists its Alert Log rows per state (CRITICAL,
        # TROUBLE, UP...), not only the chat tools: an ITSM row that showed
        # only "Ticket created / Recovered" hid which state was missing or
        # failed. Display only -- the verdict above is unchanged.
        log_steps = None
        if collab is None and expected_states:
            log_steps = collab_check(app_label(rec) if rec else integ, e,
                                     expected_states)[3]
            log_steps.update({"time_label": "Logged by Site24x7 at",
                              "msg_label": "Alert Log message"})
        tool_tickets = (s4 or {}).get("tickets") or []
        tool_name, tool_verdict = (s4 or {}).get("tool"), (s4 or {}).get("verdict")
        if itoc_info is not None:
            # The iTOC360 alert ids ARE the ticket ids a developer debugs
            # with; Site24x7's WH_ reference is kept only as evidence.
            created_ids = [a["id"] for a in itoc_info["alerts"]]
            closed_ids = [a["id"] for a in itoc_info["alerts"]
                          if a["status"] == "RESOLVE"]
            matched_ids = list(closed_ids)
            for a in itoc_info["alerts"]:
                db_evidence[a["id"]] = {
                    "ticket_id_source": "found in tool (not in Alert Log)",
                    "cassandra_field": "iTOC360 alerts (MONITOR_ID + cycle "
                                       "window)",
                    "cassandra_value": a["id"], "operation": "create",
                    "alert_status": a["status"]}
            tool_tickets = [{"ticket_id": a["id"], "found": True,
                             "status": a["status"], "found_by": "iTOC360",
                             "open": a["status"] != "RESOLVE"}
                            for a in itoc_info["alerts"]]
            tool_name = ITOC_APP
            # _tool_cell reads the first word: PASS / FAIL / BLOCKED
            tool_verdict = (f"{ {DEFECT: 'FAIL'}.get(bucket, bucket)} "
                            f"{headline}")
        findings.append({
            "integration": integ,
            "bucket": bucket,
            "headline": headline,
            "detail": detail,
            "itsm_steps": itoc_info,
            "log_steps": log_steps,
            "site24x7_verdict": e.get("verdict"),
            "tool_verdict": tool_verdict,
            "tool": tool_name,
            "created_ticket_ids": created_ids,
            "closed_ticket_ids": closed_ids,
            "updated_ticket_ids": e.get("updated_ticket_ids") or [],
            "matched_ticket_ids": matched_ids,
            "matched_on_up_ticket_ids": e.get("matched_on_up_ticket_ids") or [],
            "alert_log_rows": e.get("rows"),
            "failed_rows": e.get("failed_rows"),
            "notify_only": notify_only,
            "collab": collab,
            "tool_tickets": tool_tickets,
            # WEB_MON DB evidence — proves ticket IDs came from
            # WM_ALERT_LOGS.RequestMessageId (Cassandra), not guessed.
            "webmon_db_evidence": db_evidence,
        })

    # ALWAYS-PRESENT RULE: every integration that is live in the account
    # MUST appear in the report, even if it fired zero alert log rows.
    # Without this, integrations like SDP and ServiceNow silently vanish
    # when they don't fire for a particular monitor — which is itself a
    # finding (NOT TESTED / no alert rows) that must be visible, not hidden.
    #
    # DELETED / SUSPENDED integrations that appear in alert log history
    # (seen_integrations) are already handled by classify() above via
    # integ_status. This loop only needs to surface integrations from
    # integrations.json that produced ZERO alert log rows at all.
    if live_recs:
        for rec in live_recs:
            integ = str(rec.get("name") or "")
            if not integ or integ in seen_integrations:
                continue
            # SCOPE GATE: a live integration that this suite does NOT follow
            # must never be surfaced — not even as a "no alert log rows" row.
            if not in_scope(integ, scope):
                continue
            note = known_note(integ, known)
            integ_st = integration_status(integ, live_recs)

            # Suspended — receives no alerts, so zero rows is expected
            if integ_st == "suspended":
                bucket = KNOWN if note else BLOCKED
                headline = "⏸️  Integration is SUSPENDED in Site24x7"
                detail = (
                    f"'{integ}' is currently SUSPENDED in Site24x7. "
                    f"While suspended it receives no alert deliveries, "
                    f"creates no tickets, and produces no alert log rows. "
                    f"Re-activate it in Site24x7 → Third-Party Integrations "
                    f"→ Edit → Activate, then re-run the suite."
                    + (f" KNOWN: {note}" if note else "")
                )
            elif integ in trigger_blocked:
                # FIX: the pre-flight already proved this integration broken,
                # so "no rows" is explained -- it is BLOCKED, as the trigger
                # test card says, not INCONCLUSIVE (which also left the
                # BLOCKED tile at 0 while the card said "BLOCKED").
                bucket = KNOWN if note else BLOCKED
                headline = ("Known issue — not tested in this run" if note
                            else "⛔ Pre-flight trigger test FAILED — "
                                 "integration misconfigured")
                detail = (
                    f"'{integ}' failed the Stage 0 pre-flight trigger test "
                    f"(Site24x7 rejected 'Trigger Test' for it), and it then "
                    f"produced no alert log rows in the cycle. Fix the "
                    f"integration in Site24x7 → Third-Party Integrations → "
                    f"Edit, press Trigger Test there until it succeeds, then "
                    f"re-run." + (f" KNOWN: {note}" if note else ""))
            elif collab_app(rec) and expected_states \
                    and not note \
                    and str((rec.get("raw") or {}).get("selection_type")) == "0":
                # A chat tool set to "All monitors" MUST have posted for this
                # monitor's state changes. Nothing at all is the worst miss.
                bucket, headline, detail, _c = collab_check(
                    collab_app(rec), {}, expected_states)
                headline = (f"{collab_app(rec)} received NOTHING for this "
                            f"monitor ({_c['route']})")
                detail = (f"'{integ}' is active and set to All monitors, but "
                          f"Site24x7's Alert Logs have no delivery to it in "
                          f"this cycle's window. " + detail)
                findings.append({
                    "integration": integ, "bucket": bucket,
                    "headline": headline, "detail": detail,
                    "monitor_type": "", "site24x7_verdict": "NO ALERT LOG ROWS",
                    "tool_verdict": None, "tool": None,
                    "created_ticket_ids": [], "closed_ticket_ids": [],
                    "updated_ticket_ids": [], "matched_ticket_ids": [],
                    "matched_on_up_ticket_ids": [], "alert_log_rows": 0,
                    "failed_rows": 0, "notify_only": True, "collab": _c,
                    "tool_tickets": [], "webmon_db_evidence": {}})
                continue
            else:
                # Active but no alert log rows — a real gap to investigate
                bucket = KNOWN if note else INCONCLUSIVE
                headline = "No alert log rows for this integration in this cycle's window"
                detail = (
                    f"'{integ}' is configured and active in this account "
                    f"(app type: {app_label(rec)}), but no alert log rows "
                    f"for it appeared in the window for this monitor. "
                    f"Possible causes: (1) this integration is not attached "
                    f"to this specific monitor, (2) the integration did not "
                    f"fire during the cycle window, or (3) the alert was "
                    f"delivered but not yet logged. "
                    f"Ticket IDs cannot be shown when no alert rows exist. "
                    f"Check the integration's monitor assignment in the "
                    f"Site24x7 UI and re-run."
                    + (f" KNOWN: {note}" if note else "")
                )

            findings.append({
                "integration": integ,
                "bucket": bucket,
                "headline": headline,
                "detail": detail,
                "monitor_type": "",
                "site24x7_verdict": "NO ALERT LOG ROWS",
                "tool_verdict": None,
                "tool": None,
                "created_ticket_ids": [],
                "closed_ticket_ids": [],
                "updated_ticket_ids": [],
                "matched_ticket_ids": [],
                "matched_on_up_ticket_ids": [],
                "alert_log_rows": 0,
                "failed_rows": 0,
                "tool_tickets": [],
                "webmon_db_evidence": {},
            })

    findings.sort(key=lambda f: {DEFECT: 0, BLOCKED: 1, INCONCLUSIVE: 2,
                                 KNOWN: 3, PASS: 4}.get(f["bucket"], 9))
    return findings


# ==========================================================================
# report writers
# ==========================================================================

CSS = """
*{box-sizing:border-box}
body{margin:0;padding:32px;background:#f4f5f7;color:#1b1f23;
 font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1240px;margin:0 auto}
h1{font-size:26px;margin:0 0 4px}
h2{font-size:18px;margin:34px 0 12px;padding-bottom:7px;border-bottom:2px solid #e1e4e8}
.sub{color:#57606a;margin:0 0 24px}
.card{background:#fff;border:1px solid #d8dee4;border-radius:8px;padding:18px 20px;margin-bottom:14px}
.tiles{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:8px}
.tile{flex:1;min-width:130px;background:#fff;border:1px solid #d8dee4;border-radius:8px;
 padding:14px 16px;text-align:center}
.tile .n{font-size:30px;font-weight:700;line-height:1.1}
.tile .l{font-size:11px;letter-spacing:.09em;text-transform:uppercase;color:#57606a;margin-top:3px}
html{scroll-behavior:smooth}
a.tile{display:block;color:inherit;text-decoration:none;cursor:pointer;
 transition:box-shadow .12s,border-color .12s,transform .12s}
a.tile:hover{border-color:#8c959f;box-shadow:0 2px 8px rgba(0,0,0,.08);transform:translateY(-1px)}
.tile.zero{opacity:.55}
.tile .go{font-size:10.5px;color:#0969da;margin-top:4px}
.evgroup{display:flex;align-items:center;gap:10px;margin:22px 0 10px;scroll-margin-top:12px}
.evgroup .cnt{color:#57606a;font-size:13px}
.evgroup .top{margin-left:auto;font-size:12px;color:#0969da;text-decoration:none}
.evgroup:target{background:#fff8c5;border-radius:8px;padding:6px 10px}
.pill{display:inline-block;padding:3px 11px;border-radius:20px;font-size:11px;font-weight:700;
 letter-spacing:.07em;text-transform:uppercase;color:#fff}
.PASS{background:#1a7f37}.DEFECT{background:#cf222e}.BLOCKED{background:#9a6700}
.KNOWN{background:#6e7781}.INCONCLUSIVE{background:#0969da}
.DELETED{background:#6f42c1}.SUSPENDED{background:#e36209}
.b-PASS{border-left:5px solid #1a7f37}.b-DEFECT{border-left:5px solid #cf222e}
.b-BLOCKED{border-left:5px solid #9a6700}.b-KNOWN{border-left:5px solid #6e7781}
.b-INCONCLUSIVE{border-left:5px solid #0969da}
.b-DELETED{border-left:5px solid #6f42c1}.b-SUSPENDED{border-left:5px solid #e36209}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #e1e4e8;vertical-align:top}
th{font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:#57606a}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px}
.tid{display:inline-block;background:#eef1f4;border:1px solid #d8dee4;border-radius:4px;
 padding:1px 7px;margin:2px 4px 2px 0;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px}
.hd{font-weight:600;font-size:16px;margin:8px 0 6px}
.det{color:#3d444d}
.note{background:#fff8e5;border:1px solid #e8d9a8;border-radius:8px;padding:14px 16px;margin-bottom:14px}
.foot{color:#57606a;font-size:12.5px;margin-top:34px;border-top:1px solid #d8dee4;padding-top:14px}
.ok{color:#1a7f37;font-weight:600}.bad{color:#cf222e;font-weight:600}
/* Results-by-integration table: clear, scannable, laymen-friendly */
table.results{border:1px solid #e1e4e8;border-radius:8px;table-layout:fixed;width:100%;font-size:13px}
.tablewrap{overflow-x:auto;margin:0 -4px;padding:0 4px}
table.results th{white-space:normal;font-size:10.5px;line-height:1.3}
table.results td{overflow-wrap:anywhere;line-height:1.4}
table.results tr.grp td{background:#f6f8fa;border-top:2px solid #d8dee4;padding:7px 10px;font-weight:600;font-size:12.5px}
table.results tr.grp .cnt{color:#57606a;font-weight:400;margin-left:6px}
table.results thead th{background:#f6f8fa;border-bottom:2px solid #d8dee4;
 position:sticky;top:0}
table.results tbody tr{transition:background .1s}
table.results tbody tr:hover{background:#fafcff}
table.results tbody td{vertical-align:middle;border-bottom:1px solid #eef1f4}
table.results tbody tr.b-PASS{border-left:4px solid #1a7f37}
table.results tbody tr.b-DEFECT{border-left:4px solid #cf222e}
table.results tbody tr.b-BLOCKED{border-left:4px solid #9a6700}
table.results tbody tr.b-KNOWN{border-left:4px solid #6e7781}
table.results tbody tr.b-INCONCLUSIVE{border-left:4px solid #0969da}
"""


def esc(x):
    return html.escape(str(x if x is not None else ""))


# --- monitor-type presentation ------------------------------------------------
# Maps Site24x7 monitor type codes to a human-friendly label + emoji so the
# report reads clearly for a layman or a new joinee. This is EXTENSIBLE: adding
# a new monitor type (or a new website-monitoring variant) is a one-line entry
# here — nothing else in the report needs to change. Unknown types fall back to
# the raw code, so a brand-new type still renders sensibly without a code edit.
MONITOR_TYPE_LABELS = {
    # Website / web-application monitoring (and its variants)
    "URL":          ("🌐", "Website (URL)"),
    "HOMEPAGE":     ("🌐", "Website (Homepage)"),
    "REALBROWSER":  ("🖥️", "Web App — Real Browser"),
    "WEBTRANSACTION": ("🖥️", "Web Transaction (Browser)"),
    "RBM":          ("🖥️", "Web App — Real Browser"),
    "SSL_CERT":     ("🔒", "SSL / TLS Certificate"),
    "SSL":          ("🔒", "SSL / TLS Certificate"),
    "DOMAINEXPIRY": ("📆", "Domain Expiry"),
    "PORT":         ("🔌", "Port / TCP"),
    "DNS":          ("🧭", "DNS"),
    "REST_API":     ("🔗", "REST API"),
    "RESTAPI":      ("🔗", "REST API"),
    "SOAP":         ("🔗", "SOAP Web Service"),
    "FTP":          ("📂", "FTP / SFTP"),
    "SMTP":         ("✉️", "Mail Server (SMTP)"),
    "WEBSOCKET":    ("🔗", "WebSocket"),
    "HEARTBEAT":    ("💓", "Heartbeat / Cron"),
    # Infrastructure / server monitoring
    "SERVER":       ("🖧", "Server"),
    "WINDOWSSERVER": ("🖧", "Windows Server"),
    "LINUXSERVER":  ("🖧", "Linux Server"),
}


def monitor_type_badge(mon_type):
    """Return a clear, self-explanatory badge for a monitor type.

    Falls back gracefully for unknown/future types so the report never breaks
    when new monitor types are introduced.
    """
    raw = str(mon_type or "").strip().upper()
    if not raw:
        return '<span style="color:#8b949e;font-size:11px">—</span>'
    emoji, label = MONITOR_TYPE_LABELS.get(raw, ("📊", raw.title()))
    return (f'<span style="display:inline-block;background:#eef3fb;'
            f'border:1px solid #cfe0f5;border-radius:12px;padding:1px 9px;'
            f'font-size:11px;color:#0b4f8a;white-space:nowrap" '
            f'title="Monitor type: {esc(raw)}">{emoji} {esc(label)}</span>')


# --- lifecycle-stage presentation --------------------------------------------
# Turns the terse internal verdict strings ("PASS create+close", "FAIL never
# closed", "PASS create+update@UP", ...) into clear, plain-English chips that a
# non-technical reader can understand at a glance. Each lifecycle step is shown
# as its own tick/cross so the reader sees exactly WHERE a problem is.
def lifecycle_steps_html(finding):
    """Render Created / Recovered-Closed as explicit ✓/✗ step chips.

    Uses the structured ticket-id lists (not the raw verdict string) so the
    display is robust and identical in meaning to the ticket-lifecycle logic.
    """
    created = finding.get("created_ticket_ids") or []
    closed = finding.get("closed_ticket_ids") or []
    resolved = ((finding.get("matched_ticket_ids") or [])
                + (finding.get("matched_on_up_ticket_ids") or []))
    bucket = finding.get("bucket")

    def chip(ok, text, warn=False):
        if ok:
            col, bg, bd, ico = "#1a7f37", "#e6f4ea", "#b7dfc4", "✓"
        elif warn:
            col, bg, bd, ico = "#9a6700", "#fff4d6", "#e8d9a8", "…"
        else:
            col, bg, bd, ico = "#cf222e", "#fde8e8", "#f3c0c0", "✗"
        return (f'<span style="display:inline-block;background:{bg};'
                f'border:1px solid {bd};border-radius:4px;padding:1px 7px;'
                f'margin:1px 3px 1px 0;font-size:11px;font-weight:600;'
                f'color:{col};white-space:nowrap">{ico} {esc(text)}</span>')

    if finding.get("collab"):
        return "".join(chip(st["ok"], st["state"])
                       for st in finding["collab"]["steps"])
    if finding.get("notify_only"):
        ok = bucket == PASS
        return chip(ok, "Alert delivered" if ok else "Delivery failed")

    # Not a lifecycle finding (blocked monitor / server coverage / no rows)
    if bucket in (BLOCKED, INCONCLUSIVE, KNOWN) and not created:
        return '<span style="color:#8b949e;font-size:11px">not tested</span>'

    created_ok = bool(created)
    recovered_ok = bool(resolved or closed)
    parts = [chip(created_ok, "Ticket created")]
    if created_ok and not recovered_ok and bucket == PASS:
        # unusual: passed but no recovery evidence captured
        parts.append(chip(True, "Recovered", warn=True))
    else:
        parts.append(chip(recovered_ok, "Recovered → closed"))
    return "".join(parts)


def db_evidence_html(evidence_map):
    """Render a compact DB-source badge for every ticket ID in the finding.

    WEB_MON ALIGNMENT — shows exactly which Cassandra field each ticket ID
    came from, proving the suite reads from WM_ALERT_LOGS.RequestMessageId
    (the canonical field written by AlertLogs.addAlertLogToApplog() in
    Web_Mon) rather than from a regex guess on the human-readable Message.
    """
    if not evidence_map:
        return '<span style="color:#8b949e">no DB metadata</span>'
    parts = []
    for tid, ev in evidence_map.items():
        src = ev.get("ticket_id_source", "Message regex")
        field = ev.get("cassandra_field", "WM_ALERT_LOGS.RequestMessageId")
        val = ev.get("cassandra_value", tid)
        op = ev.get("operation", "?")
        alert_st = ev.get("alert_status", "?")
        sn_sys_id = ev.get("sn_sys_id")  # ServiceNow: internal UUID
        # ── Source colour logic ─────────────────────────────────────────────
        # Green  = read directly from RequestMessageId (canonical DB field)
        # Amber  = regex fallback on Message text
        # Blue   = ServiceNow INC# extracted from Message (sys_id in DB)
        if src.startswith("found in tool"):
            colour = "#8250df"   # purple — read back from the tool itself
            label = "✓ found in tool (not in Alert Log)"
        elif "SN INC#" in src:
            colour = "#0969da"   # blue — SN-specific dual-ID path
            label = "✓ SN INC# (sys_id in DB)"
        elif src.startswith("RequestMessageId"):
            # FIX: stage3 also writes "RequestMessageId (sys_id, ...)"; an
            # exact == test showed those genuine DB reads as regex guesses.
            colour = "#1f883d"   # green — canonical DB field
            label = "✓ DB field"
        else:
            colour = "#9a6700"   # amber — regex fallback
            label = "⚠ regex fallback"
            field = "Message text (RequestMessageId was empty)"
        sys_id_hint = (f" | sys_id={esc(sn_sys_id)}" if sn_sys_id else "")
        parts.append(
            f'<span title="Cassandra: {esc(field)} = {esc(str(val))} | '
            f'op={esc(op)} alert={esc(alert_st)}{sys_id_hint}" '
            f'style="color:{colour};margin-right:8px">'
            f'{esc(tid)}&nbsp;<em>{label}</em></span>'
        )
    return " ".join(parts) if parts else '<span style="color:#8b949e">none</span>'


def tickets_html(ids, warn_multiple=False):
    if not ids:
        return '<span style="color:#8b949e">none recorded</span>'
    rendered = "".join(f'<span class="tid">{esc(t)}</span>' for t in ids)
    if warn_multiple and len(ids) > 1:
        tip = (
            "Multiple tickets were created in this cycle — one per alert event "
            "(e.g. DOWN and TROUBLE each open a new ticket). "
            "Only the ticket matched to a recovery row appears in Created AND Closed."
        )
        rendered += (
            f' <span style="color:#9a6700;font-size:11px;font-weight:600;" '
            f'title="{tip}">'
            f'&#9888;&nbsp;{len(ids)} tickets — see &quot;Created AND Closed&quot; for the matched one'
            f'</span>'
        )
    return rendered


def write_html(path, ctx):
    f = ctx["findings"]
    counts = ctx["counts"]
    cyc = ctx["cycle"] or {}
    env = ctx["env"]

    # Plain-English meaning for the overall result, shown under the status
    # pill so a non-technical reader instantly understands the verdict.
    RESULT_MEANING = {
        PASS:        "Working correctly",
        DEFECT:      "Product bug — needs a developer",
        BLOCKED:     "Not tested (setup/access issue)",
        KNOWN:       "Known issue, tracked separately",
        INCONCLUSIVE: "Not enough evidence — re-run",
    }

    def _alertlog_cell(x):
        rows_n = x.get("alert_log_rows")
        failed = x.get("failed_rows") or 0
        if rows_n in (None, 0) and not failed:
            return '<span style="color:#8b949e">no rows</span>'
        txt = f'{rows_n} row(s)'
        if failed:
            return (f'<span style="color:#9a6700">{esc(txt)}, '
                    f'{esc(failed)} failed</span>')
        return f'<span style="color:#1a7f37">{esc(txt)} ✓</span>'

    def _tool_cell(x):
        if x.get("collab"):
            return ('<span style="color:#8b949e">not read back &mdash; hook '
                    'URL only (no read key)</span>')
        if x.get("notify_only"):
            return ('<span style="color:#57606a">not needed &mdash; chat / '
                    'notification tool (no ticket)</span>')
        tv = str(x.get("tool_verdict") or "")
        tool = x.get("tool")
        if not tv:
            return ('<span style="color:#8b949e">not checked</span>'
                    if not tool else
                    f'<span style="color:#8b949e">{esc(tool)}: not checked</span>')
        low = tv.lower()
        toolp = f'{esc(tool)}: ' if tool else ''
        # A tool-side read that never ran (NOT CONFIGURED / NO ADAPTER) must
        # NOT say "confirmed" — that wrongly implies we read the ticket back
        # inside the tool. Say plainly that Layer-2 (Alert Logs) is the proof
        # for this row and the optional tool read-back was not available.
        if "not configured" in low or "no adapter" in low:
            return (f'<span style="color:#8b949e">{toolp}read-back not '
                    f'available — proven by Alert Logs</span>')
        if low.startswith("blocked"):
            return (f'<span style="color:#9a6700">{toolp}read-back blocked '
                    f'(access issue)</span>')
        if low.startswith("pass") or "all found" in low:
            col, ico = "#1a7f37", "✓"
        elif low.startswith("fail") or "none found" in low:
            col, ico = "#9a6700", "⚠"
        else:
            col, ico = "#57606a", "•"
        return f'<span style="color:{col}">{toolp}confirmed {ico}</span>'

    def _log_chips(x):
        ls = x.get("log_steps")
        if not ls:
            return ""
        chips = "".join(
            f'<span style="display:inline-block;font-size:10.5px;margin:2px 3px 0 0;'
            f'color:{"#1a7f37" if st["ok"] else "#cf222e"}">'
            f'{"✓" if st["ok"] else "✗"} {esc(st["state"])}</span>'
            for st in ls["steps"])
        return f'<div style="margin-top:4px;color:#57606a;font-size:10.5px">Alert Log: {chips}</div>'

    rows = ""
    _order = [DEFECT, BLOCKED, INCONCLUSIVE, KNOWN, PASS]
    _order += sorted({y["bucket"] for y in f} - set(_order))
    _sorted = sorted(f, key=lambda y: _order.index(y["bucket"]))
    _last = None
    for x in _sorted:
        bucket = x["bucket"]
        if bucket != _last:
            _n = sum(1 for y in f if y["bucket"] == bucket)
            rows += (f'<tr class="grp"><td colspan="7"><span class="pill {bucket}">'
                     f'{bucket}</span><span class="cnt">{_n} row(s) &mdash; '
                     f'{esc(RESULT_MEANING.get(bucket, ""))}</span></td></tr>')
            _last = bucket
        meaning = RESULT_MEANING.get(bucket, "")
        rows += f"""<tr class="b-{bucket}">
<td>{monitor_type_badge(x.get('monitor_type'))}<div style="margin-top:3px;font-size:12.5px;color:#1b1f23">{esc(x.get('monitor'))}</div></td>
<td><strong>{esc(x['integration'])}</strong>{(f'<div style="font-size:10.5px;color:#57606a">via {esc(x["tool"])}</div>' if x.get('tool') else '')}</td>
<td><span class="pill {bucket}">{bucket}</span><div style="font-size:10.5px;color:#57606a;margin-top:4px">{esc(meaning)}</div></td>
<td>{lifecycle_steps_html(x)}{_log_chips(x)}</td>
<td style="font-size:12.5px">{esc(x['headline'])}</td>
<td style="font-size:12px">{_alertlog_cell(x)}</td>
<td style="font-size:12px">{_tool_cell(x)}</td></tr>"""

    def _collab_table(c):
        trs = ""
        for st in c["steps"]:
            res = ('<span class="ok">✓ sent</span>' if st["ok"]
                   else f'<span class="bad">✗ {esc(st["why"])}</span>')
            trs += (f'<tr><td><strong>{esc(st["state"])}</strong></td>'
                    f'<td class="mono">{esc(st["sent_at"] or "—")}</td>'
                    f'<td style="font-size:12.5px">{esc(st["message"] or "—")}</td>'
                    f'<td>{res}</td></tr>')
        for d in c.get("extra_rows") or []:
            trs += (f'<tr style="color:#57606a"><td>{esc(d["status"])} '
                    f'(extra)</td><td class="mono">{esc(d["sent_at"])}</td>'
                    f'<td style="font-size:12.5px">{esc(d["message"])}</td>'
                    f'<td>not part of the route</td></tr>')
        t_lbl = c.get("time_label") or f'Sent to {c["app"]} at'
        m_lbl = c.get("msg_label") or "Alert Log message"
        return (f'<table><tr><th style="width:110px">State</th>'
                f'<th style="width:170px">{esc(t_lbl)}</th>'
                f'<th>{esc(m_lbl)}</th><th style="width:200px">Result</th>'
                f'</tr>{trs}</table>')

    def _log_steps_block(x):
        ls = x.get("log_steps")
        if not ls:
            return ""
        return ('<p class="det" style="margin:12px 0 4px"><strong>Alert Log '
                '&mdash; one row per state the monitor went through</strong></p>'
                + _collab_table(ls))

    def _evidence_card(x):
        if x.get("collab"):
            c = x["collab"]
            return f"""<div class="card b-{x['bucket']}">
<span class="pill {x['bucket']}">{x['bucket']}</span>
<div class="hd">{esc(x.get('monitor'))} &nbsp;/&nbsp; {esc(x['integration'])} &mdash; {esc(x['headline'])}</div>
<p class="det">{esc(x['detail'])}</p>
<table>
<tr><th style="width:190px">Collaboration tool</th><td>{esc(c['app'])} (no ticket &mdash; one message per state change)</td></tr>
<tr><th>Route driven</th><td class="mono">{esc(c['route'])}</td></tr>
<tr><th>Alert log rows</th><td class="mono">{esc(x['alert_log_rows'])} (failed deliveries: {esc(x['failed_rows'])})</td></tr>
<tr><th>Message in the channel</th><td>{esc(c['channel_check'])}</td></tr>
</table>{_collab_table(c)}</div>"""
        tool_rows = ""
        for t in x["tool_tickets"]:
            state = ("found" if t.get("found") else "NOT FOUND")
            tool_rows += (f'<tr><td class="mono">{esc(t.get("ticket_id"))}</td>'
                          f'<td>{esc(state)}</td>'
                          f'<td>{esc(t.get("status") or t.get("error"))}</td></tr>')
        tool_tbl = ("<table><tr><th>ticket</th><th>lookup</th>"
                    "<th>status in tool</th></tr>" + tool_rows + "</table>"
                    if tool_rows else "")
        return f"""<div class="card b-{x['bucket']}">
<span class="pill {x['bucket']}">{x['bucket']}</span>
<div class="hd">{esc(x.get('monitor'))} &nbsp;/&nbsp; {esc(x['integration'])} &mdash; {esc(x['headline'])}</div>
<p class="det">{esc(x['detail'])}</p>
<table>
<tr><th style="width:190px">Created ticket ids</th><td>{tickets_html(x['created_ticket_ids'], warn_multiple=len(x['created_ticket_ids']) > 1)}</td></tr>
<tr><th>Closed ticket ids</th><td>{tickets_html(x['closed_ticket_ids'])}</td></tr>
<tr><th>Updated ticket ids</th><td>{tickets_html(x['updated_ticket_ids'])}</td></tr>
<tr><th>Created AND closed</th><td>{tickets_html(x['matched_ticket_ids'] + x['matched_on_up_ticket_ids'])}</td></tr>
<tr><th>Alert log rows</th><td class="mono">{esc(x['alert_log_rows'])} (failed deliveries: {esc(x['failed_rows'])})</td></tr>
<tr><th>Verified in tool</th><td>{esc(x['tool'] or 'not checked')}</td></tr>
<tr><th style="color:#6e7681;font-size:11px">Ticket ID source (DB)</th><td style="font-size:11px;color:#6e7681;font-family:monospace">{db_evidence_html(x.get('webmon_db_evidence', {}))}</td></tr>
</table>{tool_tbl}{_log_steps_block(x)}{_collab_table(x["itsm_steps"]) if x.get("itsm_steps") else ""}</div>"""

    # Evidence grouped by verdict (worst first). Each group has an anchor
    # (#ev-DEFECT, #ev-BLOCKED, ...) that the Executive summary tiles link
    # to. Plain HTML links only -- Jenkins' report CSP blocks JavaScript.
    order = [DEFECT, BLOCKED, INCONCLUSIVE, KNOWN, PASS]
    order += sorted({x["bucket"] for x in f} - set(order))
    blocks = ""
    for bk in order:
        group = [x for x in f if x["bucket"] == bk]
        if not group:
            continue
        blocks += (f'<div class="evgroup" id="ev-{bk}">'
                   f'<span class="pill {bk}">{bk}</span>'
                   f'<span class="cnt">{len(group)} result(s)</span>'
                   f'<a class="top" href="#summary">&uarr; back to summary</a></div>')
        blocks += "".join(_evidence_card(x) for x in group)

    def _tile(bucket, label, colour):
        n = counts.get(bucket, 0)
        inner = (f'<div class="n" style="color:{colour}">{n}</div>'
                 f'<div class="l">{label}</div>')
        if n and any(x["bucket"] == bucket for x in f):
            return (f'<a class="tile" href="#ev-{bucket}" title="Jump to the '
                    f'{label} results">{inner}<div class="go">view &darr;</div></a>')
        return f'<div class="tile zero">{inner}</div>'

    fresh_cycle = ctx.get("cycle_this_run")
    restored = cyc.get("restored")
    verified = cyc.get("restore_verified")
    clean = bool(restored and verified)
    if cyc:
        per_mon = ""
        for mid, d in (cyc.get("restore_detail") or {}).items():
            if not isinstance(d, dict):
                continue
            # "post_restore_all_up" is NOT a monitor -- it is the final
            # "are they all UP again?" check. It used to be printed as if it
            # were a monitor, giving the meaningless row
            # "post_restore_all_up NOT CONFIRMED — keyword now (original )".
            if mid == "post_restore_all_up":
                st = d.get("status") or {}
                names = {str(m.get("monitor_id")): m.get("name")
                         for m in (cyc.get("monitors") or [])}
                seen = ", ".join(f"{names.get(str(k)) or k}={v}"
                                 for k, v in st.items()) or "no status read"
                per_mon += (f'<tr><th>All monitors UP after restore</th>'
                            f'<td class="mono"><span class='
                            f'"{"ok" if d.get("ok") else "bad"}">'
                            f'{"yes" if d.get("ok") else "NOT CONFIRMED"}'
                            f'</span> &mdash; {esc(seen)} '
                            f'(waited {esc(d.get("secs"))}s)</td></tr>')
                continue
            okk = d.get("restored") and d.get("verified")
            per_mon += (f'<tr><th>{esc(d.get("name") or mid)}</th>'
                        f'<td class="mono"><span class="{"ok" if okk else "bad"}">'
                        f'{"restored and re-read from server" if okk else "NOT CONFIRMED"}'
                        f'</span> &mdash; keyword now {esc(d.get("keyword_now"))} '
                        f'(original {esc(d.get("keyword_original"))}), '
                        f'backup {esc(d.get("backup"))}</td></tr>')
        cleanup = (f'<p><span class="{"ok" if clean else "bad"}">'
                   f'{"ENVIRONMENT RESTORED AND VERIFIED" if clean else "RESTORATION NOT CONFIRMED - CHECK THE MONITORS BY HAND"}'
                   f'</span></p><table>'
                   f'<tr><th style="width:230px">Cycle ran in this session</th>'
                   f'<td class="mono">{"yes" if fresh_cycle else "no &mdash; values below are from the most recent cycle, not this run"}</td></tr>'
                   f'<tr><th>Cycle verdict</th><td class="mono">{esc(cyc.get("verdict"))}</td></tr>'
                   f'</table>'
                   f'<table>{per_mon}</table>')
    else:
        cleanup = ('<p>The alert cycle was not run in this session '
                   '(--skip-cycle or --report-only). Nothing was modified, '
                   'so nothing needed restoring.</p>')

    recs = ctx["env"].get("integration_records") or []
    if recs:
        rows_i = ""
        for r in sorted(recs, key=lambda x: str(x.get("name"))):
            kind = ("ITSM — ticket read back inside the tool"
                    if is_itsm(r) else
                    "delivery checked in Alert Logs only")
            st = str(r.get("status") or "Active")
            st_low = st.lower().strip()
            if st_low in ("inactive", "suspended", "disabled", "0"):
                cls = "bad"
                st_label = "⏸️ Suspended"
            else:
                cls = "ok"
                st_label = "✅ Active"
            rows_i += (f'<tr><td><strong>{esc(r.get("name"))}</strong></td>'
                       f'<td class="mono">{esc(app_label(r))}</td>'
                       f'<td class="mono"><span class="{cls}">{st_label}</span></td>'
                       f'<td>{kind}</td></tr>')
        integrations_html = (
            f'<div class="card"><p>Captured live from the account at run '
            f'time, so integrations that have been deleted do not appear.</p>'
            f'<table><tr><th>Integration</th><th>App</th><th>Status</th>'
            f'<th>How it is verified</th></tr>{rows_i}</table></div>')
    else:
        integrations_html = (
            '<div class="note"><strong>The live integration list was not '
            'captured for this run.</strong><p>Integration names below come '
            'from the Alert Logs, which are historical — any integration '
            'deleted from the account may still appear as though it were '
            'live. Capture the list with '
            '<code>python3 itsm.py -a &lt;account&gt; --integrations</code>.'
            '</p></div>')

    # ── Trigger Test HTML block ──────────────────────────────────────────────
    trigger_test_results = (ctx.get("trigger_test") or {}).get("results") or []
    # SCOPE GATE: a stale stage0 result (e.g. in --report-only) may contain
    # integrations outside the suite's scope. Drop them so the pre-flight
    # table only shows the integrations this suite is responsible for.
    _scope_for_tt = ctx.get("scope")
    if _scope_for_tt is not None and trigger_test_results:
        trigger_test_results = [
            r for r in trigger_test_results
            if in_scope(r.get("name"), _scope_for_tt)]
    if trigger_test_results:
        import stage0_trigger_test as _s0
        trigger_test_html = _s0.trigger_test_html_block(trigger_test_results)
    else:
        trigger_test_html = (
            '<div class="note">'
            '<strong>Pre-flight Trigger Test was not run for this report.</strong>'
            '<p>Run <code>python3 stage0_trigger_test.py</code> before the '
            'alert lifecycle to validate all integrations. '
            'Re-run <code>python3 run_all.py</code> to include the results.</p>'
            '</div>'
        )

    # The results are stored at the TOP level of ctx (ctx["itsm_first"]).
    # This used to read ctx["env"]["itsm_first"], which never exists, so the
    # table was always replaced by "did not run" -- even on good runs.
    itsm_first_data = (ctx.get("itsm_first")
                       or ctx["env"].get("itsm_first") or {})
    # SCOPE GATE for the ITSM-First table. Map each in-scope integration to
    # the ITSM tool_key that backs it (same resolution stage4 uses), then
    # show only those tools. A tool that only backs out-of-scope
    # integrations (e.g. HALO, TOPdesk) is dropped, so tickets those tools
    # created for integrations we do not follow never appear.
    _scope_tt = ctx.get("scope")
    _allowed_tool_keys = None
    if _scope_tt is not None:
        try:
            import stage4_tickets as _s4
            _tools = _s4.build_tools()
            _allowed_tool_keys = set()
            for _rec in (ctx["env"].get("integration_records") or []):
                _nm = _rec.get("name")
                if not in_scope(_nm, _scope_tt):
                    continue
                _modes = []
                raw = _rec.get("raw") or {}
                _t = _s4.pick_tool(_nm, _tools, _modes)
                if _t is not None:
                    for _k, _obj in _tools.items():
                        if _obj is _t:
                            _allowed_tool_keys.add(_k)
                            break
        except Exception:  # noqa: BLE001
            _allowed_tool_keys = None
    # Only tools that back an integration actually reported on (Stage 4
    # named the tool per integration). Before, every tool with credentials
    # was listed, e.g. HALO with "0 tickets" in an account with no HALO
    # integration, which reads like a failure.
    _reported_tools = {str(x.get("tool")) for x in f if x.get("tool")}
    if itsm_first_data:
        rows_if = ""
        for mid, data in itsm_first_data.items():
            mon_txt = esc(data.get("monitor_text") or mid)
            for tool_result in (data.get("results") or []):
                tool_name = tool_result.get("tool", "")
                tool_key = tool_result.get("tool_key", "")
                # Drop tools that do not back any in-scope integration.
                if (_allowed_tool_keys is not None
                        and tool_key not in _allowed_tool_keys):
                    continue
                if _reported_tools and tool_name not in _reported_tools:
                    continue
                tickets = tool_result.get("tickets") or []
                if not tool_result.get("configured"):
                    rows_if += (f'<tr><td>{mon_txt}</td><td>{esc(tool_name)}</td>'
                                f'<td class="mono">not configured</td>'
                                f'<td>-</td><td>-</td></tr>')
                    continue
                if tool_result.get("error"):
                    rows_if += (f'<tr><td>{mon_txt}</td><td>{esc(tool_name)}</td>'
                                f'<td class="mono bad">search failed</td>'
                                f'<td>{esc(tool_result["error"])}</td>'
                                f'<td>-</td></tr>')
                    continue
                if not tickets:
                    rows_if += (f'<tr><td>{mon_txt}</td><td>{esc(tool_name)}</td>'
                                f'<td class="mono">0 tickets</td>'
                                f'<td>no tickets created in this window</td>'
                                f'<td>-</td></tr>')
                    continue
                for t in tickets:
                    anc = t.get("anchor")
                    # This table was never rendered before (see the ctx fix
                    # above), so read every field defensively -- one odd
                    # ticket must not crash the whole report.
                    if isinstance(anc, dict):
                        try:
                            lag = f'+{float(anc.get("lag_seconds")):.0f}s'
                        except (TypeError, ValueError):
                            lag = ""
                        anc_text = (f'{esc(anc.get("from"))}&rarr;'
                                    f'{esc(anc.get("to"))} at '
                                    f'{esc(anc.get("change_at_raw"))}'
                                    + (f', {lag}' if lag else ""))
                    else:
                        anc_text = "no anchor"
                    rows_if += (f'<tr><td>{mon_txt}</td><td>{esc(tool_name)}</td>'
                                f'<td class="tid">{esc(t.get("ticket_id"))}</td>'
                                f'<td>{esc(t.get("status",""))}</td>'
                                f'<td>{anc_text}</td></tr>')
        itsm_first_html = (
            f'<table><tr><th>Monitor</th><th>Tool</th><th>Ticket</th><th>Status</th>'
            f'<th>Anchored to state change</th></tr>{rows_if}</table>')
    else:
        itsm_first_html = ('<p class="note">'
                           + esc(ctx.get("itsm_first_note")
                                 or "ITSM-first verification did not run "
                                    "for this report.")
                           + '</p>')

    collab_rows = [x for x in f if x.get("collab")]
    if collab_rows:
        ch = ""
        for x in sorted(collab_rows, key=lambda y: (str(y.get("monitor")),
                                                     str(y["integration"]))):
            ch += (f'<tr class="b-{x["bucket"]}"><td>{esc(x.get("monitor"))}</td>'
                   f'<td><strong>{esc(x["integration"])}</strong>'
                   f'<div style="font-size:10.5px;color:#57606a">'
                   f'{esc(x["collab"]["app"])}</div></td>'
                   f'<td><span class="pill {x["bucket"]}">{x["bucket"]}</span></td>'
                   f'<td>{lifecycle_steps_html(x)}</td></tr>'
                   f'<tr><td colspan="4" style="padding-top:0">'
                   f'{_collab_table(x["collab"])}</td></tr>')
        collab_html = (
            '<div class="card"><p>Slack, Discord and other chat tools create '
            'no ticket. Each state the monitor went through must reach the '
            'channel as its own alert, so every state is checked separately '
            'in Site24x7&rsquo;s Alert Logs.</p>'
            '<table><tr><th>Monitor</th><th>Integration</th><th>Result</th>'
            f'<th>Alert per state</th></tr>{ch}</table></div>')
    else:
        collab_html = ('<p class="note">No collaboration integration '
                       '(Slack, Discord, ...) took part in this run.</p>')

    defects = [x for x in f if x["bucket"] == DEFECT]
    if defects:
        dhtml = "".join(
            f'<div class="card b-DEFECT"><div class="hd">DEFECT &mdash; '
            f'{esc(d["integration"])} on {esc(d.get("monitor"))}: '
            f'{esc(d["headline"])}</div>'
            f'<p class="det">{esc(d["detail"])}</p>'
            f'<p><strong>Evidence:</strong> {tickets_html(d["created_ticket_ids"])}</p>'
            f'<p><strong>Reproduce:</strong> <code>python3 run_all.py '
            f'--monitor-id {esc(d.get("monitor_id"))}</code> on '
            f'<code>{esc(env.get("grid"))}</code></p></div>'
            for d in defects)
    else:
        dhtml = ('<div class="card"><p>No application defects detected in '
                 'this run.</p></div>')

    sc = (cyc or {}).get("server_coverage") or {}
    server_banner = ""
    if sc.get("attempted") and sc.get("skipped"):
        rows_ = "".join(
            f'<tr><th>{esc(v.get("name"))}</th>'
            f'<td class="mono">{esc(v.get("status"))}</td></tr>'
            for v in (sc.get("monitors") or {}).values())
        server_banner = (
            f'<div class="note"><strong>SERVER MONITOR COVERAGE WAS '
            f'SKIPPED.</strong>'
            f'<p>All server monitors were unreachable and could not be '
            f'connected. They were given {esc(sc.get("waited_seconds"))} '
            f'seconds to recover; at least {esc(sc.get("min_required"))} had '
            f'to be UP or TROUBLE and none qualified.</p>'
            f'<p><strong>Only the website monitors were tested in this run. '
            f'Server integrations are UNTESTED — not passed, not failed.'
            f'</strong></p><table>{rows_}</table></div>')

    blockers = [x for x in f if x["bucket"] == BLOCKED]
    bnote = ""
    if blockers:
        items = "".join(f'<li><strong>{esc(b["integration"])}</strong>: '
                        f'{esc(b["headline"])}</li>' for b in blockers)
        bnote = (f'<div class="note"><strong>Read this before acting on the '
                 f'results.</strong><p>{len(blockers)} integration(s) could '
                 f'not be verified because the test harness could not reach '
                 f'the tool. These are <em>not</em> product defects and must '
                 f'not be raised as bugs. They are untested.</p>'
                 f'<ul>{items}</ul></div>')

    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Site24x7 ITSM End-to-End Report {esc(ctx['started'])}</title>
<style>{CSS}</style></head><body><div class="wrap">
<h1>Site24x7 ITSM End-to-End Test Report</h1>
<p class="sub">Build deployed in: {esc(env.get('grid'))}<br>
Account: <strong>{esc(os.environ.get('S247_ACCOUNT', '(not set)'))}</strong>
&nbsp;&middot;&nbsp; User: {esc(os.environ.get('S247_LOGIN_USER', '(not set)'))}<br>
Run started {esc(ctx['started'])} &nbsp;&middot;&nbsp; Run ended {esc(ctx['finished'])} &nbsp;&middot;&nbsp; Duration {esc(ctx['duration'])}</p>

<h2 id="summary">Executive summary</h2>
<div class="tiles">
{_tile(PASS, "Pass", "#1a7f37")}
{_tile(DEFECT, "Defect", "#cf222e")}
{_tile(BLOCKED, "Blocked", "#9a6700")}
{_tile(KNOWN, "Known", "#6e7781")}
{_tile(INCONCLUSIVE, "Inconclusive", "#0969da")}
</div>
{server_banner}
<div class="card"><p><strong>Build health: <span class="pill {ctx['health']}">{ctx['health']}</span></strong></p>
<p class="det">{esc(ctx['health_reason'])}</p></div>
{bnote}

<h2>Environment</h2>
<div class="card"><table>
<tr><th style="width:230px">Grid</th><td class="mono">{esc(env.get('grid'))}</td></tr>
<tr><th>Monitors under test</th><td class="mono">{esc(env.get('monitor_name') or env.get('monitor_id'))}</td></tr>
<tr><th>Monitor type(s)</th><td>{env.get('monitor_types_html') or '<span class="mono">—</span>'}</td></tr>
<tr><th>Integrations filter</th><td class="mono">{("only the " + str(len(env.get("live_integrations") or [])) + " integration(s) currently configured in this account are reported" + ((" &mdash; excluded as deleted: " + esc(", ".join(env.get("excluded_integrations") or []))) if env.get("excluded_integrations") else "")) if env.get("live_integrations") else "NOT APPLIED &mdash; integrations.json missing, so deleted integrations may appear as live"}</td></tr>
<tr><th>Alert log window</th><td class="mono">{esc(env.get('hours'))} hour(s)</td></tr>
<tr><th>Host</th><td class="mono">{esc(env.get('host'))}</td></tr>
<tr><th>Report generated</th><td class="mono">{esc(ctx['finished'])}</td></tr>
</table></div>

<h2>Pre-flight Trigger Test &nbsp;<span style="font-size:13px;font-weight:400;color:#57606a">(fired before the alert lifecycle)</span></h2>
{trigger_test_html}

<h2>Third-party integrations configured in this account</h2>
{integrations_html}

<h2>ITSM-First Verification (Primary Evidence)</h2>
<div class="card">
<p>Tickets found by searching each ITSM tool directly for this cycle's window. These are real-time results — not derived from Alert Logs.</p>
{itsm_first_html}
</div>

<h2>Collaboration Verification (Slack / Discord)</h2>
{collab_html}

<h2>Results by integration</h2>
<div class="card">
<p class="det" style="margin-top:0">Each row is one integration tested against one monitor. Read it left-to-right:
<strong>what</strong> was monitored &rarr; <strong>which</strong> integration &rarr; the overall <strong>result</strong> &rarr;
the <strong>ticket life-cycle</strong> steps &rarr; and the two independent <strong>proofs</strong>
(Site24x7's own Alert Logs, and the ticket read back inside the ITSM tool).</p>
<div class="tablewrap"><table class="results">
<colgroup><col style="width:13%"><col style="width:16%"><col style="width:12%">
<col style="width:13%"><col style="width:22%"><col style="width:11%"><col style="width:13%"></colgroup>
<thead><tr>
<th>Monitor</th>
<th>Integration</th>
<th>Result</th>
<th>Ticket steps</th>
<th>What happened</th>
<th>Proof 1: Alert Logs</th>
<th>Proof 2: Inside the tool</th>
</tr></thead>
<tbody>
{rows}</tbody></table></div>
<p class="det" style="margin-bottom:0;margin-top:14px;font-size:12px;color:#57606a">
<strong>Life-cycle steps:</strong>
<span style="color:#1a7f37">✓ green</span> = done &nbsp;·&nbsp;
<span style="color:#cf222e">✗ red</span> = missing &nbsp;·&nbsp;
<span style="color:#9a6700">… amber</span> = passed but not independently re-confirmed.
A healthy integration shows <em>Ticket created</em> ✓ then <em>Recovered → closed</em> ✓.
</p>
</div>

<h2>Evidence detail</h2>
{blocks}

<h2>Defects for development</h2>
{dhtml}

<h2>Cleanup and restoration</h2>
<div class="card">{cleanup}</div>

<p class="foot"><strong>How to read this report</strong><br>
<span style="color:#1a7f37">&#9632; PASS</span> &mdash; the integration worked correctly: a ticket was created when the monitor went down and closed when it recovered.<br>
<span style="color:#cf222e">&#9632; DEFECT</span> &mdash; something went wrong in the product. A developer needs to investigate and fix this.<br>
<span style="color:#9a6700">&#9632; BLOCKED</span> &mdash; our test setup could not connect to the tool (expired credentials, network issue, etc). This is NOT a product bug &mdash; the integration was simply not tested. Do not file a bug for it.<br>
<span style="color:#6e7781">&#9632; KNOWN</span> &mdash; a real issue that has already been identified and is being tracked separately.<br>
<span style="color:#0969da">&#9632; INCONCLUSIVE</span> &mdash; not enough information to judge. Re-run with a wider time window or check the alert logs manually.<br><br>
This report contains no passwords, tokens or credentials. Safe to share with developers.</p>
</div></body></html>"""

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc)


def write_junit(path, ctx):
    cases = []
    for x in ctx["findings"]:
        # Include the monitor: with two monitors the same integration
        # appears twice, and Jenkins silently merges identically-named
        # cases -- one monitor's result would vanish from the trend.
        name = sx.quoteattr(
            f"{x['integration']} ticket lifecycle "
            f"[{x.get('monitor') or x.get('monitor_id') or 'monitor'}]")
        body = f"{x['headline']}. {x['detail']}"
        if x["bucket"] == DEFECT:
            inner = (f"<failure message={sx.quoteattr(x['headline'])} "
                     f"type=\"ProductDefect\">{sx.escape(body)}</failure>")
        elif x["bucket"] in (BLOCKED, KNOWN):
            # deliberately NOT a failure: harness problems and triaged issues
            # must never turn the build red.
            inner = (f"<skipped message={sx.quoteattr(x['bucket'] + ': ' + x['headline'])}/>")
        elif x["bucket"] == INCONCLUSIVE:
            inner = f"<skipped message={sx.quoteattr(x['headline'])}/>"
        else:
            inner = ""
        cases.append(f'  <testcase classname="itsm.integration" name={name} '
                     f'time="0">{inner}</testcase>')

    counts = ctx["counts"]
    total = len(ctx["findings"])
    fails = counts.get(DEFECT, 0)
    skips = counts.get(BLOCKED, 0) + counts.get(KNOWN, 0) + \
        counts.get(INCONCLUSIVE, 0)
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n'
           f'<testsuites><testsuite name="Site24x7 ITSM end-to-end" '
           f'tests="{total}" failures="{fails}" skipped="{skips}" '
           f'errors="0" timestamp={sx.quoteattr(ctx["started"])}>\n'
           + "\n".join(cases) + "\n</testsuite></testsuites>\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(xml)


# ==========================================================================

def main():
    ap = argparse.ArgumentParser(
        description="Stage 5 - run the whole ITSM suite and build a report")
    ap.add_argument("--monitor-ids", default=None,
                    help="comma-separated monitor ids to drive and verify, "
                         "e.g. 73970000000036006,73970000000110005")
    ap.add_argument("--monitor-id", default=None,
                    help="monitor to drive. Default: whatever stage2b picks, "
                         "read back from its result file.")
    ap.add_argument("--hours", type=int, default=2,
                    help="Alert Logs window for stage 3 (default 2)")
    ap.add_argument("--skip-cycle", action="store_true",
                    help="do not drive a new alert cycle, reuse the last one")
    ap.add_argument("--skip-tools", action="store_true",
                    help="skip stage 4 (tool-side verification)")
    ap.add_argument("--report-only", action="store_true",
                    help="run nothing, just rebuild the report from the "
                         "existing json files")
    ap.add_argument("--no-logreport", action="store_true",
                    help="skip the Log Report capture. Tickets then cannot "
                         "be anchored to real status changes, and the report "
                         "says the anchor was not applied.")
    ap.add_argument("--settle", type=int, default=120,
                    help="seconds to wait after the cycle before verifying, "
                         "so slow ticket creation is not mistaken for a "
                         "missing ticket (default 120)")
    ap.add_argument("--no-relogin", action="store_true",
                    help="do not try to re-authenticate if the session dies "
                         "mid-run (default is to retry once)")
    ap.add_argument("--wide-window", action="store_true",
                    help="ignore the cycle's exact timestamps and use the "
                         "rolling --hours window instead. Less precise; can "
                         "pick up tickets from earlier runs.")
    ap.add_argument("--window-pad", type=int, default=3,
                    help="minutes of margin either side of the cycle window "
                         "(default 3) to allow for delivery lag")
    ap.add_argument("--server-wait", type=int, default=None,
                    help="passed to stage2b: how long to give DOWN server "
                         "monitors to recover before skipping server "
                         "coverage (seconds)")
    ap.add_argument("--server-poll", type=int, default=None,
                    help="passed to stage2b: how often to re-check them")
    ap.add_argument("--routes", default=None,
                    help="passed to stage2b: state route per monitor, e.g. "
                         "'trouble,down;down,trouble'")
    ap.add_argument("--monitor-text", default="Do Not Delete",
                    help="text used to find ServiceNow incidents, which "
                         "carry no ticket id in the alert logs")
    ap.add_argument("--no-alert-logs", action="store_true",
                    help="skip the Alert Logs check in stage0 trigger test "
                         "(API layer only). Use when session cookie is not "
                         "available for the pre-flight check.")
    ap.add_argument("--skip-trigger-test", action="store_true",
                    help="skip the stage0 pre-flight trigger test entirely. "
                         "Not recommended — use only when the integrations "
                         "have already been validated manually.")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, change nothing")
    ap.add_argument("--events-monitor", default=None,
                    help="EVENT-BASED mode: drive this monitor's response "
                         "time (stage2c) instead of the keyword cycle. Its "
                         "notification profile must be 'Notify for every "
                         "event occurrence'.")
    ap.add_argument("--events-profile", default=None,
                    help="EVENT-BASED mode: dedicated threshold profile used "
                         "only for the test (never the monitor's own)")
    ap.add_argument("--events-routes", default="down,trouble,critical;down,critical,trouble",
                    help="EVENT-BASED mode: routes, run one after the other")
    ap.add_argument("--out-dir", default=REPORT_DIR)
    args = ap.parse_args()

    global STAGE2_RESULT
    events_mode = bool(args.events_monitor)
    if events_mode:
        if not args.events_profile:
            print("--events-monitor needs --events-profile", file=sys.stderr)
            sys.exit(2)
        STAGE2_RESULT = "stage2c_result.json"

    started_dt = datetime.now()
    started = started_dt.strftime("%Y-%m-%d %H:%M:%S")
    stamp = started_dt.strftime("%Y%m%d_%H%M%S")
    grid = os.environ.get("S247_GRID_URL", "(S247_GRID_URL not set)")

    section("SITE24X7 ITSM END-TO-END SUITE — STAGE 5")
    log(f"  started : {started}")
    log(f"  grid    : {grid}")
    log(f"  plan    : "
        + ("report only"
           if args.report_only else
           ("stage3 + stage4" if args.skip_cycle else "stage2b + stage3 + stage4")))
    if grid.startswith("("):
        log("\n  [BLOCKER] S247_GRID_URL is not set.")
        log("            Start the suite through itsm.py, which sets it:")
        log("              python3 itsm.py --grid <grid> --account <account>")
        sys.exit(2)

    stages = []

    # ---- stage 0 : pre-flight trigger test ------------------------------
    # MANDATORY: fire the trigger test for every integration BEFORE we put
    # any monitor into a DOWN/TROUBLE cycle.  A misconfigured integration
    # (wrong API key, expired OAuth, bad instance URL) must be caught here,
    # not reported as a DEFECT after the lifecycle completes.
    #
    # Trigger test API:
    #   PUT /api/integration/thirdparty_service/trigger_test/{service_id}
    # Creates a "[Site24x7 Test Alert] Zylker Monitor is DOWN" ticket in
    # each destination tool (confirmed from the UI screenshots and the
    # Alert Logs).  The lifecycle is BLOCKED for any integration that fails.
    trigger_test_data = None
    trigger_blocked_integrations = set()  # names that failed pre-flight

    if not args.report_only and not args.dry_run and not getattr(args, "skip_trigger_test", False):
        section("STAGE 0 — PRE-FLIGHT TRIGGER TEST (mandatory before lifecycle)")
        log("  Firing 'Trigger Test Alert' for every integration to confirm")
        log("  they are correctly configured BEFORE touching any monitor.")
        log("  A FAIL here means misconfiguration — not a product bug.")

        # Locate THIS account's integrations file -- and only this account's.
        # itsm.py captures it into accounts/<account>/integrations.json and
        # tells us the exact path. We used to fall back to a fixed list of
        # OTHER accounts' files, which could silently trigger-test the wrong
        # account's integrations. Never again: this account or nothing.
        _integ_file = (os.environ.get("S247_INTEGRATIONS_FILE")
                       or os.path.abspath(INTEGRATIONS_FILE))
        if not os.path.isfile(_integ_file):
            _integ_file = None

        if _integ_file:
            log(f"  integrations file: {_integ_file}")
            argv_s0 = [sys.executable, script("stage0_trigger_test.py"),
                       "--integrations-file", _integ_file]
            if args.no_alert_logs if hasattr(args, "no_alert_logs") else False:
                argv_s0.append("--no-alert-logs")
            # SCOPE GATE for the pre-flight trigger test: fire ONLY for the
            # integrations this suite is responsible for. A new integration
            # someone adds to the account is never trigger-tested unless it
            # is listed in scope.json. Resolve scope patterns against the
            # live integrations file so wildcards and exact names both work.
            _scope = load_scope()
            if _scope is not None:
                _data = load_json(_integ_file) or {}
                _scoped_names = [
                    str(i.get("name"))
                    for i in (_data.get("integrations") or [])
                    if i.get("name") and in_scope(i.get("name"), _scope)]
                if _scoped_names:
                    argv_s0 += ["--names", ",".join(_scoped_names)]
                    log(f"  [SCOPE] trigger test limited to "
                        f"{len(_scoped_names)} in-scope integration(s).")
            s0_result = run_stage(
                "STAGE 0 — PRE-FLIGHT TRIGGER TEST", argv_s0, args.dry_run)
            stages.append(s0_result)

            # Load the results written by stage0
            #
            # ONLY a genuine FAIL blocks the lifecycle. A SKIP means the
            # harness could not verify the trigger test (OAuth 'admin' scope
            # or session cookie not available) — that is OUR access gap, not a
            # misconfigured integration, so it must NEVER block the lifecycle
            # nor bury a real lifecycle PASS.
            trigger_skipped_integrations = set()
            trigger_test_data = load_json(STAGE0_RESULT)
            if trigger_test_data:
                for r in (trigger_test_data.get("results") or []):
                    fv = r.get("final_verdict")
                    if fv == "FAIL":
                        trigger_blocked_integrations.add(r.get("name", ""))
                    elif fv == "SKIP":
                        trigger_skipped_integrations.add(r.get("name", ""))

            if trigger_skipped_integrations:
                log(f"\n  ⚠️  {len(trigger_skipped_integrations)} integration(s) "
                    f"could NOT be pre-flight verified from the harness "
                    f"(OAuth scope / session cookie gap):")
                for n in sorted(trigger_skipped_integrations):
                    log(f"      ⚠️  {n}")
                log("  This is NOT a failure — the lifecycle will run and each")
                log("  integration is judged on its real alert-log + tool "
                    "evidence.")

            # Report which integrations are blocked
            if trigger_blocked_integrations:
                log(f"\n  ⚠️  {len(trigger_blocked_integrations)} integration(s) "
                    f"FAILED the pre-flight trigger test:")
                for n in sorted(trigger_blocked_integrations):
                    log(f"      ❌  {n}")
                log("\n  These integrations will appear as BLOCKED in the "
                    "report with verdict")
                log("  'TRIGGER TEST FAILED — integration misconfigured'.")
                log("  The alert lifecycle will still run for the PASSING "
                    "integrations.")
            else:
                log("\n  ✅ All integrations passed the pre-flight trigger test.")
                log("  Proceeding to the alert lifecycle.")
        else:
            _acct = os.environ.get("S247_ACCOUNT") or "(unknown account)"
            _expected = (os.environ.get("S247_INTEGRATIONS_FILE")
                         or os.path.abspath(INTEGRATIONS_FILE))
            log("")
            log("  " + "!" * 66)
            log(f"  [!! ] STAGE 0 NOT RUN — no integration list for account "
                f"'{_acct}'.")
            log(f"        Expected: {_expected}")
            log("        Integrations were NOT pre-flight checked this run.")
            log("        Other accounts' lists are deliberately NOT used.")
            log("        Capture this account's list, then re-run:")
            log(f"          {relogin_cmd('--integrations')}")
            log("  " + "!" * 66)
            stages.append({"label": "STAGE 0 — PRE-FLIGHT TRIGGER TEST",
                           "cmd": [], "returncode": None, "skipped": True,
                           "error": f"integrations.json missing for account "
                                    f"'{_acct}' ({_expected})"})
    elif args.report_only or (
            getattr(args, "skip_trigger_test", False)
            and (file_age_minutes(STAGE0_RESULT) or 1e9) < 90):
        # For report-only -- and for the event-based half of itsm.py --full,
        # which skips the trigger test it ran minutes earlier in the same run
        # -- use that trigger test result. Without this, an integration whose
        # trigger test FAILED was BLOCKED in one half and DEFECT in the other.
        # Same rule: only a genuine FAIL blocks; a SKIP (harness auth gap)
        # never blocks and never buries a real lifecycle PASS.
        trigger_test_data = load_json(STAGE0_RESULT)
        if trigger_test_data:
            for r in (trigger_test_data.get("results") or []):
                if r.get("final_verdict") == "FAIL":
                    trigger_blocked_integrations.add(r.get("name", ""))

    # ---- stage 2b (keyword cycle) or 2c (event-based, response time) ----
    if events_mode and not args.report_only and not args.skip_cycle:
        argv = [sys.executable, script("stage2c_events.py"),
                "--monitor-id", str(args.events_monitor),
                "--profile-id", str(args.events_profile),
                "--routes", args.events_routes]
        if args.dry_run:
            argv += ["--dry-run"]
        stages.append(run_stage("STAGE 2C — EVENT-BASED ALERT CYCLE "
                                "(response time)", argv, args.dry_run))
    elif not args.report_only and not args.skip_cycle:
        argv = [sys.executable, script("stage2b_cycle.py"), "--yes"]
        if args.monitor_ids:
            argv += ["--monitor-ids", args.monitor_ids]
        elif args.monitor_id:
            argv += ["--monitor-id", args.monitor_id]
        # forward the stage2b-specific flags rather than swallowing them
        if args.server_wait is not None:
            argv += ["--server-wait", str(args.server_wait)]
        if args.server_poll is not None:
            argv += ["--server-poll", str(args.server_poll)]
        if args.routes:
            argv += ["--routes", args.routes]
        if args.dry_run:
            argv += ["--dry-run"]
        stages.append(run_stage("STAGE 2B — DRIVE A REAL ALERT CYCLE",
                                argv, args.dry_run))
    else:
        log("\n  [skip] stage 2b — reusing the previous alert cycle")

    cycle = load_json(STAGE2_RESULT)

    # Flag a bad cycle at its source, not three stages later.
    if cycle and not args.report_only and not args.skip_cycle:
        cv = str(cycle.get("verdict", ""))
        if cv != "PASS":
            section(f"WARNING — ALERT CYCLE VERDICT: {cv}")
            phases = cycle.get("phases", {})
            if not (phases.get("B_force_problem") or {}).get("ok", True):
                log("  Phase B never reached a problem state, so NO alert")
                log("  fired and NO ticket was created. Whatever stages 3 and")
                log("  4 find next will be left over from an earlier run.")
                log("")
                log("  The keyword used was: "
                    f"{cycle.get('derived_keyword')!r}")
                log("  If that text is not in the page body Site24x7 actually")
                log("  fetches, the monitor can never go down. Check with:")
                log(f"    curl -s <monitor url> | grep -c -i "
                    f"{cycle.get('derived_keyword')!r}")
            if cv == "FAIL_UNSAFE":
                log("  !! The monitor may NOT be restored. Check it by hand.")

    # If the cycle never drove ANY monitor into a problem state, no alert
    # fired and no ticket can exist. Searching the tools and the Alert Logs
    # would take ~15 minutes and then wrongly blame a "dead session cookie".
    # Stop here and report the REAL reason instead.
    cycle_block_reason = None
    # Event-based verification always runs with --skip-cycle (itsm.py ran the
    # cycle minutes earlier in parallel), so it must apply this check too.
    # 11 Nov (#93): without it a cycle that never started was searched for
    # 15 min and blamed on "dead session cookie / wrong account".
    if cycle and not args.report_only and (not args.skip_cycle or events_mode):
        cycle_block_reason = cycle_not_driven_reason(cycle)
        if cycle_block_reason:
            section("ALERT CYCLE NEVER STARTED — NOTHING TO VERIFY")
            for line in cycle_block_reason.split(". "):
                if line.strip():
                    log(f"  {line.strip().rstrip('.')}.")
            log("")
            log("  Stages 3 and 4 are SKIPPED: no alert fired, so there are")
            log("  no tickets to look for. The report will say exactly this.")

    # Which monitors to verify -- read back from stage2b, never hard-coded.
    monitors = []
    if args.monitor_ids:
        monitors = [{"monitor_id": m.strip(), "name": None}
                    for m in args.monitor_ids.split(",") if m.strip()]
    elif args.monitor_id:
        monitors = [{"monitor_id": str(args.monitor_id), "name": None}]
    elif cycle:
        for m in (cycle.get("monitors") or []):
            mid = m.get("monitor_id") or m.get("resource_id") or m.get("id")
            if mid:
                monitors.append({"monitor_id": str(mid),
                                 "name": m.get("name") or m.get("display_name"),
                                 "route": m.get("route"),
                                 "type": m.get("type") or "",
                                 # event-based: one entry per route, each
                                 # verified in its own window
                                 "key": m.get("key"),
                                 "search_name": m.get("search_name"),
                                 "since": m.get("since"),
                                 "until": m.get("until"),
                                 "not_driven": m.get("not_driven"),
                                 "reason": m.get("reason")})
        if not monitors:                       # older single-monitor result
            mon = cycle.get("monitor")
            if isinstance(mon, dict):
                mid = (mon.get("monitor_id") or mon.get("resource_id")
                       or mon.get("id"))
                if mid:
                    monitors.append({"monitor_id": str(mid),
                                     "name": mon.get("name")
                                     or mon.get("display_name")})
            elif isinstance(mon, str):
                monitors.append({"monitor_id": mon, "name": None})

    if not monitors and not args.report_only:
        log(f"\n  [BLOCKER] no monitor ids. {STAGE2_RESULT} recorded none and")
        log("            --monitor-id was not given. Pass one explicitly:")
        log("              python3 run_all.py --monitor-id <id>")
        sys.exit(2)

    if monitors:
        log("\n  Monitors to verify:")
        for m in monitors:
            route = " -> ".join(["UP"] + [r.upper() for r in (m.get("route") or [])]
                                + ["UP"]) if m.get("route") else "(route unknown)"
            log(f"    {m['monitor_id']}  {m.get('name') or ''}   {route}")

    # ---- the exact cycle window -----------------------------------------
    cycle_since = (cycle or {}).get("cycle_started_at")
    cycle_until = (cycle or {}).get("cycle_ended_at")
    if cycle_since and not args.wide_window:
        # a small margin each side: delivery to the ITSM tool lags the
        # state change by seconds, and clocks drift
        try:
            pad = timedelta(minutes=args.window_pad)
            # An Alert Log row is written only AFTER the ticket has been
            # created in the destination tool, so its timestamp already
            # carries the 30-120s creation lag. The window must therefore
            # extend PAST the end of the cycle by at least that lag, or the
            # rows for the final recovery fall outside it and the run looks
            # like nothing happened.
            tail = pad + timedelta(seconds=max(args.settle, 120))
            cycle_since = (datetime.strptime(cycle_since, "%Y-%m-%d %H:%M:%S")
                           - pad).strftime("%Y-%m-%d %H:%M:%S")
            if cycle_until:
                cycle_until = (datetime.strptime(cycle_until,
                                                 "%Y-%m-%d %H:%M:%S")
                               + tail).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
        section("VERIFICATION WINDOW")
        log(f"  EXACT window: {cycle_since}  ->  {cycle_until or 'now'}")
        log(f"  Start: cycle start minus {args.window_pad} min.")
        log(f"  End:   cycle end PLUS {args.window_pad} min plus the "
            f"{max(args.settle, 120)}s ticket-creation lag —")
        log(f"         an Alert Log row is only written once the ticket has")
        log(f"         actually been created in the tool, so those rows")
        log(f"         arrive AFTER the alert itself.")
        log("  Only alerts raised by THIS cycle are counted. A ticket from")
        log("  an earlier run cannot be mistaken for proof of this one.")
    elif args.wide_window:
        section("VERIFICATION WINDOW")
        log(f"  WIDE window: last {args.hours}h (--wide-window given).")
        log("  [WARN] this can sweep in tickets from EARLIER runs.")
    else:
        section("VERIFICATION WINDOW")
        log(f"  rolling window: last {args.hours}h")
        log("  [note] no cycle timestamps recorded (old stage2b result, or")
        log("         --skip-cycle with a result predating this feature).")

    # ---- let delivery settle --------------------------------------------
    # Ticket creation lags the alert by 30-120 seconds. Verifying the
    # instant the cycle ends finds nothing and reports a false failure.
    if (not args.report_only and not args.dry_run and not args.skip_cycle
            and args.settle > 0 and not cycle_block_reason):
        section("WAITING FOR TICKET DELIVERY TO SETTLE")
        log(f"  Ticket creation lags the alert by roughly 30-120s in these")
        log(f"  tools. Waiting {args.settle}s before verifying, so a slow")
        log(f"  delivery is not reported as a missing ticket.")
        for left in range(args.settle, 0, -15):
            time.sleep(min(15, left))
            log(f"    {left - min(15, left)}s remaining")
        log("  done waiting.")

    # ---- STEP 1: the monitor's OWN record of when it changed -------------
    # Captured AFTER the cycle so it covers the transitions that just
    # happened. This is the anchor: a ticket only counts as evidence if it
    # was created just after a real state change. Three cycles can run in
    # two hours, and each leaves perfectly real ticket ids in the log.
    LOGREPORT_JS = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "s247_logreport.js")

    if (not args.report_only and not args.dry_run
            and not args.no_logreport and monitors
            and not cycle_block_reason):
        if os.path.isfile(LOGREPORT_JS):
            section("STEP 1 — LOG REPORT: WHEN DID EACH MONITOR CHANGE?")
            env2 = dict(os.environ)
            env2["S247_LOGREPORT_DIR"] = os.getcwd()
            env2.pop("S247_LOGREPORT_FILE", None)
            ids = [m["monitor_id"] for m in monitors]
            try:
                r = subprocess.run(["node", LOGREPORT_JS] + ids, env=env2,
                                   timeout=900)
                if r.returncode != 0:
                    log("\n  [WARN] the Log Report capture failed. Tickets")
                    log("         cannot be anchored to real state changes,")
                    log("         and the report will say so.")
            except Exception as exc:  # noqa: BLE001
                log(f"\n  [WARN] could not run the Log Report capture: {exc}")
        else:
            log(f"\n  [WARN] {LOGREPORT_JS} not found — tickets will not be")
            log("         anchored to state changes.")

    # ==== ITSM-FIRST VERIFICATION ========================================
    # THE ARCHITECTURE CHANGE: go to each ITSM tool FIRST and ask what
    # tickets were created in the cycle window. Alert Logs are the receipt,
    # not the starting point. A ticket in the tool is real-time evidence;
    # an alert log row is a historical receipt that can contain entries
    # from runs a week ago.
    itsm_first_results = {}
    # Why the ITSM-first table may be empty -- shown in the report instead
    # of the old unexplained "did not run for this report".
    itsm_first_note = None
    if cycle_block_reason:
        itsm_first_note = ("Skipped: the alert cycle never put a monitor "
                           "into DOWN or TROUBLE, so there were no tickets "
                           "to search for.")
    elif args.report_only:
        itsm_first_note = "Skipped: --report-only re-uses earlier results."
    if (not args.report_only and not args.dry_run and monitors
            and not cycle_block_reason):
        section("ITSM-FIRST — SEARCHING EACH TOOL DIRECTLY")
        log("  Going to each ITSM tool and asking: what tickets were")
        log("  created in the last few minutes for these monitors?")
        log("  This is the PRIMARY evidence. Alert Logs follow as a")
        log("  cross-check.")

        for mon in monitors:
            mid = mon["monitor_id"]
            label = mon.get("name") or mid
            # Use THIS MONITOR'S actual name, not a static default.
            # "Do Not Delete" finds nothing when the monitor is called
            # "New Monitor".
            # the REAL monitor name: an event-based route label such as
            # "Website - RT [CRITICAL → TROUBLE → UP]" is in no ticket
            search_text = (mon.get("search_name") or mon.get("name")
                           or args.monitor_text)

            argv = [sys.executable, script("stage4_tickets.py"), "search",
                    "--monitor-text", search_text]
            if cycle_since and not args.wide_window:
                argv += ["--since", cycle_since]
                if cycle_until:
                    argv += ["--until", cycle_until]
            else:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                two_h = (datetime.now() - timedelta(hours=2)).strftime(
                    "%Y-%m-%d %H:%M:%S")
                argv += ["--since", two_h, "--until", now_str]
            anchor_file = f"logreport_{mid}.json"
            if os.path.isfile(anchor_file):
                argv += ["--logreport", anchor_file]
            itsm_file = "itsm_first_results.json"
            before = (os.path.getmtime(itsm_file)
                      if os.path.isfile(itsm_file) else None)
            st_itsm = run_stage(
                f"ITSM-FIRST — {label}", argv, args.dry_run)
            stages.append(st_itsm)

            after = (os.path.getmtime(itsm_file)
                     if os.path.isfile(itsm_file) else None)
            # Only use the file if THIS search wrote it. An unchanged file
            # belongs to an earlier run and must never be shown as today's
            # evidence.
            if after is not None and after != before:
                itsm_first_results[mid] = load_json(itsm_file)
            else:
                log(f"  [!! ] ITSM-first search for {label} wrote no new "
                    f"results (exit {st_itsm.get('returncode')}). Nothing "
                    f"from an older run is reused.")
                itsm_first_note = (f"The ITSM-first search did not produce "
                                   f"results (exit "
                                   f"{st_itsm.get('returncode')}). See the "
                                   f"ITSM-FIRST section of the console log.")


    # ---- session cookie liveness, BEFORE any verification ---------------
    # Stage 3 reads Alert Logs with a browser session cookie. A dead cookie
    # returns zero rows, which is indistinguishable from "nothing happened"
    # unless we check first. Reporting an auth failure as an empty result is
    # how a perfectly good run gets written up as untested.
    if not args.report_only and not args.dry_run and not cycle_block_reason:
        section("SESSION COOKIE — IS IT STILL ALIVE?")
        probe = subprocess.run(
            [sys.executable, script("stage3_verify.py"), "probe"],
            capture_output=True, text=True)
        out = (probe.stdout or "") + (probe.stderr or "")
        # Use the EXIT CODE, not a substring search. Searching the output
        # for "401"/"403" was a false-positive machine: the probe prints
        # timestamps and field lists, so those digits appear by chance and
        # a perfectly good session gets declared dead.
        dead = probe.returncode != 0
        if not dead and "endpoint works" not in out.lower():
            # exit 0 but no success marker -- trust the exit code, say so
            log("  [note] probe exited 0 without its usual success line; "
                "continuing")
        if dead:
            log("  [BLOCKER] the Alert Logs session cookie is DEAD.")
            log("")
            log("            Every verification would come back empty, and")
            log("            the report would claim your monitors produced no")
            log("            alerts. They probably did — we just cannot read")
            log("            them. NO REPORT WAS WRITTEN.")
            log("")
            log("            Usual causes: you logged out of Site24x7, the")
            log("            cookie aged out (a few hours), or the cookie")
            log("            belongs to a DIFFERENT account.")
            log("")
            log("            Refresh it, then re-run WITHOUT repeating the")
            log("            cycle:")
            log(f"              {relogin_cmd('--login-only')}")
            log(f"              {relogin_cmd('--skip-cycle')}")
            log("")
            log("            The alert cycle you already ran still counts —")
            log("            --skip-cycle reuses it instead of driving the")
            log("            monitors again.")
            log("")
            log("  probe said: " + out.strip()[:300])
            sys.exit(2)
        ok_line = out.strip().splitlines()[-1] if out.strip() else "reachable"
        log(f"  [OK ] Alert Logs readable — {ok_line[:120]}")

    # ---- stage 3 + stage 4, ONCE PER MONITOR ----------------------------
    # stage3 and stage4 each handle a single monitor and write to a fixed
    # filename, so they are run per monitor and their output snapshotted
    # immediately. Nothing about them had to change.
    per_monitor = []
    window_note = None
    # Monitors stage2b left out because Site24x7 is not polling them. One
    # clear row each, instead of 10-minute waits and "no rows" noise.
    for np_ in ((cycle or {}).get("not_polling") or []):
        per_monitor.append({
            "monitor_id": str(np_.get("monitor_id")),
            "name": np_.get("name"), "monitor_type": "URL", "blocked": True,
            "headline": "Monitor is NOT being polled by Site24x7 — test "
                        "setup issue",
            "reason": (f"Last polled {np_.get('last_polled_time')} "
                       f"({np_.get('age_minutes')} min ago) although it "
                       f"checks every {np_.get('check_frequency')} min, and "
                       f"Poll Now did not refresh it, so it was left out of "
                       f"the cycle. Suspend + Activate it in Site24x7, or "
                       f"replace it with a new monitor."),
        })
    for mon in monitors:
        mid = mon["monitor_id"]
        name = mon.get("name") or mid
        mon_type = mon.get("type") or ""
        label = f"{name} ({mid})"
        # Event-based runs verify each ROUTE of the same monitor in its own
        # window, with its own snapshot files; keyword runs use the cycle's.
        skey = str(mon.get("key") or mid).replace(":", "_")
        m_since = mon.get("since") or cycle_since
        m_until = mon.get("until") or cycle_until

        s3_before = os.path.getmtime(STAGE3_RESULT) \
            if os.path.isfile(STAGE3_RESULT) else None

        if mon.get("not_driven") and not cycle_block_reason:
            # this monitor (route) never ran; the others may have
            per_monitor.append({"monitor_id": mid, "name": name,
                                "monitor_type": mon_type,
                                "blocked": True,
                                "headline": "Alert cycle never started — "
                                            "monitor was not driven DOWN, "
                                            "TROUBLE or CRITICAL",
                                "reason": mon.get("reason") or "route never ran"})
            continue
        if cycle_block_reason:
            per_monitor.append({"monitor_id": mid, "name": name,
                                "monitor_type": mon_type,
                                "blocked": True,
                                "headline": "Alert cycle never started — "
                                            "monitor was not driven into "
                                            "a problem state",
                                "reason": cycle_block_reason})
            continue

        if not args.report_only:
            argv = [sys.executable, script("stage3_verify.py"), "verify",
                    "--monitor-id", str(mid), "--hours", str(args.hours)]
            # Scope verification to EXACTLY when the cycle ran. Anything
            # wider risks crediting an older run's ticket to this one.
            if m_since and not args.wide_window:
                argv += ["--since", m_since]
                if m_until:
                    argv += ["--until", m_until]
            st3 = run_stage(f"STAGE 3 — ALERT LOGS — {label}", argv,
                            args.dry_run)
            stages.append(st3)

            # A non-zero exit means stage 3 FAILED, not that the window was
            # empty. Reporting an access failure as "no alerts" is how a
            # good run gets written up as untested.
            # stage3 exit codes: 0 = all good, 1 = ran fine but some
            # integrations FAILED (a real result we must keep), 2+ = it
            # could not read the logs at all. Only 2+ is an access failure.
            rc3 = st3.get("returncode")

            # An access failure here usually means the cookie died while we
            # were running -- most often because the colleague sharing this
            # account logged out. Re-authenticate and try once more before
            # writing the run off.
            # A narrow exact window can be rejected by the applog endpoint
            # (HTTP 400). That is a REQUEST problem, not a session problem,
            # and it must not cost you the whole report. Retry once with the
            # rolling window and say plainly that a wider window was used.
            # stage3 now fetches a WIDE window and filters locally, so a
            # narrow-window 400 can no longer happen. If it still fails, it
            # is a genuine problem -- but keep the fallback so a run is
            # never lost to it.
            if (not args.dry_run and rc3 is not None and rc3 >= 2
                    and m_since and not args.wide_window):
                log(f"\n  [!! ] the exact-window request failed (exit {rc3}).")
                log("        Retrying with the rolling window so you still")
                log("        get a report. Results may include rows from")
                log("        just outside this cycle — the report will say so.")
                argv_wide = [a for a in argv]
                for flag in ("--since", "--until"):
                    if flag in argv_wide:
                        i = argv_wide.index(flag)
                        del argv_wide[i:i + 2]
                st3 = run_stage(
                    f"STAGE 3 — ALERT LOGS — {label} (wider window)",
                    argv_wide, args.dry_run)
                stages.append(st3)
                rc3 = st3.get("returncode")
                if rc3 == 0 or rc3 == 1:
                    window_note = ("the exact cycle window was REJECTED by "
                                   "the endpoint, so a rolling window was "
                                   "used for this monitor")
                    log(f"  [OK ] recovered using the rolling window.")

            if (not args.dry_run and rc3 is not None and rc3 >= 2
                    and not args.no_relogin):
                log(f"\n  [!! ] stage 3 could not read Alert Logs "
                    f"(exit {rc3}).")
                log("        Most likely the session was ended by someone "
                    "else.")
                if reload_session():
                    st3 = run_stage(f"STAGE 3 — ALERT LOGS — {label} (retry)",
                                    argv, args.dry_run)
                    stages.append(st3)
                    rc3 = st3.get("returncode")

            if not args.dry_run and rc3 is not None and rc3 >= 2:
                log(f"\n  [BLOCKED] stage 3 could not read Alert Logs for "
                    f"{label} (exit {rc3}).")
                log("            This is an ACCESS failure, not an empty "
                    "result.")
                log("            A 400/401/403 here means the Alert Logs "
                    "session cookie is dead.")
                log(f"            Refresh it:  {relogin_cmd('--login-only')}")
                log(f"            Then re-run: {relogin_cmd('--skip-cycle')}")
                per_monitor.append({"monitor_id": mid, "name": name,
                                    "monitor_type": mon_type,
                                    "blocked": True,
                                    "reason": f"stage 3 failed with exit "
                                              f"{rc3} — "
                                              f"Alert Logs could not be read "
                                              f"(dead session cookie). This "
                                              f"monitor was NOT tested; it "
                                              f"says nothing about whether "
                                              f"alerts fired"})
                continue

            s3_after = os.path.getmtime(STAGE3_RESULT) \
                if os.path.isfile(STAGE3_RESULT) else None
            if not args.dry_run and s3_after == s3_before:
                log(f"\n  [BLOCKED] stage 3 wrote no new results for {label}.")
                log(f"            No alert log rows matched this monitor in "
                    f"the last {args.hours}h, so it is UNTESTED in this run.")
                per_monitor.append({"monitor_id": mid, "name": name,
                                    "monitor_type": mon_type,
                                    "blocked": True,
                                    "reason": f"stage 3 returned no rows for "
                                              f"this monitor in the "
                                              f"{args.hours}h window. Either "
                                              f"the cycle produced no alerts, "
                                              f"or Alert Logs could not be "
                                              f"read (dead session cookie / "
                                              f"wrong account)"})
                continue

        # For a live run, ticket_verification.json was JUST written by stage3
        # for THIS monitor. Read it directly — do NOT read the snapshot first,
        # because the snapshot may be from a previous run (e.g. Sep 17).
        # HOWEVER: ticket_verification.json is overwritten by EACH monitor's
        # stage3 run sequentially, so after all monitors have run it only
        # contains the LAST monitor's data. The snapshot is therefore written
        # immediately after each stage3 run (below) so that:
        #   monitor A runs -> fresh data read from ticket_verification.json
        #                  -> immediately snapshotted to stage3_<A>.json
        #   monitor B runs -> fresh data read from ticket_verification.json
        #                  -> immediately snapshotted to stage3_<B>.json
        # For --report-only, the per-monitor snapshots are the only source
        # (no fresh stage3 ran), but we also validate the snapshot timestamp
        # against the stage2b cycle window so that a stale snapshot triggers
        # a clear warning rather than silently producing old ticket IDs.
        if args.report_only:
            s3 = load_json(f"stage3_{skey}.json") or load_json(STAGE3_RESULT)
            # Warn loudly if the snapshot is from a different cycle
            if s3 and cycle:
                snap_window = s3.get("window_since") or s3.get("at", "")
                cycle_start = (cycle or {}).get("cycle_started_at", "")
                if snap_window and cycle_start:
                    snap_date = snap_window[:10]
                    cycle_date = cycle_start[:10]
                    if snap_date != cycle_date:
                        log(f"\n  [WARN] stage3 snapshot for {mid} is from "
                            f"{snap_date} but the cycle ran on {cycle_date}.")
                        log(f"         The report will show tickets from "
                            f"{snap_date}. Re-run a live cycle to get "
                            f"today's data.")
        else:
            # Live run: read ticket_verification.json first (freshly written
            # by stage3 for this specific monitor), fall back to snapshot only
            # if that file is missing (shouldn't happen in a normal run).
            fresh = load_json(STAGE3_RESULT)
            # Validate that the fresh file is actually for THIS monitor.
            # If stage3 somehow failed silently and left the previous
            # monitor's data in place, the ids would be wrong.
            fresh_mid = str((fresh or {}).get("monitor_id") or "")
            if fresh and fresh_mid == str(mid):
                s3 = fresh
                log(f"  [s3 ] read fresh ticket_verification.json for {mid}")
            else:
                # Fresh file is for a different monitor — fall back to snapshot
                s3 = load_json(f"stage3_{skey}.json")
                if s3:
                    log(f"  [s3 ] ticket_verification.json was for monitor "
                        f"{fresh_mid!r}, not {mid!r}. Using snapshot instead.")
                else:
                    log(f"  [s3 ] no data found for {mid} in either "
                        f"ticket_verification.json or stage3_{mid}.json")
        if s3 is None:
            per_monitor.append({"monitor_id": mid, "name": name,
                                "monitor_type": mon_type,
                                "blocked": True,
                                "reason": f"{STAGE3_RESULT} missing"})
            continue

        s4 = None
        if not args.report_only and not args.skip_tools:
            # FIX: the tool-side text search must look for THIS monitor. It
            # used args.monitor_text (default "Do Not Delete"), so it found
            # nothing and reported "OK all resolved".
            argv = [sys.executable, script("stage4_tickets.py"), "verify",
                    "--monitor-text", mon.get("search_name") or mon.get("name")
                    or args.monitor_text]
            if m_since and not args.wide_window:
                argv += ["--since", m_since]
                if m_until:
                    argv += ["--until", m_until]
            # the anchor: this monitor's own status changes
            anchor_file = f"logreport_{mid}.json"
            if os.path.isfile(anchor_file):
                argv += ["--logreport", anchor_file]
            else:
                log(f"  [note] no {anchor_file} — tickets for {label} "
                    f"cannot be anchored to real status changes")
            stages.append(run_stage(
                f"STAGE 4 — INSIDE EACH ITSM TOOL — {label}",
                argv, args.dry_run))
        # Same principle as s3: for a live run always read the fresh output
        # from stage4; only use the per-monitor snapshot for --report-only.
        if args.report_only:
            s4 = load_json(f"stage4_{skey}.json") or load_json(STAGE4_RESULT)
        else:
            s4 = load_json(STAGE4_RESULT) or load_json(f"stage4_{skey}.json")

        # snapshot so the next monitor's run cannot overwrite this one.
        # IMPORTANT: only snapshot s3 if it actually belongs to THIS monitor.
        # On a live run, ticket_verification.json is overwritten by EACH
        # monitor's stage3 call. If we snapshot it blindly, the 2nd monitor's
        # snapshot gets the 2nd monitor's data, but the 1st monitor's snapshot
        # already captured the correct data for monitor 1. The guard below
        # ensures a stale snapshot from a previous run (different monitor_id
        # or old timestamp) never replaces a fresh one from this run.
        snap3 = f"stage3_{skey}.json"
        snap4 = f"stage4_{skey}.json"
        if not args.dry_run:
            try:
                # Only write the snapshot when the data is genuinely for this
                # monitor (monitor_id matches) OR when there is no existing
                # snapshot yet. This prevents a Sep-17 ticket_verification.json
                # from overwriting a fresh Sep-28 snapshot.
                s3_mid = str((s3 or {}).get("monitor_id") or "")
                snap_exists = os.path.isfile(snap3)
                snap_age = file_age_minutes(snap3) if snap_exists else None
                # Write if: data is for this monitor, OR no snapshot yet, OR
                # the data is fresher than the snapshot (within this run).
                should_write_s3 = (
                    not snap_exists
                    or s3_mid == str(mid)
                    or (snap_age is not None and snap_age > 30)
                )
                if should_write_s3:
                    with open(snap3, "w", encoding="utf-8") as fh:
                        json.dump(s3, fh, indent=2)
                    log(f"  [snap] wrote {snap3}"
                        + (" (monitor_id matched)" if s3_mid == str(mid)
                           else " (no existing snapshot)" if not snap_exists
                           else " (stale snapshot replaced)"))
                else:
                    log(f"  [snap] SKIPPED {snap3} — data monitor_id "
                        f"({s3_mid!r}) != {mid!r} and snapshot is fresh "
                        f"({snap_age:.0f} min old). Keeping existing snapshot.")
                if s4:
                    with open(snap4, "w", encoding="utf-8") as fh:
                        json.dump(s4, fh, indent=2)
            except Exception as exc:  # noqa: BLE001
                log(f"  [WARN] could not snapshot results for {mid}: {exc}")

        # iTOC360 returns no ticket id to Site24x7, so its alerts are read
        # inside iTOC360 itself -- only when this monitor alerted it.
        itoc = None
        itoc_names = {str(r.get("name")) for r in (load_integration_records()
                                                   or [])
                      if app_label(r) == ITOC_APP}
        if itoc_names and any(str(r.get("integration")) in itoc_names
                              for r in ((s3 or {}).get("results") or [])):
            section(f"iTOC360 — READ INSIDE THE TOOL — {label}")
            itoc = read_itoc360(mid, m_since, m_until, key=skey,
                                fresh=not args.report_only and not args.dry_run)
        per_monitor.append({"monitor_id": mid, "name": name,
                            "monitor_type": mon_type,
                            "blocked": False, "stage3": s3, "stage4": s4,
                            "itoc360": itoc, "key": mon.get("key")})

    if args.dry_run:
        section("DRY RUN COMPLETE")
        log("  Nothing ran, nothing changed, no report written.")
        return

    # ---- freshness guard: never report stale files as this run's result --
    section("INPUT FILES")
    stale = []
    for path in ([STAGE3_RESULT, STAGE4_RESULT]
                 + [f"stage3_{m['monitor_id']}.json" for m in monitors]
                 + [f"stage4_{m['monitor_id']}.json" for m in monitors]):
        if not os.path.isfile(path) and path.startswith("stage"):
            continue
        age = file_age_minutes(path)
        if age is None:
            log(f"  [MISSING] {path}")
            stale.append(path)
        else:
            tag = "fresh" if age < 60 else f"STALE ({age:.0f} min old)"
            log(f"  [{'OK ' if age < 60 else '!! '}] {path:<28} {tag}")
            if age >= 60 and not args.report_only:
                stale.append(path)

    known = load_known_issues()
    if not known:
        log("")
        log(f"  [NOTE] no {KNOWN_ISSUES} found (or it is empty), so NOTHING")
        log("         is suppressed. Already-triaged problems will be")
        log("         reported as fresh defects.")
    else:
        log(f"\n  [OK ] {KNOWN_ISSUES} loaded — {len(known)} triaged issue(s) "
            f"will report as KNOWN, not DEFECT")

    scope = load_scope()
    if scope is not None:
        in_scope_recs = [r for r in (load_integration_records() or [])
                         if in_scope(r.get("name"), scope)]
        log("")
        log(f"  [SCOPE] {SCOPE_FILE} loaded — the suite follows ONLY these "
            f"{len(scope.get('names') or [])} integration(s). Any other "
            f"integration in the account is ignored (not trigger-tested, "
            f"not ticket-checked, not reported), even if it raises its own "
            f"tickets:")
        for nm in sorted(scope.get("names") or []):
            log(f"      - {nm}")
    else:
        log("")
        log(f"  [SCOPE] no {SCOPE_FILE} found — reporting EVERY live "
            f"integration (unfiltered). Add {SCOPE_FILE} to restrict the "
            f"suite to only the integrations it is responsible for.")

    live_all = load_live_integrations()
    recs_all = load_integration_records()
    # Apply the scope filter to BOTH the live-name set and the full records,
    # so every downstream consumer (findings filter, the "configured in this
    # account" section, and the report's integration table) only ever sees
    # the integrations this suite is responsible for.
    if scope is not None:
        live = ({n for n in live_all if in_scope(n, scope)}
                if live_all is not None else None)
        recs = [r for r in (recs_all or []) if in_scope(r.get("name"), scope)]
    else:
        live, recs = live_all, recs_all
    section("THIRD-PARTY INTEGRATIONS CONFIGURED IN THIS ACCOUNT")
    if live is None:
        log(f"  [WARN] no {INTEGRATIONS_FILE} — cannot tell which")
        log("         integrations still exist. Alert Logs are history, so")
        log("         integrations you have DELETED may appear below as")
        log("         though they were live. Capture the list with:")
        log("           python3 itsm.py -a <account> --integrations")
    else:
        itsm_recs = [r for r in (recs or []) if is_itsm(r)]
        other = [r for r in (recs or []) if not is_itsm(r)]
        log(f"  {len(live)} integration(s) live in this account.")
        log("")
        log(f"  ITSM — ticket created AND read back inside the tool "
            f"({len(itsm_recs)}):")
        for r in sorted(itsm_recs, key=lambda x: str(x.get("name"))):
            log(f"      {str(r.get('name')):<32} "
                f"{app_label(r):<26} "
                f"{r.get('status') or ''}")
        log("")
        log(f"  OTHER — delivery checked in the Alert Logs only, no ticket "
            f"to read ({len(other)}):")
        for r in sorted(other, key=lambda x: str(x.get("name"))):
            log(f"      {str(r.get('name')):<32} "
                f"{app_label(r):<26} "
                f"{r.get('status') or ''}")
        inactive = [r for r in (recs or [])
                    if str(r.get("status") or "").lower().startswith("inact")]
        if inactive:
            log("")
            log(f"  [note] {len(inactive)} integration(s) are INACTIVE and "
                f"will receive")
            log("         nothing, so they produce no alert log rows. That is")
            log("         configuration, not a defect:")
            for r in inactive:
                log(f"      {r.get('name')}")

    findings = []
    blocked_monitors = []
    excluded = set()
    for pm in per_monitor:
        label = pm.get("name") or pm["monitor_id"]
        if pm.get("blocked"):
            blocked_monitors.append(pm)
            findings.append({
                "monitor": label, "monitor_id": pm["monitor_id"],
                "monitor_type": pm.get("monitor_type") or "",
                "integration": "(all integrations)", "bucket": BLOCKED,
                "headline": (pm.get("headline")
                             or f"Monitor not verified — {pm.get('reason')}"),
                "detail": ((pm.get("reason") + " ") if pm.get("headline")
                           else "") +
                          f"No verification ran for {label}. This monitor is "
                          f"UNTESTED in this run; it is not a pass and not a "
                          f"failure.",
                "site24x7_verdict": None, "tool_verdict": None, "tool": None,
                "created_ticket_ids": [], "closed_ticket_ids": [],
                "updated_ticket_ids": [], "matched_ticket_ids": [],
                "matched_on_up_ticket_ids": [], "alert_log_rows": 0,
                "failed_rows": 0, "tool_tickets": []})
            continue
        for f in build_findings(pm.get("stage3"), pm.get("stage4"), known,
                                  live_recs=recs,
                                  trigger_blocked=trigger_blocked_integrations,
                                  scope=scope,
                                  expected_states=expected_states_for(
                                      cycle, pm.get("key") or pm["monitor_id"]),
                                  itoc360=pm.get("itoc360")):
            # DELETED integrations: they appear in alert log history but
            # no longer exist in integrations.json. Do NOT silently drop
            # them — show them with a clear DELETED headline so the tester
            # knows exactly why it's there.
            if live is not None and f["integration"] not in live:
                st = integration_status(f["integration"], recs)
                if st == "deleted":
                    # Reclassify this finding as DELETED
                    f["headline"] = "⚠️  Integration was DELETED from this account"
                    f["detail"] = (
                        f"'{f['integration']}' no longer exists in the "
                        f"Site24x7 account. The data below is from the alert "
                        f"log rows captured BEFORE it was deleted — historical "
                        f"only, not a current result. To test this integration "
                        f"again, re-add it in Site24x7 and re-run the suite."
                    )
                    f["bucket"] = INCONCLUSIVE
                else:
                    # Truly unknown — skip (old behaviour)
                    excluded.add(f["integration"])
                    continue
            f["monitor"] = label
            f["monitor_id"] = pm["monitor_id"]
            f["monitor_type"] = pm.get("monitor_type") or ""
            findings.append(f)

    # MANDATORY: if server coverage was skipped, it must appear in the
    # report. Silence would let a website-only run read as full coverage.
    sc = (cycle or {}).get("server_coverage") or {}
    if sc.get("attempted") and sc.get("skipped"):
        detail = sc.get("reason") or ("Server monitors were unreachable.")
        seen = sc.get("monitors") or {}
        states = "; ".join(f"{v.get('name')}={v.get('status')}"
                           for v in seen.values())
        findings.append({
            "monitor": "server monitors", "monitor_id": "",
            "integration": "(server coverage)", "bucket": BLOCKED,
            "headline": "ALL SERVER MONITORS UNREACHABLE — coverage skipped",
            "detail": (f"{detail} They were given "
                       f"{sc.get('waited_seconds')}s to recover and at least "
                       f"{sc.get('min_required')} had to be UP or TROUBLE. "
                       f"Status at the end of that window: {states}. "
                       f"Only the website monitors were tested in this run."),
            "site24x7_verdict": "not run", "tool_verdict": "not run",
            "tool": None, "created_ticket_ids": [], "closed_ticket_ids": [],
            "updated_ticket_ids": [], "matched_ticket_ids": [],
            "matched_on_up_ticket_ids": [], "alert_log_rows": 0,
            "failed_rows": 0, "tool_tickets": []})

    if not findings:
        section("CANNOT BUILD REPORT — NO RESULTS AT ALL")
        log("  [BLOCKER] nothing was verified for any monitor, so no report")
        log("            was written. Check the stage 2b and stage 3 output")
        log(f"            above. Widen the window with --hours if the cycle")
        log("            ran a while ago.")
        sys.exit(2)

    if excluded:
        log("")
        log(f"  [EXCLUDED] {len(excluded)} name(s) appear in the Alert Logs "
            f"but are")
        log("             NOT configured in this account any more — almost")
        log("             certainly deleted. They are left out of the report")
        log("             rather than reported as live:")
        for n in sorted(excluded):
            log(f"      {n}")

    findings.sort(key=lambda f: ({DEFECT: 0, BLOCKED: 1, INCONCLUSIVE: 2,
                                  KNOWN: 3, PASS: 4}.get(f["bucket"], 9),
                                 str(f.get("monitor"))))

    counts = {}
    for x in findings:
        counts[x["bucket"]] = counts.get(x["bucket"], 0) + 1

    if counts.get(DEFECT):
        health, code = "DEFECT", 1
        reason = (f"{counts[DEFECT]} application defect(s) found. The build "
                  f"has a real problem that a developer must look at.")
    elif counts.get(BLOCKED) and not counts.get(PASS) and cycle_block_reason:
        health, code = "BLOCKED", 2
        reason = ("Nothing could be verified because the alert cycle never "
                  "started: no monitor reached DOWN or TROUBLE, so no alert "
                  "fired. " + cycle_block_reason)
    elif counts.get(BLOCKED) and not counts.get(PASS):
        health, code = "BLOCKED", 2
        reason = ("Nothing could be verified. Every result was blocked by a "
                  "test harness access problem or a monitor that produced no "
                  "alert rows. This says nothing about the build.")
    elif counts.get(BLOCKED):
        health, code = "PARTIAL", 0
        reason = (f"{counts.get(PASS,0)} check(s) passed. "
                  f"{counts[BLOCKED]} could not be tested and remain "
                  f"UNVERIFIED — not failures.")
    else:
        health, code = "PASS", 0
        reason = (f"All {counts.get(PASS,0)} verified check(s) created and "
                  f"closed tickets correctly.")

    finished_dt = datetime.now()
    ctx = {
        "started": started,
        "finished": finished_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "duration": (lambda t: f"{int(t)//60}m {int(t)%60}s")(
            (finished_dt - started_dt).total_seconds()),
        # Stage 0 trigger test results — embedded in the report
        "trigger_test": trigger_test_data,
        "trigger_blocked_integrations": sorted(trigger_blocked_integrations),
        # Integration scope (names/service_ids the suite follows) so the
        # report writer can filter any stale/out-of-scope rows out of the
        # pre-flight trigger-test and ITSM-first tables.
        "scope": scope,
        "env": {"grid": grid,
                "monitor_id": ", ".join(m["monitor_id"] for m in monitors),
                "monitor_name": ", ".join(
                    f"{m.get('name') or m['monitor_id']}"
                    + (" [" + " -> ".join(["UP"]
                       + [r.upper() for r in (m.get('route') or [])]
                       + ["UP"]) + "]" if m.get("route") else "")
                    for m in monitors),
                "monitors": monitors,
                # Pre-rendered type badges for the Environment section.
                # Deduped so repeated types show once; extensible for any
                # future monitor type with no further code change.
                "monitor_types_html": " ".join(
                    monitor_type_badge(t) for t in sorted(
                        {str(m.get("type") or "").strip().upper()
                         for m in monitors if (m.get("type") or "").strip()})
                ) or None,
                "live_integrations": sorted(live) if live else None,
                "excluded_integrations": sorted(excluded),
                "integration_records": recs or [],
                "hours": args.hours,
                "host": os.uname().nodename if hasattr(os, "uname") else ""},
        "cycle": cycle,
        "cycle_this_run": not args.skip_cycle and not args.report_only,
        "findings": findings,
        "counts": counts,
        "health": health,
        "health_reason": reason,
        "stages": stages,
        "stale_inputs": stale,
        "itsm_first": itsm_first_results,
        "itsm_first_note": itsm_first_note,
        "cycle_block_reason": cycle_block_reason,
        "window_note": window_note,
        "live_integrations": sorted(live) if live else None,
        "excluded_integrations": sorted(excluded),
    }

    os.makedirs(args.out_dir, exist_ok=True)
    prefix = "events_" if events_mode else ""
    html_path = os.path.join(args.out_dir, f"{prefix}report_{stamp}.html")
    json_path = os.path.join(args.out_dir, f"{prefix}report_{stamp}.json")
    xml_path = os.path.join(args.out_dir, f"{prefix}junit_{stamp}.xml")

    write_html(html_path, ctx)
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(ctx, fh, indent=2, default=str)
    write_junit(xml_path, ctx)

    # ---- console summary ------------------------------------------------
    section("RESULTS")
    for x in findings:
        log(f"  {x['bucket']:<13} {str(x.get('monitor'))[:22]:<24}"
            f"{x['integration']:<26} {x['headline']}")

    if counts.get(BLOCKED):
        section("NOT TESTED — READ THIS")
        for x in findings:
            if x["bucket"] == BLOCKED:
                log(f"  {x['integration']} · {x.get('monitor')}: {x['headline']}")
        log("\n  These integrations were NOT tested, so there is no verdict on")
        log("  them. The reason is above (it can be our setup OR a product")
        log("  problem that stopped the test, e.g. monitor changes not saved).")

    section(f"BUILD HEALTH: {health}")
    log(f"  {reason}")
    # ABSOLUTE paths printed as file:// URIs so the terminal makes them
    # Ctrl+Click-able links. Works in VS Code, Zoho Code IDE, GNOME Terminal,
    # iTerm2, and most modern terminal emulators.
    html_abs  = os.path.abspath(html_path)
    json_abs  = os.path.abspath(json_path)
    xml_abs   = os.path.abspath(xml_path)
    html_uri  = "file://" + html_abs
    log(f"\n  ┌─ REPORT FILES ──────────────────────────────────────────┐")
    log(f"  │  HTML  (Ctrl+Click to open):                            │")
    log(f"  │  {html_uri}")
    log(f"  │                                                          │")
    log(f"  │  JSON  : {json_abs}")
    log(f"  │  JUnit : {xml_abs}")
    log(f"  └──────────────────────────────────────────────────────────┘")
    # itsm.py opens the report itself once the whole run is finished, so it
    # sets S247_NO_AUTO_OPEN to stop the report opening twice. Jenkins has no
    # desktop, so open_in_browser() simply returns False there.
    _opener = "open" if sys.platform == "darwin" else "xdg-open"
    log(f"\n  Or open from terminal:")
    log(f"    {_opener} '{html_abs}'")
    # Only when a person started this run in a terminal (see itsm.py).
    if not os.environ.get("S247_NO_AUTO_OPEN") and sys.stdin.isatty():
        if open_in_browser(html_abs):
            log(f"\n  ✅  Report auto-opened in your browser.")
        else:
            log(f"\n  (No browser opener on this machine — open the link "
                f"above.)")
    log(f"\n  exit code {code}  (0 = build OK, 1 = defect, 2 = blocked)")
    sys.exit(code)


if __name__ == "__main__":
    main()
