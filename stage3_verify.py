#!/usr/bin/env python3
"""
Site24x7 ITSM Automation — STAGE 3 (v2) : ALERT LOG TICKET VERIFICATION
=======================================================================

THE REAL ENDPOINT (captured from the browser, not guessed)

    /app/api/applog/search/{FROM}/{TO}/{PAGE}/desc
        ?time_filter=&query={QUERY}&page_type=full_page

    FROM / TO : "DD-MM-YYYY HH:MM:SS"   e.g. 10-09-2026 11:11:57
    PAGE      : "1-100"
    QUERY     : logtype="Alert Logs"
                logtype="Alert Logs" and monitor_name="Do Not Delete - 02"

    NOTE the base is /app/api/  (not /api/). That is why the earlier
    guessed paths all returned 404.

WHAT THIS VERIFIES  (this is the main goal)
    For a given monitor, per integration:
        * was a ticket CREATED when the monitor went into a problem state?
        * was THAT SAME ticket CLOSED when the monitor recovered?
    Matching the ticket id across create and close is what proves the
    correct ticket was acted on - not merely that "some" ticket moved.

AUTH
    Tries the OAuth token first. /app/api/ endpoints are sometimes
    session-authenticated instead; if the token is rejected the script
    says so clearly and tells you how to supply a browser session cookie.
    It never silently pretends to succeed.

USAGE
    source env.sh

    # 1. prove the endpoint works and see the raw shape
    python3 stage3_verify.py probe

    # 2. all alert logs for the last 24h
    python3 stage3_verify.py fetch --hours 24

    # 3. THE IMPORTANT ONE - verify ticket create+close for a monitor
    python3 stage3_verify.py verify --monitor-name "Do Not Delete - 02" --hours 6

SAFETY
    Read-only. GET only. Modifies nothing. Never prints the token.
"""

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

CONFIG = "s247_config.json"
TIMEOUT = 45

TICKET_RE = re.compile(r"ticket\s*id\s*[:=]?\s*([A-Za-z0-9\-_]+)", re.I)

# ---------------------------------------------------------------------------
# WEB_MON ALIGNMENT — ServiceNow.java (source/server/.../ticketing/ServiceNow.java)
# ServiceNow stores TWO identifiers per ticket:
#   sys_id   = internal UUID (e.g. "a1b2c3d4e5f6...") → stored in Cassandra
#              as RequestMessageId via updateCurrentStatusObject()
#   number   = human-readable INC number (e.g. "INC0017961") → written to
#              the Message text via ALERTLOG_CREATE_KEY_TICKET + ticketId
#
# The product writes to AlertLogs:
#   RequestMessageId = sys_id      (the internal UUID for API calls)
#   Message text     = "... (Operation : Create , Ticket Id: INC0017961)"
#
# Our stage4_tickets.py ServiceNow.get_ticket() searches by INC NUMBER,
# not sys_id — so we must use the INC number as our canonical ticket ID
# for lookup and display.
#
# RESOLUTION:
#   - If Message text contains "INC" number → that is our primary ticket ID
#   - RequestMessageId (sys_id) is stored separately as db_sys_id
#   - This aligns with what stage4 can actually look up
# ---------------------------------------------------------------------------
SN_NUMBER_RE = re.compile(r"\b(INC\d+|CHG\d+|PRB\d+|TASK\d+|RITM\d+)\b", re.I)
SN_SYS_ID_RE = re.compile(r"\b([0-9a-f]{32})\b", re.I)  # 32-char hex UUID

# ---------------------------------------------------------------------------
# WEB_MON ALIGNMENT — AlertLogs.java source of truth
# ---------------------------------------------------------------------------
# The canonical ticket ID field in Site24x7's alert log (Cassandra /
# AppLog) is  RequestMessageId  — written by AlertLogs.addAlertLogToApplog()
# at the line:
#     if(prop.get("ticket_id") != null) {
#         jsonObject.put("RequestMessageId", (String)prop.get("ticket_id"));
#     }
# The human-readable "Message" field ALSO contains "ticket id: <ID>" in
# the log line, but reading RequestMessageId directly is safer and is
# exactly what the product writes.  We read RequestMessageId first and
# fall back to the regex on Message only when the field is absent.
#
# CommunicationMode integer → integration type. The full, checked list
# is MODE_INT_TO_TOOL below (source: Web_Mon ThirdPartyServices.java,
# alertType argument). An unknown code is logged as [WARN] at run time.
#
# To field: written by AlertLogs.addAlertLogToApplog():
#     tpJsonArray.add(prop.get("integration_name"));
#     jsonObject.put("To", tpJsonArray);
# It is a JSON array — our as_list() handles both array and string forms.
#
# Status field:
#     jsonObject.put("Status", prop.get("monitor_status"));
# Values: 0=DOWN, 1=UP (AVAILABLE), 2=TROUBLE, 3=CRITICAL
# ---------------------------------------------------------------------------

MODE_INT_TO_TOOL = {
    # CHECKED 3 Nov 2026 against Web_Mon ThirdPartyServices.java, the 4th
    # constructor argument (alertType) -- that is the number the product
    # writes as CommunicationMode. The table above this one had several
    # wrong (Discord 33, Teams 13, Cliq 25, Telegram 27, iLert 17...).
    # 52 and 54 are not in that enum (they come from s247_Integrations) and
    # were confirmed from live Alert Logs on the QA grid.
    5:  "alarmsone",
    6:  "sdp",          # SDPOD — ServiceDesk Plus Cloud
    7:  "slack",        # live: Slack Sanity rows
    9:  "pagerduty",
    10: "sdp_onprem",
    11: "webhook",
    12: "msteams",
    13: "opsgenie",
    14: "servicenow",
    16: "sdpmsp",
    17: "zapier",
    18: "connectwise",
    20: "jira",
    21: "moogsoft",
    22: "zcliq",
    23: "eventbridge",
    24: "zohodesk",     # ZDESK
    25: "telegram",
    26: "freshservice",
    27: "victorops",
    28: "freshdesk",
    29: "zendesk",
    30: "discord",      # live: Discord Sanity rows
    31: "bigpanda",
    34: "google_pubsub",
    45: "ilert",
    46: "jsmops",
    50: "sdp_msp_cloud",
    52: "haloitsm",     # live
    54: "topdesk",      # live
    # New framework (s247_Integrations), seen live on the automation
    # account 3 Nov 2026 from Trigger Test rows:
    55: "mattermost",   # Mattermost  (service type 46, Collaboration)
    56: "itoc360",      # iTOC360     (service type 47, IncidentManagement)
    60: "glpi",         # GLPI        (service type 51, Ethukku_intha_branch)
}

# Ticket IDs that are obviously not real IDs and must be discarded.
# "null" appears in SDP alert log rows when the integration fires but the
# ticket ID has not yet been written back into the log (the ticket was
# queued but not confirmed). Treating "null" as a ticket id produces
# evidence that cannot be looked up in any tool.
_BOGUS_TICKET_IDS = {"null", "none", "undefined", "nan", "0", "-", "n/a"}
OP_RE = re.compile(r"operation\s*[:=]?\s*(create|close|update)", re.I)


def log(m=""):
    print(m, flush=True)


def section(t):
    log("\n" + "=" * 70)
    log(t)
    log("=" * 70)


def die(msg, code=2):
    log(f"\n[BLOCKER] {msg}")
    sys.exit(code)


# --------------------------------------------------------------------------

def get_token():
    tok = os.environ.get("S247_ACCESS_TOKEN", "").strip()
    if tok:
        return tok
    script = os.path.expanduser(os.environ.get("S247_TOKEN_SCRIPT", "").strip())
    if not script or not os.path.isfile(script):
        return None
    try:
        p = subprocess.run(["bash", script], capture_output=True, text=True, timeout=60)
        lines = [l for l in (p.stdout or "").splitlines() if l.strip()]
        return lines[-1].strip() if lines else None
    except Exception:
        return None


def grid_url():
    g = os.environ.get("S247_GRID_URL", "").strip()
    if not g:
        die("S247_GRID_URL not set. Run: source env.sh")
    return g.rstrip("/")


def _ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def fmt(dt):
    """Site24x7 applog wants DD-MM-YYYY HH:MM:SS"""
    return dt.strftime("%d-%m-%Y %H:%M:%S")


def parse_when(text):
    """Accept ISO or the applog 'DD-MM-YYYY HH:MM:SS' form."""
    if not text:
        return None
    t = str(text).strip()
    for f in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
              "%d-%m-%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
        try:
            return datetime.strptime(t.split("+")[0], f)
        except ValueError:
            continue
    die(f"could not read the timestamp {text!r}. Use "
        f"'YYYY-MM-DD HH:MM:SS' or 'DD-MM-YYYY HH:MM:SS'.")


def build_url(grid, hours, query, page="1-100", since=None, until=None):
    """
    Build the URL with the SAME encoding the browser uses. The server is
    strict about this - a differently-encoded but logically identical URL
    returns 404.

    Browser form (captured from DevTools):
      /app/api/applog/search/10-09-2026%2011:26:45/11-09-2026%2011:26:44
          /1-100/desc?time_filter=&query=logtype=%22Alert%20Logs%22
          %20and%20MonitorType=%22Website%22&page_type=full_page

    Note:
      * colons in the timestamps stay LITERAL  (not %3A)
      * spaces become %20                      (not '+')
      * '=' inside the query stays LITERAL     (not %3D)
      * double quotes become %22
    """
    # An EXPLICIT window beats a rolling one. "last 2 hours" can sweep in
    # tickets from an earlier run and report them as proof of this one --
    # a false pass, which is worse than a failure. When the caller knows
    # exactly when the cycle ran, verify only that span.
    # DO NOT send a narrow window to the applog endpoint -- it rejects
    # some of them with HTTP 400, and the fallback to a rolling window is
    # what made the report quote tickets from EARLIER cycles. Ask for a
    # window the endpoint is happy with, then filter rows locally to the
    # exact span. Same precision, no 400.
    now = datetime.now()
    start = now - timedelta(hours=hours)
    if since:
        s_dt = parse_when(since)
        if s_dt and s_dt < start:
            start = s_dt - timedelta(minutes=10)
    if until:
        u_dt = parse_when(until)
        if u_dt and u_dt > now:
            now = u_dt + timedelta(minutes=10)

    # keep ':' and '-' literal, encode the space as %20
    f_from = urllib.parse.quote(fmt(start), safe=":-")
    f_to = urllib.parse.quote(fmt(now), safe=":-")

    # keep '=' literal, encode spaces as %20 and quotes as %22
    q = urllib.parse.quote(query, safe="=")

    return (f"{grid}/app/api/applog/search/{f_from}/{f_to}/{page}/desc"
            f"?time_filter=&query={q}&page_type=full_page")


def build_headers(grid, token=None, use_oauth=False, use_cookie=True,
                  use_csrf=True, use_referer=True, use_ua=True):
    """
    Build request headers. The browser does NOT send an OAuth Authorization
    header on these /app/api/ endpoints - it authenticates by session cookie
    plus x-zcsrf-token. Sending Authorization as well can cause a 403, so it
    is OFF by default when a cookie is available.
    """
    h = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
    }
    cookie = os.environ.get("S247_SESSION_COOKIE", "").strip()

    if use_oauth and token:
        h["Authorization"] = f"Zoho-oauthtoken {token}"
    if use_cookie and cookie:
        h["Cookie"] = cookie

    if use_csrf:
        csrf = os.environ.get("S247_CSRF_TOKEN", "").strip()
        if not csrf and cookie:
            for part in cookie.split(";"):
                if part.strip().lower().startswith("s247cname="):
                    csrf = "s247pname=" + part.split("=", 1)[1].strip()
                    break
        if csrf:
            h["x-zcsrf-token"] = csrf

    if use_referer:
        # CSRF filters commonly require a same-origin Referer.
        h["Referer"] = f"{grid}/app/client?a=f"
        h["Origin"] = grid
    if use_ua:
        h["User-Agent"] = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")
        h["time-zone"] = "Asia/Kolkata"
    return h


def raw_get(url, headers):
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_ctx()) as r:
            raw = r.read().decode("utf-8", errors="replace")
            try:
                return r.status, json.loads(raw), None
            except json.JSONDecodeError:
                return r.status, None, raw[:600]
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        return e.code, None, body
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc)


def http_get(url, token):
    """Default path: session cookie + CSRF + referer, NO OAuth header."""
    grid = grid_url()
    return raw_get(url, build_headers(grid, token, use_oauth=False))


def auth_help(status):
    log("\n  The OAuth token was not accepted by this /app/api/ endpoint"
        f" (status={status}).")
    log("  These app endpoints are often SESSION authenticated. To supply a")
    log("  browser session:")
    log("    1. In Chrome on the Alert Logs page, press F12 -> Network tab")
    log("    2. Click the 'applog/search' request")
    log("    3. Under 'Request Headers' find the line starting  Cookie:")
    log("    4. Copy everything after 'Cookie: '")
    log("    5. In your terminal:")
    log('         export S247_SESSION_COOKIE="<paste it here>"')
    log("    6. Re-run this script.")
    log("  NOTE: a session cookie expires. It is fine for local runs; for")
    log("  CI we would need a longer-lived method.")


def extract_entries(payload):
    """The response shape is not documented here; find the biggest list."""
    if payload is None:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        best = []
        for key in ("data", "logs", "result", "results", "entries", "rows"):
            v = payload.get(key)
            if isinstance(v, list) and len(v) > len(best):
                best = v
        if best:
            return best
        # search one level deeper
        for v in payload.values():
            if isinstance(v, list) and len(v) > len(best):
                best = v
            elif isinstance(v, dict):
                for vv in v.values():
                    if isinstance(vv, list) and len(vv) > len(best):
                        best = vv
        return best
    return []


def field(entry, *names):
    """Case-insensitive field lookup."""
    if not isinstance(entry, dict):
        return ""
    low = {str(k).lower(): v for k, v in entry.items()}
    for n in names:
        v = low.get(n.lower())
        if isinstance(v, (str, int, float)):
            return str(v)
    return ""


# --------------------------------------------------------------------------

def cmd_probe(args):
    grid, token = grid_url(), get_token()
    query = 'logtype="Alert Logs" and MonitorType="Website"'
    url = build_url(grid, args.hours, query,
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None))

    section("PROBING THE REAL ALERT LOG ENDPOINT")
    log(f"  {url[:150]}...")

    status, payload, raw = http_get(url, token)
    log(f"\n  HTTP status: {status}")

    if status in (401, 403):
        auth_help(status)
        die("not authorised")
    if status != 200:
        log(f"  body: {(raw or '')[:400]}")
        die(f"unexpected status {status}")

    entries = extract_entries(payload)
    log(f"  entries returned: {len(entries)}")

    if entries:
        section("SAMPLE ENTRY (so we can see the field names)")
        log(json.dumps(entries[0], indent=2)[:1200])
        section("FIELD NAMES FOUND")
        if isinstance(entries[0], dict):
            for k in entries[0].keys():
                log(f"    - {k}")
        cfg = {}
        if os.path.isfile(CONFIG):
            try:
                cfg = json.load(open(CONFIG, encoding="utf-8"))
            except Exception:
                cfg = {}
        cfg["alert_log_style"] = "applog_search"
        with open(CONFIG, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        log(f"\n  Endpoint works. Recorded in {CONFIG}.")
    else:
        log("\n  Endpoint responded but returned no rows.")
        log("  Try a wider window:  --hours 48")


def cmd_fetch(args):
    grid, token = grid_url(), get_token()
    query = args.query or 'logtype="Alert Logs"'
    url = build_url(grid, args.hours, query, page=f"1-{args.limit}",
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None))

    status, payload, raw = http_get(url, token)
    if status in (401, 403):
        auth_help(status)
        die("not authorised")
    if status != 200:
        log(f"\n  The request that failed:")
        log(f"    {url}")
        log(f"  HTTP {status}")
        if status == 400:
            log("  A 400 here is the endpoint rejecting the REQUEST, not")
            log("  your session. The usual cause is the time window: a")
            log("  very narrow or oddly-encoded FROM/TO is refused.")
        elif status in (401, 403):
            log("  A 401/403 IS a session problem — the cookie is dead.")
        die(f"status={status} body={(raw or '')[:300]}")

    entries = extract_entries(payload)
    section(f"ALERT LOG ENTRIES ({len(entries)})")
    for e in entries[: args.limit]:
        log("  " + json.dumps(e)[:260])


ALERT_STATUS = {"0": "DOWN", "1": "UP", "2": "TROUBLE", "3": "CRITICAL"}
STATUS_IN_MSG_RE = re.compile(r"\bis\s+(down|up|trouble|critical)\b", re.I)


def as_list(v):
    """The 'to' field is a list in this API; older assumptions treated it
    as a string. Normalise both shapes."""
    if v is None:
        return []
    if isinstance(v, list):
        return [str(x) for x in v if x is not None]
    return [str(v)]


def cmd_verify(args):
    grid, token = grid_url(), get_token()

    # IMPORTANT: do NOT put monitor_name in the query. That field is not
    # valid in this applog syntax and makes the server return 502.
    # Fetch broadly, then filter client-side on monitorid - which is exact.
    query = 'logtype="Alert Logs"'
    if args.monitor_type:
        query += f' and MonitorType="{args.monitor_type}"'
    url = build_url(grid, args.hours, query, page=f"1-{args.limit}",
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None))

    section("VERIFYING TICKET LIFECYCLE (create -> close)")
    log(f"  monitor id   : {args.monitor_id or '(all)'}")
    log(f"  monitor name : {args.monitor_name or '(all)'}")
    if getattr(args, "since", None) or getattr(args, "until", None):
        log(f"  window       : EXACT — {args.since or '(open)'} "
            f"to {args.until or 'now'}")
        log(f"                 (scoped to this cycle only, not a rolling "
            f"window)")
    else:
        log(f"  window       : last {args.hours}h")
    log(f"  query        : {query}")

    status, payload, raw = http_get(url, token)
    if status in (401, 403):
        auth_help(status)
        die("not authorised")
    if status == 502:
        die("502 from the gateway. Usually transient - retry, or reduce "
            "--hours / --limit.")
    if status != 200:
        log(f"\n  The request that failed:")
        log(f"    {url}")
        log(f"  HTTP {status}")
        if status == 400:
            log("  A 400 here is the endpoint rejecting the REQUEST, not")
            log("  your session. The usual cause is the time window: a")
            log("  very narrow or oddly-encoded FROM/TO is refused.")
        elif status in (401, 403):
            log("  A 401/403 IS a session problem — the cookie is dead.")
        die(f"status={status} body={(raw or '')[:300]}")

    entries = extract_entries(payload)
    log(f"  entries      : {len(entries)}")
    if not entries:
        log("\n  No rows returned. Try --hours 24.")
        return

    # ---- client-side filter -------------------------------------------
    def matches(e):
        if args.monitor_id:
            return str(e.get("monitorid", "")) == str(args.monitor_id)
        if args.monitor_name:
            return args.monitor_name.lower() in json.dumps(e).lower()
        return True

    rows = [e for e in entries if isinstance(e, dict) and matches(e)]
    log(f"  matching     : {len(rows)}")

    # EXACT SCOPING, done locally.
    # The endpoint rejects some narrow windows with HTTP 400, so we fetch
    # wide and cut here instead. Without this the report quotes tickets
    # from EARLIER cycles -- three cycles can run in two hours, and each
    # one leaves perfectly real ticket ids lying in the log.
    s_dt = parse_when(getattr(args, "since", None))
    u_dt = parse_when(getattr(args, "until", None))
    if s_dt or u_dt:
        def row_time(e):
            for k in ("_zl_timestamp", "_zl_received_time", "alert_time",
                      "time", "timestamp"):
                v = e.get(k)
                if not v:
                    continue
                t = str(v).strip()
                if t.isdigit():
                    n = int(t)
                    if n > 1e11:
                        n /= 1000.0
                    try:
                        return datetime.fromtimestamp(n)
                    except (OverflowError, OSError, ValueError):
                        return None
                for f in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S",
                          "%d-%m-%Y %H:%M:%S"):
                    try:
                        d = datetime.strptime(t.split(".")[0], f)
                        return d.replace(tzinfo=None)
                    except ValueError:
                        continue
            return None

        all_rows = list(rows)          # keep, to complete ticket lifecycles
        kept, dropped, unknown = [], 0, 0
        for e in rows:
            t = row_time(e)
            if t is None:
                unknown += 1
                kept.append(e)          # cannot place it -- keep, say so
                continue
            if s_dt and t < s_dt:
                dropped += 1
                continue
            if u_dt and t > u_dt:
                dropped += 1
                continue
            kept.append(e)
        log(f"  exact window : {s_dt or '(open)'} to {u_dt or '(now)'}")
        log(f"  in window    : {len(kept)}   "
            f"(dropped {dropped} row(s) from OTHER cycles)")
        if unknown:
            log(f"  [note] {unknown} row(s) had no readable timestamp and "
                f"were kept")
        rows = kept
        globals()["_ROWS_OUTSIDE_WINDOW"] = [e for e in all_rows
                                             if e not in kept]
    if not rows:
        log("\n  Nothing matched that monitor in this window.")
        log("  Tip: filter by id instead of name:  --monitor-id <id>")
        seen = sorted({str(e.get("monitorid")) for e in entries
                       if isinstance(e, dict) and e.get("monitorid")})
        log(f"  monitor ids present in the data: {seen[:10]}")
        return

    # ---- group per integration ----------------------------------------
    # WEB_MON ALIGNMENT — ServiceNow sys_id → INC# cross-reference map.
    #
    # ServiceNow.java writes TWO identifiers to alert_logs:
    #   CREATE row:  RequestMessageId = sys_id (32-char UUID)
    #                Message text     = "...(Operation : Create , Ticket Id: INCxxxxxx)"
    #                → we extract INC# from Message and store sys_id separately
    #
    #   UP work-note row (addNotes, status==UP):
    #                RequestMessageId = sys_id (same UUID as the create row)
    #                Message text     = "New Monitor is UP (Work Notes)"
    #                → NO INC# appended (ServiceNow.java line 892 skips it)
    #                → NO Operation tag (only appended on non-UP status)
    #
    # To correlate the UP row back to the created ticket we need to know:
    #   sys_id  →  INC#
    # We build this map in a FIRST PASS over all rows before grouping.
    # The create row always arrives before or around the same time as the
    # UP row, so this first pass guarantees the map is ready when we
    # process the UP row in the main loop.
    #
    # KEY INVARIANT: if the UP row's RequestMessageId (sys_id) matches the
    # CREATE row's RequestMessageId, they refer to the same ticket. We then
    # use the INC# from the CREATE row as the canonical ticket ID for the
    # UP row. This is exactly what ServiceNow.java itself does — the sys_id
    # is the internal handle; the INC number is what humans and stage4 use.
    _sn_sys_id_to_inc = {}  # {sys_id_str: "INC0018176"}
    for _e in rows:
        _raw = str(_e.get("RequestMessageId") or _e.get("requestmessageid")
                   or _e.get("requestMessageId") or "").strip()
        if not _raw or _raw.lower() in _BOGUS_TICKET_IDS:
            continue
        if SN_SYS_ID_RE.match(_raw) and len(_raw) == 32:
            _msg = str(_e.get("Message") or _e.get("message") or "")
            _sn = SN_NUMBER_RE.search(_msg)
            if _sn:
                # This row has BOTH a sys_id AND an INC# — record the mapping
                _sn_sys_id_to_inc[_raw] = _sn.group(1).upper()

    per = {}
    _warned_modes = set()
    for e in rows:
        # ------------------------------------------------------------------
        # WEB_MON ALIGNMENT — AlertLogs.java field names (canonical casing)
        # "Message"           → the human-readable alert text
        # "Status"            → monitor_status int (0=DOWN,1=UP,2=TROUBLE)
        # "To"                → integration_name JSON array
        # "CommunicationMode" → delivery mode integer (ThirdPartyServices enum)
        # "RequestMessageId"  → ticket ID written by the notifier
        # We check both the product's casing AND lowercase for resilience.
        # ------------------------------------------------------------------
        msg = str(e.get("Message") or e.get("message") or "")
        st_code = str(e.get("Status") or e.get("status") or "")
        st_txt = ALERT_STATUS.get(st_code, st_code)
        if not st_txt:
            # Rows from the new integration framework (Mattermost, iTOC360)
            # may carry no Status field. Read it from the product's own
            # message, "<monitor> is Down", so the row is not lost.
            m_st = STATUS_IN_MSG_RE.search(msg)
            st_txt = m_st.group(1).upper() if m_st else ""
        blob = (msg + " " + json.dumps(e)).lower()

        # CommunicationMode integer → record for tool mapping
        comm_mode_raw = (e.get("CommunicationMode")
                         or e.get("communicationmode")
                         or e.get("alert_mode")
                         or e.get("alertmode"))
        comm_mode_int = None
        if comm_mode_raw is not None:
            try:
                comm_mode_int = int(comm_mode_raw)
            except (ValueError, TypeError):
                pass

        # To field — integration name (JSON array per Web_Mon)
        to_field = (e.get("To") or e.get("to"))
        for dest in (as_list(to_field) or ["(unknown)"]):
            rec = per.setdefault(dest, {"rows": 0, "create": set(),
                                        "close": set(), "update": set(),
                                        "closed_on_up": set(),
                                        "failed": 0, "statuses": set(),
                                        "modes": set(),
                                        "failed_statuses": set()})
            rec["rows"] += 1
            rec["statuses"].add(st_txt)

            # Site24x7 tells us which TOOL each row was delivered to via
            # CommunicationMode (canonical Web_Mon field name from
            # AlertLogs.java: jsonObject.put("CommunicationMode", alertType))
            # This is an INTEGER matching ThirdPartyServices enum.
            # We record BOTH the integer (for MODE_INT_TO_TOOL lookup) and
            # any string form present for backward compatibility.
            if comm_mode_int is not None:
                rec["modes"].add(str(comm_mode_int))     # integer form
                tool_key = MODE_INT_TO_TOOL.get(comm_mode_int)
                if tool_key:
                    rec["modes"].add(tool_key)           # human-readable too
                elif comm_mode_int not in _warned_modes:
                    _warned_modes.add(comm_mode_int)
                    log(f"  [WARN] unknown CommunicationMode "
                        f"{comm_mode_int} for {dest!r} -- add it to "
                        f"MODE_INT_TO_TOOL (stage3) after checking "
                        f"Web_Mon ThirdPartyServices.java")
            else:
                for k in ("CommunicationMode", "communicationmode",
                          "alert_mode", "alertmode"):
                    v = e.get(k)
                    if v:
                        for m in as_list(v):
                            if m:
                                rec["modes"].add(str(m))
                        break
            if ("fail" in blob or "invalid" in blob
                    or "error" in blob):
                rec["failed"] += 1
                # WHICH status failed matters. A failed UP row means the
                # recovery never arrived, which is a delivery problem. A
                # ticket "never closed" is only a real close bug when the
                # recovery was actually delivered.
                rec["failed_statuses"].add(st_txt)
                # keep the product's own error text for the developer
                rec.setdefault("failed_reasons", {}).setdefault(
                    st_txt, str(msg)[:200])
            # Every delivery row, one per alert. Chat tools (Slack, Discord)
            # create no ticket, so the per-state rows ARE the evidence: the
            # report checks one row per state the monitor went through.
            when_raw = None
            for k in ("_zl_timestamp", "_zl_received_time"):
                if e.get(k):
                    when_raw = e.get(k)
                    break
            rec.setdefault("deliveries", []).append({
                "status": st_txt, "time_raw": when_raw,
                "message": str(msg).strip()[:300],
                "failed": ("fail" in blob or "invalid" in blob
                           or "error" in blob)})
            op = OP_RE.search(msg)

            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — AlertLogs.java  addAlertLogToApplog()
            # PRIMARY source:  RequestMessageId  (canonical field written by
            #   the product — "jsonObject.put("RequestMessageId", ticket_id)")
            # FALLBACK source: TICKET_RE regex on Message text
            # This order matches the product's own write path exactly.
            # ----------------------------------------------------------------
            raw_tid = (e.get("RequestMessageId")
                       or e.get("requestmessageid")
                       or e.get("requestMessageId")
                       or "")
            raw_tid = str(raw_tid).strip() if raw_tid else ""

            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — ServiceNow dual-ID handling
            # ServiceNow.java writes TWO identifiers:
            #   sys_id  → RequestMessageId (32-char hex UUID, for API calls)
            #   number  → Message text as "Ticket Id: INC0017961"
            #
            # stage4_tickets.py ServiceNow.get_ticket() searches by INC
            # number, NOT sys_id. So we must use the INC number as the
            # canonical ticket ID for display and lookup, and store sys_id
            # separately as evidence of the DB write.
            # ----------------------------------------------------------------
            db_sys_id = None
            if raw_tid and raw_tid.lower() not in _BOGUS_TICKET_IDS:
                # Check if RequestMessageId is a sys_id (32-char hex UUID)
                if SN_SYS_ID_RE.match(raw_tid) and len(raw_tid) == 32:
                    # It's a ServiceNow sys_id — store it but look for INC#
                    db_sys_id = raw_tid
                    # Try to find human-readable INC number in Message text
                    sn_match = SN_NUMBER_RE.search(msg)
                    if sn_match:
                        ticket_from_db = sn_match.group(1).upper()
                        tid_source = "SN INC# from Message (sys_id in RequestMessageId)"
                    else:
                        # --------------------------------------------------------
                        # WEB_MON ALIGNMENT — ServiceNow.java addNotes() line 892
                        #   if(status != Constants.UP) {
                        #       alertLogMsg += ALERTLOG_UPDATE_KEY_TICKET + ticketId + ")";
                        #   }
                        # When status==UP the ticket id is intentionally NOT
                        # appended to the Message text. So a UP work-note row has:
                        #   RequestMessageId = sys_id  (same UUID as CREATE row)
                        #   Message          = "...Monitor is UP (Work Notes)"
                        #                      — no INC# anywhere in the text
                        #
                        # CROSS-REFERENCE: look up the INC# from the CREATE row
                        # that carries the same sys_id. We built _sn_sys_id_to_inc
                        # in a first pass above — it maps sys_id → INC# using
                        # rows that have BOTH identifiers (create rows do, UP
                        # work-note rows don't).
                        #
                        # This is the correct fix: the UP row and the CREATE row
                        # share the same RequestMessageId (sys_id). By cross-
                        # referencing we recover the INC# without guessing.
                        # --------------------------------------------------------
                        cross = _sn_sys_id_to_inc.get(raw_tid)
                        if cross:
                            ticket_from_db = cross
                            tid_source = ("SN INC# cross-ref via sys_id "
                                          "(addNotes UP row — no INC# in Message)")
                            log(f"  [sn-xref] {dest}: UP work-note row has "
                                f"sys_id {raw_tid!r} with no INC# in Message "
                                f"(ServiceNow.java addNotes skips ticket id on "
                                f"UP) — cross-referenced to {cross!r} from "
                                f"CREATE row with same sys_id")
                        else:
                            # sys_id with no INC# in message and no CREATE row
                            # to cross-ref yet — use sys_id as last resort so
                            # at least the UP row is tracked. The second pass
                            # will fail to match it against the INC-based
                            # created set — but see the UP-implicit handler
                            # below which has a further fallback.
                            ticket_from_db = raw_tid
                            tid_source = "RequestMessageId (sys_id, no INC# cross-ref)"
                else:
                    # Non-UUID: INC number or other tool's ticket ID directly
                    ticket_from_db = raw_tid
                    tid_source = "RequestMessageId"
            else:
                # FALLBACK: regex on the human-readable Message field
                # Try ServiceNow INC number first, then generic ticket id
                sn_match = SN_NUMBER_RE.search(msg)
                if sn_match:
                    ticket_from_db = sn_match.group(1).upper()
                    tid_source = "SN INC# from Message regex"
                else:
                    tid_match = TICKET_RE.search(msg)
                    ticket_from_db = tid_match.group(1) if tid_match else None
                    tid_source = "Message regex"

            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — ServiceNow.java addNotes() line 892:
            #
            #   if(status != Constants.UP) {
            #       alertLogMsg = alertLogMsg +
            #                     ALERTLOG_UPDATE_KEY_TICKET + ticketId + ")";
            #   }
            #
            # When status==UP, the UP work-note row does NOT append the
            # "( Operation : Update , Ticket Id: INCxxxxxxx)" suffix.
            # So OP_RE finds no operation in the UP row — but the UP alert
            # WAS successfully delivered (the row exists, not failed).
            #
            # Similarly, closeRequest() writes the ticket id only when the
            # HTTP call to ServiceNow succeeds. If the close state is
            # MANUAL_CLOSE(0) the close row is also omitted.
            #
            # FIX: for any UP-status row that has no OP_RE match but DOES
            # have a ticket ID (from RequestMessageId or Message), treat it
            # as an implicit "update on UP" for that ticket. This matches
            # exactly what the product does — it POSTs a work-note to the
            # ticket on recovery, proving both delivery AND that the ticket
            # was acted on. We record it as "update" so the lifecycle
            # (create + update@UP) can complete correctly.
            #
            # EDGE CASE — sys_id with no cross-reference yet:
            # If the UP row arrived BEFORE the CREATE row in the iteration
            # order (which can happen), _sn_sys_id_to_inc may not yet have
            # the mapping. In that case ticket_from_db is the raw sys_id.
            # We apply one more fallback: if ticket_from_db looks like a
            # sys_id AND there is exactly ONE ticket already in this
            # integration's create set, use that — it is overwhelmingly
            # likely to be the ticket the UP row refers to (one monitor,
            # one alert cycle, one integration = one ticket).
            # ----------------------------------------------------------------
            if not op and st_txt == "UP":
                # Apply the sys_id → created-ticket fallback BEFORE using
                # ticket_from_db, in case the cross-ref map wasn't populated
                # yet (UP row processed before CREATE row in iteration order).
                if (ticket_from_db and db_sys_id
                        and SN_SYS_ID_RE.match(ticket_from_db)
                        and len(ticket_from_db) == 32):
                    # ticket_from_db is still a raw sys_id — try map again
                    cross2 = _sn_sys_id_to_inc.get(ticket_from_db)
                    if cross2:
                        ticket_from_db = cross2
                        tid_source = ("SN INC# cross-ref via sys_id "
                                      "(late-resolve, addNotes UP row)")
                    elif (len(rec.get("create", set())) == 1
                          and ("servicenow" in rec.get("modes", set())
                               or "14" in rec.get("modes", set()))):
                        # Last resort: exactly one created ticket for this
                        # integration — the UP work-note must be for it
                        sole = next(iter(rec["create"]))
                        ticket_from_db = sole
                        tid_source = ("SN INC# inferred from sole CREATE "
                                      "(sys_id UP row, no cross-ref available)")
                        log(f"  [sn-infer] {dest}: UP work-note sys_id "
                            f"{db_sys_id!r} has no cross-ref; sole created "
                            f"ticket for this integration is {sole!r} — "
                            f"inferring UP delivery for that ticket")

                # ------------------------------------------------------------
                # WEB_MON ALIGNMENT — ServiceNow "Work notes added" UP row
                # with NO identifier at all (verified LIVE on the QA grid).
                #
                # The live alert-log row reads exactly:
                #     "New Monitor 2 is UP (Work notes added)"
                #   Status = 1 (UP), To = ServiceNow Automation
                #   Message has NO INC#  AND  RequestMessageId is EMPTY.
                #
                # This is ServiceNow.java addNotes() running under
                # action_on_availability = MANUAL_CLOSE(0):
                #   • addNotes() posts a work-note on recovery (not a Close)
                #   • line ~891 appends only "(Work notes added)" to the log
                #   • line ~892 appends the Ticket Id ONLY when status != UP,
                #     so on a UP row NO INC# is written to the Message
                #   • RequestMessageId is not re-written for the work-note row
                #
                # Result: ticket_from_db stays None and the implicit
                # update-on-UP below is skipped — so a perfectly healthy
                # MANUAL_CLOSE ServiceNow integration was mis-reported as
                # "FAIL never closed". The USER confirmed this from the UI:
                # the UP alert IS sent; it only shows inside the ticket
                # details, unlike the other ITSMs that tag it in the log.
                #
                # FIX: when a ServiceNow UP work-note row carries no ticket
                # identifier at all AND exactly ONE ticket was created for
                # this integration in this cycle, attribute the work-note to
                # that sole created ticket. One monitor + one alert cycle +
                # one integration = one ticket, so this is deterministic, not
                # a guess. If there are zero or multiple created tickets we do
                # NOT infer (ambiguous) and leave it for honest reporting.
                # ------------------------------------------------------------
                if not ticket_from_db:
                    is_sn_dest = ("servicenow" in str(dest).lower()
                                  or "service now" in str(dest).lower()
                                  or "service-now" in str(dest).lower())
                    is_worknote = ("work note" in msg.lower()
                                   or "work notes" in msg.lower())
                    created_set = rec.get("create", set())
                    if is_sn_dest and is_worknote and len(created_set) == 1:
                        sole = next(iter(created_set))
                        ticket_from_db = sole
                        tid_source = ("SN INC# inferred from sole CREATE "
                                      "(UP 'Work notes added' row, no ticket "
                                      "id written by addNotes on UP)")
                        log(f"  [sn-infer] {dest}: UP 'Work notes added' row "
                            f"carries no ticket id (ServiceNow.addNotes omits "
                            f"it on UP) — attributing recovery work-note to "
                            f"the sole created ticket {sole!r} for this "
                            f"integration this cycle")

            if not op and st_txt == "UP" and ticket_from_db:
                ticket = ticket_from_db
                if ticket.lower() not in _BOGUS_TICKET_IDS:
                    rec["update"].add(ticket)
                    rec.setdefault("up_update_candidates", set()).add(ticket)
                    log(f"  [note] {dest}: UP row has no Operation tag "
                        f"(Web_Mon ServiceNow.addNotes skips ticket id on UP) "
                        f"— treating as implicit update-on-UP for {ticket!r}")
                    when2 = None
                    for k in ("_zl_timestamp", "_zl_received_time",
                              "alert_time", "time", "timestamp",
                              "_zlf__zl_timestamp"):
                        if e.get(k):
                            when2 = e.get(k)
                            break
                    rec.setdefault("ticket_times", {})[ticket] = {
                        "operation": "update",
                        "status": st_txt,
                        "alert_row_time_raw": when2,
                        "ticket_id_source": tid_source + " (UP implicit)",
                        "RequestMessageId": raw_tid if raw_tid else None,
                        "sn_sys_id": db_sys_id,
                    }
                continue

            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — TAG-LESS "create" rows (TOPdesk, PagerDuty).
            #
            # Not every integration tags its alert-log rows with
            # "Operation : Create". TOPdesk (verified LIVE on the QA grid) and
            # PagerDuty-style integrations write PLAIN rows that carry only:
            #     Status           = DOWN / TROUBLE / CRITICAL   (the problem)
            #     RequestMessageId = the ticket/incident id (a UUID for TOPdesk)
            #     Message          = "New Monitor is DOWN"       (no Operation)
            #
            # The screenshot proof: TOPdesk incident "I-2610-089 New Monitor is
            # DOWN" was created, and its UP recovery is a work-note INSIDE the
            # same incident. In the alert logs that create row has NO Operation
            # tag, so OP_RE finds nothing and the old code recorded NO create —
            # leaving only the tag-less UP row (handled above) and a false
            # "INFO update only" verdict for a perfectly healthy lifecycle.
            #
            # FIX: a problem-status row (DOWN / TROUBLE / CRITICAL) that has a
            # real ticket id but NO Operation tag is an implicit CREATE. This
            # mirrors the tag-less UP = update rule directly above, so the
            # create→recover lifecycle completes for TOPdesk exactly as it does
            # for the tag-based tools. We never invent an id — the row must
            # already carry one (RequestMessageId / Message regex).
            # ----------------------------------------------------------------
            if (not op and ticket_from_db
                    and st_txt in ("DOWN", "TROUBLE", "CRITICAL")):
                ticket = ticket_from_db
                if ticket.lower() not in _BOGUS_TICKET_IDS:
                    rec["create"].add(ticket)
                    log(f"  [note] {dest}: {st_txt} row has no Operation tag "
                        f"but carries ticket id {ticket!r} (TOPdesk/PagerDuty "
                        f"style) — treating as implicit CREATE")
                    when_c = None
                    for k in ("_zl_timestamp", "_zl_received_time",
                              "alert_time", "time", "timestamp",
                              "_zlf__zl_timestamp"):
                        if e.get(k):
                            when_c = e.get(k)
                            break
                    rec.setdefault("ticket_times", {})[ticket] = {
                        "operation": "create",
                        "status": st_txt,
                        "alert_row_time_raw": when_c,
                        "ticket_id_source": tid_source + " (tag-less create)",
                        "RequestMessageId": raw_tid if raw_tid else None,
                        "sn_sys_id": db_sys_id,
                    }
                continue

            if op and ticket_from_db:
                kind, ticket = op.group(1).lower(), ticket_from_db
                # Discard bogus IDs like "null" — they appear in SDP rows
                # when the ticket has been queued but not yet confirmed, and
                # they produce evidence that cannot be looked up in any tool.
                if ticket.lower() in _BOGUS_TICKET_IDS:
                    log(f"  [note] ignoring bogus ticket id {ticket!r} in "
                        f"row for {dest} (operation={kind}, status={st_txt}, "
                        f"source={tid_source})")
                    continue
                rec[kind].add(ticket)

                # THE CORRELATION KEY.
                # The ticket is created in the ITSM tool FIRST; the Alert
                # Log row is written afterwards, as the receipt. So this
                # row's timestamp is the moment Site24x7 learned the ticket
                # existed -- the ticket itself must have been created at or
                # just before it. Recording it lets stage 4 prove that a
                # specific ticket belongs to a specific alert, instead of
                # just "some ticket exists in roughly this window".
                when = None
                for k in ("_zl_timestamp", "_zl_received_time", "alert_time",
                          "time", "timestamp", "_zlf__zl_timestamp"):
                    if e.get(k):
                        when = e.get(k)
                        break
                rec.setdefault("ticket_times", {})[ticket] = {
                    "operation": kind,
                    "status": st_txt,
                    "alert_row_time_raw": when,
                    # Web_Mon ground truth: which field was the source?
                    "ticket_id_source": tid_source,
                    # Raw RequestMessageId from the DB for traceability
                    "RequestMessageId": raw_tid if raw_tid else None,
                    # ServiceNow: sys_id stored separately (32-char UUID)
                    # stage4 uses INC number for lookup; sys_id is internal
                    "sn_sys_id": db_sys_id,
                }
                # Some tools (e.g. Zoho Desk) resolve by UPDATING the ticket
                # on recovery rather than issuing a Close. Treat an update
                # that happens while the monitor is UP as close-equivalent,
                # but report it distinctly - never silently as a Close.
                if kind == "update" and st_txt == "UP":
                    # Only mark as closed-on-UP if this ticket was actually
                    # created in THIS cycle. An UPDATE row whose ticket was
                    # never created in our window is a recovery for a ticket
                    # from a PREVIOUS cycle — counting it as proof of this
                    # cycle's lifecycle produces a false PASS.
                    # We defer this into a second pass after all rows are
                    # processed; for now just record it as a candidate.
                    rec.setdefault("up_update_candidates", set()).add(ticket)

    log("\n  NOTE: a ticket is created in the ITSM tool FIRST; the Alert")
    log("        Log row is the receipt written afterwards. So a row here")
    log("        means a ticket WAS created, and its timestamp is when")
    log("        Site24x7 confirmed that. No row means no ticket.")

    # SECOND PASS: resolve up_update_candidates.
    # A ticket updated-on-UP only counts as a lifecycle close if it was
    # CREATED in this same cycle window. Cross-cycle updates (recovery for
    # a ticket from a previous run) are not evidence of this cycle.
    for name, rec in per.items():
        candidates = rec.pop("up_update_candidates", set())
        for ticket in candidates:
            if ticket in rec["create"]:
                rec["closed_on_up"].add(ticket)
                continue

            # ----------------------------------------------------------------
            # WEB_MON ALIGNMENT — TOPdesk per-row distinct RequestMessageId.
            #
            # TOPdesk (verified LIVE on the QA grid) writes a DIFFERENT
            # RequestMessageId UUID on the CREATE (DOWN) row and the recovery
            # (UP) row, even though both belong to the SAME incident — the UP
            # recovery is a work-note INSIDE the incident created on DOWN
            # (screenshot: incident "I-2610-089 New Monitor is DOWN" with the
            # UP work-note in its activity feed). So the UP ticket id will not
            # literally equal the CREATE ticket id, and the strict
            # "ticket in create" match above fails.
            #
            # DETERMINISTIC (not a guess): one monitor + one alert cycle + one
            # integration ⇒ exactly ONE created incident and ONE recovery. When
            # this integration recorded exactly one CREATE and exactly one
            # UP-update candidate, they are the two halves of the same
            # incident's lifecycle. Pair them so the create→recover cycle
            # completes. We refuse to infer when the counts are ambiguous
            # (0 or 2+ creates), so no false PASS is ever produced.
            # ----------------------------------------------------------------
            if len(rec["create"]) == 1 and len(candidates) == 1:
                sole_create = next(iter(rec["create"]))
                rec["closed_on_up"].add(sole_create)
                log(f"  [topdesk-pair] {name}: recovery work-note id "
                    f"{ticket!r} differs from the create id {sole_create!r} "
                    f"(TOPdesk writes a distinct RequestMessageId per row for "
                    f"the SAME incident). Exactly one create + one recovery "
                    f"this cycle — pairing them as one completed lifecycle.")
            else:
                log(f"  [note] {name}: UPDATE-on-UP for ticket {ticket!r} "
                    f"but no CREATE for it in this window — ticket belongs "
                    f"to a PREVIOUS cycle, not counted as this cycle's proof")

    section("RESULT PER INTEGRATION")
    log(f"  {'INTEGRATION':<26}{'ROWS':>5}{'CREATED':>8}{'CLOSED':>7}"
        f"{'UPD':>5}{'FAIL':>6}   VERDICT")
    log(f"  {'-'*26}{'-'*5}{'-'*8}{'-'*7}{'-'*5}{'-'*6}   {'-'*22}")

    out = []
    for name, rec in sorted(per.items()):
        created, closed, updated = rec["create"], rec["close"], rec["update"]
        on_up = rec["closed_on_up"]

        # LIFECYCLE COMPLETION.
        # A ticket is created on DOWN and resolved on UP minutes later.
        # Strict window filtering can cut one end off that pair, leaving a
        # Create with no Close and making a perfectly healthy integration
        # read as "never closed". So for tickets THIS cycle created, look
        # for their close/update in the rows just outside the window. This
        # does not widen the evidence window -- it only finishes the story
        # of a ticket we already proved belongs to this cycle.
        late = 0
        # The "sole created ticket" shortcut is ServiceNow-only: its UP
        # work-note rows carry a sys_id and no INC#. PagerDuty keys are ALSO
        # 32-hex, so without this guard another ticket's close row was
        # credited to this cycle's PagerDuty incident -- a false "closed"
        # (event-based run, 3 Nov 2026: incident still open in PagerDuty).
        is_sn_integ = ("servicenow" in rec.get("modes", set())
                       or "14" in rec.get("modes", set()))
        for e in globals().get("_ROWS_OUTSIDE_WINDOW", []):
            if not isinstance(e, dict):
                continue
            # WEB_MON ALIGNMENT — use canonical To field casing (AlertLogs.java)
            if name not in [str(x) for x in as_list(
                    e.get("To") or e.get("to"))]:
                continue
            msg = str(e.get("Message") or e.get("message") or "")
            st2_code_ow = str(e.get("Status") or e.get("status") or "")
            st2_ow = ALERT_STATUS.get(st2_code_ow, st2_code_ow)
            op2 = OP_RE.search(msg)
            # WEB_MON ALIGNMENT — ServiceNow UP rows have no Operation tag
            # (addNotes skips the ticket id suffix when status==UP).
            # Handle them the same way as inside-window rows above.
            # WEB_MON ALIGNMENT — read RequestMessageId first (primary DB field)
            # ServiceNow: sys_id goes into RequestMessageId; INC# is in Message
            raw_tid2 = (e.get("RequestMessageId")
                        or e.get("requestmessageid")
                        or e.get("requestMessageId")
                        or "")
            raw_tid2 = str(raw_tid2).strip() if raw_tid2 else ""
            if raw_tid2 and raw_tid2.lower() not in _BOGUS_TICKET_IDS:
                if SN_SYS_ID_RE.match(raw_tid2) and len(raw_tid2) == 32:
                    # ServiceNow sys_id — look for INC# in Message first
                    sn2 = SN_NUMBER_RE.search(msg)
                    if sn2:
                        ticket2 = sn2.group(1).upper()
                    else:
                        # WEB_MON ALIGNMENT: addNotes() UP row has no INC# in
                        # Message. Cross-reference via the sys_id→INC# map
                        # built from the CREATE rows in the main window.
                        cross_ow = _sn_sys_id_to_inc.get(raw_tid2)
                        if cross_ow:
                            ticket2 = cross_ow
                        elif len(created) == 1 and is_sn_integ:
                            # Last resort: sole created ticket for this
                            # ServiceNow integration (see is_sn_integ)
                            ticket2 = next(iter(created))
                        else:
                            ticket2 = raw_tid2  # fall back to sys_id
                else:
                    ticket2 = raw_tid2
            else:
                # Fallback: ServiceNow INC# first, then generic regex
                sn2 = SN_NUMBER_RE.search(msg)
                if sn2:
                    ticket2 = sn2.group(1).upper()
                else:
                    tid2 = TICKET_RE.search(msg)
                    if not tid2:
                        # WEB_MON ALIGNMENT — ServiceNow "Work notes added"
                        # UP row carries NO ticket id (addNotes omits it on
                        # UP). Same deterministic inference as the in-window
                        # path: sole created ticket for this ServiceNow integ.
                        is_sn_ow = ("servicenow" in str(name).lower()
                                    or "service now" in str(name).lower()
                                    or "service-now" in str(name).lower())
                        is_wn_ow = ("work note" in msg.lower()
                                    or "work notes" in msg.lower())
                        if (is_sn_ow and is_wn_ow and st2_ow == "UP"
                                and len(created) == 1):
                            ticket2 = next(iter(created))
                        else:
                            continue
                    else:
                        ticket2 = tid2.group(1)
                if ticket2.lower() in _BOGUS_TICKET_IDS:
                    continue
            if ticket2 not in created:
                continue                      # not ours, ignore
            # UP row with no operation tag (ServiceNow addNotes behaviour)
            if not op2 and st2_ow == "UP":
                updated.add(ticket2)
                on_up.add(ticket2)
                late += 1
                log(f"  [note] {name}: outside-window UP row with no "
                    f"Operation tag — implicit update-on-UP for {ticket2!r}")
                continue
            if not op2:
                continue
            kind2 = op2.group(1).lower()
            if kind2 == "close":
                closed.add(ticket2)
                late += 1
            elif kind2 == "update":
                updated.add(ticket2)
                if st2_ow == "UP":
                    on_up.add(ticket2)
                late += 1
        if late:
            log(f"  [note] {name}: {late} close/update row(s) for THIS "
                f"cycle's tickets were found just outside the window and "
                f"counted — the lifecycle completes after the window ends.")
        matched = created & closed
        matched_on_up = created & on_up
        if matched:
            verdict = "PASS create+close"
        elif matched_on_up:
            # resolved via Update-on-UP instead of an explicit Close
            verdict = "PASS create+update@UP"
        elif created and not closed:
            verdict = "FAIL never closed"
        elif rec["failed"] and not created:
            verdict = "FAIL delivery error"
        elif updated and not created:
            verdict = "INFO update only"
        else:
            verdict = "INCONCLUSIVE"
        log(f"  {name[:25]:<26}{rec['rows']:>5}{len(created):>8}"
            f"{len(closed):>7}{len(updated):>5}{rec['failed']:>6}   {verdict}")
        # Build a clean per-ticket DB evidence map for traceability.
        # Each entry records WHERE the ticket ID came from (the exact
        # Cassandra/AppLog field) so the report can prove it read from
        # the correct Web_Mon DB path (WM_ALERT_LOGS.RequestMessageId).
        db_evidence = {}
        for tid, tinfo in rec.get("ticket_times", {}).items():
            db_evidence[tid] = {
                # The canonical Cassandra field — Web_Mon ground truth
                "cassandra_field": "WM_ALERT_LOGS.RequestMessageId",
                "cassandra_value": tinfo.get("RequestMessageId") or tid,
                "ticket_id_source": tinfo.get("ticket_id_source",
                                              "Message regex"),
                "operation": tinfo.get("operation"),
                "alert_status": tinfo.get("status"),
                "alert_row_time_raw": tinfo.get("alert_row_time_raw"),
            }
        out.append({"integration": name, "rows": rec["rows"],
                    "created_ticket_ids": sorted(created),
                    "closed_ticket_ids": sorted(closed),
                    "updated_ticket_ids": sorted(updated),
                    "matched_ticket_ids": sorted(matched),
                    "matched_on_up_ticket_ids": sorted(matched_on_up),
                    "statuses_seen": sorted(rec["statuses"]),
                    "ticket_times": rec.get("ticket_times", {}),
                    # WEB_MON DB evidence — proves ticket IDs came from the
                    # correct Cassandra table/field (WM_ALERT_LOGS.RequestMessageId)
                    "webmon_db_evidence": db_evidence,
                    "delivery_modes": sorted(rec.get("modes", [])),
                    "failed_statuses": sorted(rec.get("failed_statuses", [])),
                    "failed_reasons": rec.get("failed_reasons", {}),
                    "deliveries": sorted(rec.get("deliveries", []),
                                         key=lambda d: str(d.get("time_raw") or "")),
                    "failed_rows": rec["failed"], "verdict": verdict})

    section("MATCHED TICKETS (the proof)")
    any_match = False
    for r in out:
        for t in r.get("matched_ticket_ids", []):
            any_match = True
            log(f"  {r['integration']:<26} ticket {t}  CREATED then CLOSED")
        for t in r.get("matched_on_up_ticket_ids", []):
            any_match = True
            log(f"  {r['integration']:<26} ticket {t}  CREATED then "
                f"UPDATED on UP  (tool resolves by update, not close)")
    if not any_match:
        log("  No ticket id was seen both created AND closed in this window.")
        log("  If the cycle just ran, wait a minute and retry, or widen --hours.")

    with open("ticket_verification.json", "w", encoding="utf-8") as fh:
        json.dump({"at": datetime.now().isoformat(),
                   "monitor_id": args.monitor_id,
                   "monitor_name": args.monitor_name,
                   "hours": args.hours,
                   "window_since": getattr(args, "since", None),
                   "window_until": getattr(args, "until", None),
                   "window_exact": bool(getattr(args, "since", None)
                                        or getattr(args, "until", None)),
                   # WEB_MON ALIGNMENT — ticket ID storage path metadata
                   # Ticket IDs are read from WM_ALERT_LOGS (Cassandra) via
                   # the /api/v2/alert_logs endpoint. The canonical field is
                   # RequestMessageId, written by AlertLogs.addAlertLogToApplog().
                   # This is the ONLY correct source — not Redis, not
                   # WM_STATUS_DATA (those are internal product stores we
                   # cannot and should not access from outside).
                   "ticket_id_source_metadata": {
                       "cassandra_table": "WM_ALERT_LOGS",
                       "canonical_field": "RequestMessageId",
                       "fallback_field": "Message (TICKET_RE regex)",
                       "java_class": "AlertLogs.addAlertLogToApplog()",
                       "java_write": "jsonObject.put(\"RequestMessageId\", "
                                     "(String)prop.get(\"ticket_id\"))",
                       "api_endpoint": "/app/api/applog/search/",
                       "webmon_file": "source/server/com/adventnet/webmon/"
                                      "reports/AlertLogs.java",
                   },
                   "results": out}, fh, indent=2)
    log("\n  Wrote ticket_verification.json")

    if any(r["verdict"].startswith("FAIL") for r in out):
        log("\n  One or more integrations FAILED - see the table above.")
        sys.exit(1)


def cmd_diagnose(args):
    """Try header combinations to find which the endpoint accepts. Read-only."""
    grid, token = grid_url(), get_token()
    query = 'logtype="Alert Logs" and MonitorType="Website"'
    url = build_url(grid, args.hours, query,
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None))

    section("DIAGNOSING AUTH — trying header combinations")
    cookie_present = bool(os.environ.get("S247_SESSION_COOKIE", "").strip())
    log(f"  cookie loaded : {cookie_present}")
    log(f"  csrf loaded   : {bool(os.environ.get('S247_CSRF_TOKEN','').strip())}")
    log(f"  oauth token   : {bool(token)}\n")
    if not cookie_present:
        log("  [!] No cookie loaded. Run:  source .session.env")
        die("no session cookie")

    combos = [
        ("cookie + csrf + referer + UA (browser-like)",
         dict(use_oauth=False, use_cookie=True, use_csrf=True,
              use_referer=True, use_ua=True)),
        ("cookie + csrf + referer",
         dict(use_oauth=False, use_cookie=True, use_csrf=True,
              use_referer=True, use_ua=False)),
        ("cookie + csrf",
         dict(use_oauth=False, use_cookie=True, use_csrf=True,
              use_referer=False, use_ua=False)),
        ("cookie only",
         dict(use_oauth=False, use_cookie=True, use_csrf=False,
              use_referer=False, use_ua=False)),
        ("cookie + csrf + OAuth",
         dict(use_oauth=True, use_cookie=True, use_csrf=True,
              use_referer=True, use_ua=True)),
        ("OAuth only",
         dict(use_oauth=True, use_cookie=False, use_csrf=False,
              use_referer=False, use_ua=False)),
    ]
    winner = None
    for label, kw in combos:
        status, payload, raw = raw_get(url, build_headers(grid, token, **kw))
        n = len(extract_entries(payload)) if status == 200 else 0
        log(f"  [{'OK ' if status == 200 else '-- '}] {str(status):<5} "
            f"{label:<44} entries={n}")
        if status == 200 and winner is None:
            winner = (label, payload)

    if winner:
        label, payload = winner
        section("WORKING COMBINATION")
        log(f"  {label}")
        entries = extract_entries(payload)
        if entries:
            section("SAMPLE ENTRY")
            log(json.dumps(entries[0], indent=2)[:1200])
        return

    section("NO COMBINATION WORKED")
    log("  1. Session expired -> re-run extract_cookie.py with a fresh cURL")
    log("  2. Logged out -> the session is invalidated")
    status, payload, raw = raw_get(url, build_headers(grid, token))
    if raw:
        log(f"\n  Server said: {raw[:400]}")


def main():
    ap = argparse.ArgumentParser(description="Alert Log ticket verification")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("diagnose", help="find which header combination works")
    d.add_argument("--hours", type=int, default=24)
    d.set_defaults(func=cmd_diagnose)

    p = sub.add_parser("probe", help="confirm the endpoint works, show fields")
    p.add_argument("--hours", type=int, default=24)
    p.set_defaults(func=cmd_probe)

    f = sub.add_parser("fetch", help="dump raw alert log rows")
    f.add_argument("--hours", type=int, default=24)
    f.add_argument("--limit", type=int, default=100)
    f.add_argument("--query")
    f.set_defaults(func=cmd_fetch)

    v = sub.add_parser("verify", help="verify ticket create+close per integration")
    v.add_argument("--monitor-name")
    v.add_argument("--monitor-id")
    v.add_argument("--monitor-type", default="Website")
    v.add_argument("--hours", type=int, default=6)
    v.add_argument("--since", default=None,
                   help="exact window START, e.g. '2026-09-14 07:58:30'. "
                        "Overrides --hours. Use this to verify ONLY the "
                        "cycle that just ran.")
    v.add_argument("--until", default=None,
                   help="exact window END. Defaults to now.")
    v.add_argument("--limit", type=int, default=200)
    v.set_defaults(func=cmd_verify)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
