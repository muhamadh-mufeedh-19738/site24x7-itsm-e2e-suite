#!/usr/bin/env python3
"""
nt_lib.py - building blocks for the Notification Template (NT) pipeline.

  S247      Site24x7 calls: the web API (/app/api, session cookie) for
            templates, profiles and integrations; the OAuth API (/api) for
            monitors and threshold profiles.
  build_config()   builds config_json exactly like the template form does
            (dynamic-form-template.component.ts submitData +
            tpt-notification-template-form prepareTemplateConfigForApi).
  Tools     read tickets back INSIDE each ITSM tool: ServiceNow (incident,
            em_event, em_alert, work notes), SDP OD (request, notes),
            HaloITSM (ticket, actions), Freshservice (ticket, conversations).

Never prints a secret. Everything comes from the environment that itsm.py
builds for the chosen ACCOUNT and GRID.
"""
import base64
import html
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import integration_setup as IS
import stage2b_cycle as S2
import stage3_verify as S3

UTC = timezone.utc
STATE_CODE = {"down": 0, "up": 1, "trouble": 2, "critical": 3}
CODE_STATE = {v: k for k, v in STATE_CODE.items()}
# Response-time thresholds (trouble ms, critical ms, down ms) per wanted
# state - the same values stage2c_events.py has used since 3 Nov.
RT = {"down": (1, 2, 3), "critical": (1, 2, 60000),
      "trouble": (1, 60000, 60000), "up": (30000, 60000, 60000)}


def ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def now_utc():
    return datetime.now(UTC)


def iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def http(url, headers=None, data=None, method="GET", timeout=60):
    """(status, json-or-None, raw-text). Never raises."""
    body = None
    h = dict(headers or {})
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode()
            h.setdefault("Content-Type", "application/json")
        elif isinstance(data, bytes):
            body = data
        else:
            body = str(data).encode()
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx()) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, (json.loads(raw) if raw.strip() else {}), raw
            except ValueError:
                return r.status, None, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, (json.loads(raw) if raw.strip() else {}), raw
        except ValueError:
            return e.code, None, raw
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc)[:300]


def parse_ts(v):
    """UTC datetime from ServiceNow raw ('2026-11-27 13:49:34'), Halo
    ('2026-11-27T13:49:34.963') or Freshservice ('...Z'). None if unknown."""
    if not v:
        return None
    t = str(v).strip().replace("Z", "").replace(" ", "T")[:19]
    try:
        return datetime.fromisoformat(t).replace(tzinfo=UTC)
    except ValueError:
        return None


def strip_html(text):
    t = re.sub(r"(?i)<br\s*/?>", "\n", str(text or ""))
    t = re.sub(r"(?i)</(p|div|li)>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t)


# =========================================================== Site24x7 ====
class TestButtonLimiter:
    """The Test (play) button is rate limited per account (error 1115 after
    about 15 quick tests, 19 Nov). One shared gate keeps every caller at
    least GAP seconds apart; a 1115 waits and tries again (max 5)."""

    def __init__(self, gap=20):
        self.gap = gap
        self.lock = threading.Lock()
        self.last = 0.0
        self.hits_1115 = 0

    def wait_turn(self):
        with self.lock:
            delta = time.time() - self.last
            if delta < self.gap:
                time.sleep(self.gap - delta)
            self.last = time.time()


class S247:
    def __init__(self, log):
        self.log = log
        self.grid = env("S247_GRID_URL").rstrip("/")
        cookie, csrf = env("S247_SESSION_COOKIE"), env("S247_CSRF_TOKEN")
        if not (self.grid and cookie and csrf):
            raise RuntimeError("no Site24x7 session (S247_SESSION_COOKIE / "
                               "S247_CSRF_TOKEN). Run without --no-login.")
        self.web = IS.Api(self.grid, cookie, csrf)
        self._tok = None
        self._tok_at = 0
        self.limiter = TestButtonLimiter(int(env("NT_TEST_GAP", "20")))
        self._tpl_lock = threading.Lock()
        self._tpl_last = 0.0
        self.tpl_gap = float(env("NT_TEMPLATE_GAP", "3"))
        self.write_lock = threading.Lock()

    # ---------------------------------------------------------- web API
    def w(self, method, path, body=None):
        """Every call to /notification_templates is spaced out and retried:
        the server allows only a few per minute (27 Nov: 'You have exceeded
        the maximum number of requests per minute')."""
        limited = "/notification_templates" in path
        for attempt in range(7):
            if limited:
                with self._tpl_lock:
                    gap = time.time() - self._tpl_last
                    if gap < self.tpl_gap:
                        time.sleep(self.tpl_gap - gap)
                    self._tpl_last = time.time()
            c, b = self.web.call(method, path, body)
            b = b or {}
            if "maximum number of requests per minute" in str(b.get("message", "")):
                self.tpl_gap = min(self.tpl_gap * 1.5, 12)   # slow down for the rest of the run
                self.log(f"        template rate limit, waiting 65s, then 1 call per "
                         f"{self.tpl_gap:.0f}s [{attempt + 1}/6]")
                time.sleep(65)
                continue
            return c, b
        return c, b

    # -------------------------------------------------------- OAuth API
    def token(self):
        if not self._tok or time.time() - self._tok_at > 1800:
            # TOKEN_NO_CACHE: always a fresh 60-minute token, never a cached one
            # that may expire before the next renewal (Jenkins #5, 29 Nov).
            os.environ["TOKEN_NO_CACHE"] = "1"
            self._tok = S2.get_token()
            self._tok_at = time.time()
        return self._tok

    def o(self, method, path, body=None):
        c, b = S2.api(self.grid, path, self.token(), method=method, body=body)
        return c, (b or {})

    # --------------------------------------------------------- lookups
    def services(self):
        c, b = self.w("GET", "/third_party_services")
        if c != 200:
            raise RuntimeError(f"cannot list integrations (HTTP {c})")
        return [x for x in (b.get("data") or []) if x.get("service_id")]

    def templates(self):
        c, b = self.w("GET", "/notification_templates")
        return c, (b.get("data") or [])

    def template(self, tid):
        c, b = self.w("GET", f"/notification_templates/{tid}")
        d = b.get("data") or {}
        if isinstance(d, list):
            d = next((x for x in d if str(x.get("template_id")) == str(tid)),
                     d[0] if d else {})
        cj = d.get("config_json")
        if isinstance(cj, str):
            try:
                d["config_json"] = json.loads(cj)
            except ValueError:
                pass
        return c, d, b

    def template_details(self, svc, resource_val, template_service=None):
        body = {"template_type": "ThirdParty", "defaultFieldsFetch": True,
                "resourceVal": resource_val}
        if template_service:
            body["templateServiceId"] = template_service
        c, b = self.w("POST", "/template_details", body)
        d = b.get("data")
        return c, (d if isinstance(d, dict) else {}), b

    def fetch_templates(self, svc):
        c, b = self.w("POST", "/integration/fetch_templates",
                      {"serviceId": svc, "params": {}})
        d = b.get("data")
        if isinstance(d, dict):
            d = d.get("data")
        return c, (d or []), b

    # ------------------------------------------------------- templates
    def add_template(self, body):
        with self.write_lock:
            t0 = time.time()
            c, b = self.w("POST", "/notification_templates", body)
            return c, b, round(time.time() - t0, 1)

    def edit_template(self, tid, body):
        with self.write_lock:
            t0 = time.time()
            c, b = self.w("PUT", f"/notification_templates/{tid}", body)
            return c, b, round(time.time() - t0, 1)

    def delete_template(self, tid):
        c, b = self.w("DELETE", f"/notification_templates/{tid}")
        return c, b

    def test_button(self, svc, tid):
        """PUT .../template_trigger_test/{svc}/{tid} - the play button.
        Returns (http, data-dict, whole-body)."""
        b = {}
        for attempt in range(6):
            self.limiter.wait_turn()
            c, b = self.w("PUT", f"/integration/thirdparty_service/"
                          f"template_trigger_test/{svc}/{tid}", {})
            if str(b.get("error_code")) == "1115":
                self.limiter.hits_1115 += 1
                self.log(f"        test button limit (1115), waiting 60s "
                         f"[{attempt + 1}/5]")
                time.sleep(60)
                continue
            d = b.get("data") if isinstance(b.get("data"), dict) else {}
            return c, d, b
        return c, {}, b

    # -------------------------------------------- notification profiles
    def profile(self, pid):
        c, b = self.w("GET", f"/notification_profiles/{pid}")
        return c, (b.get("data") or {})

    def profiles(self):
        c, b = self.w("GET", "/notification_profiles")
        return b.get("data") or []

    @staticmethod
    def _profile_body(p):
        """The server refuses 'outside_business_hours' at ANY level (1005)."""
        def strip(o):
            if isinstance(o, dict):
                return {k: strip(v) for k, v in o.items() if k != "outside_business_hours"}
            if isinstance(o, list):
                return [strip(x) for x in o]
            return o
        body = strip(json.loads(json.dumps(p)))
        for k in ("profile_id", "is_default"):
            body.pop(k, None)
        return body

    def save_profile(self, pid, p, templates=None, every_event=None):
        body = self._profile_body(p)
        # The server answers 500 "Invalid data" when these are empty (27 Nov).
        if not body.get("alert_configuration"):
            body["alert_configuration"] = [{"notification_medium": [1],
                                            "business_hours_id": "-1", "status": -1}]
        if not body.get("notification_delay_configuration"):
            body["notification_delay_configuration"] = [{"notification_delay": 1,
                                                         "business_hours_id": "-1", "status": 0}]
        if templates is not None:
            body["notificationTemplates"] = [str(t) for t in templates]
        if every_event is not None:
            body["alert_setting"] = 1 if every_event else 0
            body["event_based_alert"] = bool(every_event)
        if pid:
            c, b = self.w("PUT", f"/notification_profiles/{pid}", body)
        else:
            c, b = self.w("POST", "/notification_profiles", body)
        return c, b

    # ----------------------------------------------------------- monitors
    def monitor(self, mid):
        c, b = self.o("GET", f"/api/monitors/{mid}")
        return c, (b.get("data") or {})

    def put_monitor(self, mid, body):
        return self.o("PUT", f"/api/monitors/{mid}", body)

    def status(self, mid):
        return S2.monitor_status(self.grid, self.token(), mid)

    def poll_now(self, mid):
        self.o("GET", f"/api/monitor/poll_now/{mid}")

    def set_rt(self, pid, state):
        """Point the monitor's own threshold profile at `state`."""
        trouble, critical, down = RT[state]
        c, b = self.o("GET", f"/api/threshold_profiles/{pid}")
        prof = b.get("data") or {}
        if not prof:
            return False, f"threshold profile {pid} unreadable (HTTP {c})"
        body = json.loads(json.dumps(prof))
        body.pop("profile_id", None)

        def rule(sev, value):
            return {"severity": sev, "comparison_operator": 1, "strategy": 1,
                    "value": value, "polls_check": 1}
        body["response_time_threshold"] = {"primary": [
            rule(2, trouble), rule(3, critical), rule(0, down)]}
        c, b = self.o("PUT", f"/api/threshold_profiles/{pid}", body)
        return c in (200, 201), f"HTTP {c}"

    def wait_state(self, mid, state, max_wait=480):
        want = STATE_CODE[state]
        waited, last = 0, None
        self.poll_now(mid)
        while waited <= max_wait:
            st = self.status(mid)
            last = CODE_STATE.get(st, str(st))
            if st == want:
                return True, last, waited
            if waited and waited % 60 == 0:
                self.poll_now(mid)
            time.sleep(15)
            waited += 15
        return False, last, waited

    # ---------------------------------------------------------- alert log
    def alert_log(self, mid, since_dt):
        """Rows of this monitor since since_dt: [{to, status, message, t}]."""
        hours = max(1, int((now_utc() - since_dt).total_seconds() // 3600) + 1)
        url = S3.build_url(self.grid, hours, f'logtype="Alert Logs" and monitorid="{mid}"',
                           page="1-200")
        st, js, raw = http(url, headers=self.web.h)
        rows = []
        for r in S3.extract_entries(js):
            if str(r.get("monitorid")) != str(mid):
                continue
            try:
                t = datetime.fromtimestamp(int(r.get("_zl_timestamp")) / 1000, UTC)
            except (TypeError, ValueError):
                continue
            if t < since_dt - timedelta(seconds=30):
                continue
            to = r.get("to")
            rows.append({"to": to[0] if isinstance(to, list) and to else str(to),
                         "status": str(r.get("status")),
                         "message": str(r.get("message") or ""),
                         "t": t})
        return rows

    # ---------------------------------------------------------- audit log
    def audit_rows(self, resource_id, since_dt):
        """Audit log rows of one item (template id) since since_dt:
        [{action: Create / Update / Delete, name, type, t}]."""
        hours = max(1, int((now_utc() - since_dt).total_seconds() // 3600) + 1)
        url = S3.build_url(self.grid, hours,
                           f'logtype="Audit logs" and ResourceId="{resource_id}"', page="1-100")
        st, js, raw = http(url, headers=self.web.h)
        rows = []
        for r in S3.extract_entries(js):
            if str(r.get("resourceid")) != str(resource_id):
                continue
            try:
                t = datetime.fromtimestamp(int(r.get("_zl_timestamp")) / 1000, UTC)
            except (TypeError, ValueError):
                continue
            if t < since_dt - timedelta(seconds=60):
                continue
            rows.append({"action": str(r.get("action") or ""), "name": str(r.get("resourcename") or ""),
                         "type": str(r.get("type") or ""), "t": t})
        return sorted(rows, key=lambda x: x["t"])


# ===================================================== config builder ====
def _field_entry(f, value):
    e = {"type": f.get("type"), "value": value}
    if f.get("sendAs") is not None:
        e["sendAs"] = f.get("sendAs")
    return e


def mapping_row(group, status, outputs):
    """One customFields row the way the form builds it.
    outputs: {assocFieldName: value} for every output column."""
    row = {}
    for a in group.get("associatedFields") or []:
        n = a.get("name")
        if n == "Attribute":
            row[n] = {"label": "Attribute", "type": a.get("type"), "value": "status"}
        elif n == "status_value":
            row[n] = {"label": "Value", "type": a.get("type"), "value": status}
        else:
            v = outputs.get(n)
            if v is None and a.get("allowedValues"):
                v = a["allowedValues"][0].get("value")
            ent = {"type": a.get("type"), "value": v}
            if a.get("sendAs") is not None:
                ent["sendAs"] = a.get("sendAs")
            row[n] = ent
    return row


def build_config(details, default_values, mapping=None, additional=None,
                 hidden_template=None, itsm_type=None, custom_default=None):
    """config_json exactly as the form submits it.

    default_values : {field: value}  (empty values are left out, like the form)
    mapping        : {group: [(status, {output: value}), ...]}
    additional     : {field: value}  (additionalFields)
    hidden_template: (sdp/halo template id, name) - the form's hidden 'template'
    """
    by_name = {f["name"]: f for f in details.get("defaultFields") or []}
    cfg = {"defaultFields": {}, "additionalFields": {}, "customFields": {},
           "hiddenFields": {}}
    for k, v in (default_values or {}).items():
        if v is None or v == "" or v == []:
            continue
        f = by_name.get(k)
        if not f:
            raise KeyError(f"field {k!r} is not on this form")
        cfg["defaultFields"][k] = _field_entry(f, v)
    add_by = {f["name"]: f for f in details.get("additionalFields") or []}
    for k, v in (additional or {}).items():
        f = add_by.get(k, {"type": "String", "sendAs": {"field": "name",
                                                         "type": "String"}})
        cfg["additionalFields"][k] = _field_entry(f, v)
    groups = {g["name"]: g for g in details.get("customFields") or []}
    for gname, rows in (mapping or {}).items():
        g = groups.get(gname)
        if not g:
            raise KeyError(f"mapping group {gname!r} is not on this form")
        cfg["customFields"][gname] = [mapping_row(g, s, out) for s, out in rows]
    if hidden_template:
        tid, tname = hidden_template
        if str(itsm_type) == "43":
            cfg["hiddenFields"]["tickettype_id"] = {"value": int(tid),
                                                    "type": "Integer"}
        elif str(itsm_type) == "4":
            cfg["hiddenFields"]["template"] = {"value": tname,
                                               "type": "JSONObject"}
    if custom_default:
        cfg["customDefaultFields"] = custom_default
    return cfg


def allowed(details, field):
    for sec in ("defaultFields", "additionalFields"):
        for f in details.get(sec) or []:
            if f.get("name") == field:
                return f.get("allowedValues") or []
    return []


def leaf_values(options):
    """Halo nests options in 'children'; only leaves can be chosen."""
    out = []
    for o in options or []:
        if o.get("children"):
            out.extend(leaf_values(o["children"]))
        elif "value" in o:
            out.append(o)
    return out


def group_outputs(details, group):
    for g in details.get("customFields") or []:
        if g["name"] == group:
            return [a for a in g.get("associatedFields") or []
                    if a.get("name") not in ("Attribute", "status_value",
                                             "attribute_groups")]
    return []


# ============================================================ matching ===
def norm(v):
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v)).strip().lower()


def candidates(v):
    """Every scalar a ticket field can show for one value."""
    if isinstance(v, dict):
        out = []
        for k in ("name", "id", "email_id", "value", "display_value", "label"):
            if k in v and v[k] is not None and not isinstance(v[k], (dict, list)):
                out.append(norm(v[k]))
        return out
    if isinstance(v, list):
        out = []
        for x in v:
            out.extend(candidates(x))
        return out
    return [norm(v)]


def same(ticket_value, expected, label=None):
    got = candidates(ticket_value)
    for e in (expected, label):
        if e is None or e == "":
            continue
        if norm(e) in got:
            return True
        # ServiceNow display "2 - Medium" vs value "2"; Halo "A>B>C" paths
        if any(g.split(" - ")[0] == norm(e) for g in got):
            return True
        if any(norm(e).split(">")[-1] == g.split(">")[-1] for g in got):
            return True
    return False


PLACEHOLDER = re.compile(r"\$(?:\{[^}]+\}|[A-Z][A-Z0-9_]{2,})")


def text_issues(text, plain_expected=True):
    """Problems a ticket text must not have (sheet NT_SDP_028, NT_SNOW_014,
    NT_SNOW_015, NT_EVT_008, NT_FS_030)."""
    t = str(text or "")
    issues = []
    left = sorted(set(PLACEHOLDER.findall(t)))
    if left:
        issues.append("placeholders not replaced: " + ", ".join(left[:8]))
    if re.search(r"&(quot|amp|#34|#39|lt|gt);", t):
        issues.append("HTML codes shown (e.g. &quot;)")
    if re.search(r"\[\{\s*\"?name\"?\s*[=:]", t):
        issues.append("JSON wrapper shown ([{name=...}])")
    if re.search(r"\[\"\d{1,3}(\.\d{1,3}){3}\"\]", t):
        issues.append("IPv4 shown inside [\"...\"]")
    if plain_expected and re.search(r"(?i)<br\s*/?>|</?(p|div|b|span)>", t):
        issues.append("HTML tags shown (<br/> etc.)")
    return issues


# =============================================================== tools ===
class ToolError(Exception):
    pass


class Tool:
    key = ""
    name = ""

    def configured(self):
        return False

    def connect(self):
        return False, "not implemented"

    def find(self, marker, since):
        """Tickets created since `since` whose title contains marker."""
        return []

    def ticket(self, tid):
        return {}

    def notes(self, tid):
        return []

    def is_closed(self, t):
        return False


class ServiceNow(Tool):
    key, name = "snow", "ServiceNow"

    def __init__(self):
        self.url = env("SNOW_URL").rstrip("/")
        u, p = env("SNOW_USER"), env("SNOW_PASSWORD")
        self.h = {"Authorization": "Basic " + base64.b64encode(
            f"{u}:{p}".encode()).decode(), "Accept": "application/json"}
        self.ok = bool(self.url and u and p)

    def configured(self):
        return self.ok

    def _get(self, path):
        st, js, raw = http(self.url + path, headers=self.h)
        if "hibernat" in (raw or "")[:3000].lower():
            # a sleeping developer instance answers 200 with an HTML page
            raise ToolError("ServiceNow instance is hibernating - wake it up at developer.servicenow.com")
        if st != 200:
            raise ToolError(f"ServiceNow HTTP {st}: {raw[:160]}")
        return (js or {}).get("result")

    def connect(self):
        try:
            self._get("/api/now/table/incident?sysparm_limit=1")
            return True, "incident table readable"
        except ToolError as e:
            if "hibernat" in str(e).lower():
                return False, "ServiceNow instance is hibernating - wake it up"
            return False, str(e)

    @staticmethod
    def _ago(since):
        mins = max(1, int((now_utc() - since).total_seconds() // 60) + 2)
        return f"javascript:gs.minutesAgoStart({mins})"

    def find(self, marker, since, table="incident", field="short_description"):
        q = urllib.parse.quote(f"{field}LIKE{marker}^sys_created_on>="
                               f"{self._ago(since)}^ORDERBYsys_created_on")
        return self._get(f"/api/now/table/{table}?sysparm_query={q}"
                         f"&sysparm_limit=500") or []

    def find_events(self, marker, since):
        q = urllib.parse.quote(f"descriptionLIKE{marker}^ORresourceLIKE{marker}"
                               f"^ORnodeLIKE{marker}^sys_created_on>="
                               f"{self._ago(since)}^ORDERBYsys_created_on")
        return self._get(f"/api/now/table/em_event?sysparm_query={q}"
                         f"&sysparm_limit=500") or []

    def alert(self, sys_id):
        r = self._get(f"/api/now/table/em_alert/{sys_id}") if sys_id else None
        return r or {}

    def incidents_for(self, monitor_name, since):
        q = urllib.parse.quote(f"short_descriptionLIKE{monitor_name}^"
                               f"sys_created_on>={self._ago(since)}")
        return self._get(f"/api/now/table/incident?sysparm_query={q}"
                         f"&sysparm_limit=50") or []

    def ticket(self, sys_id):
        return self._get(f"/api/now/table/incident/{sys_id}") or {}

    def notes(self, sys_id):
        q = urllib.parse.quote(f"element_id={sys_id}^element=work_notes"
                               f"^ORelement=comments^ORDERBYsys_created_on")
        rows = self._get(f"/api/now/table/sys_journal_field?sysparm_query={q}"
                         f"&sysparm_limit=50") or []
        return [{"text": r.get("value", ""), "at": r.get("sys_created_on"),
                 "ts": parse_ts(r.get("sys_created_on"))} for r in rows]

    def is_closed(self, t):
        return str(t.get("state")) in ("6", "7", "8")

    def ref(self, t):
        return t.get("number") or t.get("sys_id")


class SDP(Tool):
    key, name = "sdp", "SDP OD"

    def __init__(self):
        self.portal = env("SDP_PORTAL")
        self.cid, self.sec = env("SDP_CLIENT_ID"), env("SDP_CLIENT_SECRET")
        self.rt = env("SDP_REFRESH_TOKEN")
        self.acc = env("SDP_ACCOUNTS_URL", "https://accounts.zoho.com").rstrip("/")
        self.api = env("SDP_API_URL", "https://sdpondemand.manageengine.com").rstrip("/")
        self.tok, self.tok_at = None, 0

    def configured(self):
        return bool(self.cid and self.sec and self.rt)

    def _h(self):
        if not self.tok or time.time() - self.tok_at > 2400:
            st, js, raw = http(f"{self.acc}/oauth/v2/token", method="POST",
                               data=urllib.parse.urlencode({
                                   "grant_type": "refresh_token",
                                   "client_id": self.cid, "client_secret": self.sec,
                                   "refresh_token": self.rt}),
                               headers={"Content-Type":
                                        "application/x-www-form-urlencoded"})
            if not (js or {}).get("access_token"):
                raise ToolError(f"SDP OD token failed (HTTP {st})")
            self.tok, self.tok_at = js["access_token"], time.time()
        return {"Authorization": f"Zoho-oauthtoken {self.tok}",
                "Accept": "application/vnd.manageengine.sdp.v3+json"}

    def _base(self):
        return (f"{self.api}/app/{self.portal}/api/v3" if self.portal
                else f"{self.api}/api/v3")

    def _get(self, path, params=None):
        url = self._base() + path
        if params:
            url += "?input_data=" + urllib.parse.quote(json.dumps(params))
        st, js, raw = http(url, headers=self._h())
        if st != 200:
            raise ToolError(f"SDP OD HTTP {st}: {raw[:160]}")
        return js or {}

    def connect(self):
        try:
            self._get("/requests", {"list_info": {"row_count": 1}})
            return True, "requests readable"
        except ToolError as e:
            return False, str(e)

    def find(self, marker, since):
        rows = []
        for start in (1, 101, 201):        # a sweep makes ~70 requests with one marker
            crit = {"list_info": {"row_count": 100, "start_index": start,
                                  "sort_field": "created_time", "sort_order": "desc",
                                  "search_criteria": [{"field": "subject",
                                                       "condition": "contains",
                                                       "value": marker}]}}
            js = self._get("/requests", crit)
            got = js.get("requests") or []
            rows += got
            if not (js.get("list_info") or {}).get("has_more_rows"):
                break
        out = []
        for r in rows:
            ms = int(((r.get("created_time") or {}).get("value")) or 0)
            if ms and datetime.fromtimestamp(ms / 1000, UTC) >= since - timedelta(seconds=60):
                out.append(r)
        return list(reversed(out))

    def ticket(self, rid):
        return self._get(f"/requests/{rid}").get("request") or {}

    def notes(self, rid):
        rows = self._get(f"/requests/{rid}/notes").get("notes") or []
        out = []
        for n in rows:
            nid = n.get("id")
            try:
                full = self._get(f"/requests/{rid}/notes/{nid}").get("note") or n
            except ToolError:
                full = n
            ms = int(((full.get("created_time") or {}).get("value")) or 0)
            out.append({"text": strip_html(full.get("description", "")),
                        "at": (full.get("created_time") or {}).get("display_value"),
                        "ts": datetime.fromtimestamp(ms / 1000, UTC) if ms else None})
        return sorted(out, key=lambda n: n["ts"] or datetime.min.replace(tzinfo=UTC))

    def resolution(self, rid):
        """Resolution text of a request ('' when there is none)."""
        try:
            r = self._get(f"/requests/{rid}/resolutions").get("resolution") or {}
        except ToolError as e:
            if "HTTP 404" in str(e):
                return ""
            raise
        return str(r.get("content") or "")

    def is_closed(self, t):
        return norm((t.get("status") or {}).get("name")) in ("closed", "resolved")

    def ref(self, t):
        return t.get("display_id") or t.get("id")


class Halo(Tool):
    key, name = "halo", "HaloITSM"

    def __init__(self):
        self.url = env("HALO_URL").rstrip("/")
        self.key_ = env("HALO_API_KEY")
        self.cid, self.sec = env("HALO_CLIENT_ID"), env("HALO_CLIENT_SECRET")
        self.tenant = env("HALO_TENANT")
        self.tok = None

    def configured(self):
        return bool(self.url and (self.key_ or (self.cid and self.sec)))

    def _h(self):
        if self.key_:
            return {"Accept": "application/json", "X-Halo-Api-Key": self.key_}
        if not self.tok:
            u = f"{self.url}/auth/token"
            if self.tenant:
                u += "?tenant=" + urllib.parse.quote(self.tenant)
            st, js, raw = http(u, method="POST", data=urllib.parse.urlencode({
                "grant_type": "client_credentials", "client_id": self.cid,
                "client_secret": self.sec, "scope": "all"}),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
            if not (js or {}).get("access_token"):
                raise ToolError(f"Halo token failed (HTTP {st})")
            self.tok = js["access_token"]
        return {"Accept": "application/json", "Authorization": f"Bearer {self.tok}"}

    def _get(self, path):
        st, js, raw = http(self.url + "/api" + path, headers=self._h())
        if st != 200:
            raise ToolError(f"Halo HTTP {st}: {raw[:160]}")
        return js

    def connect(self):
        try:
            self._get("/Tickets?count=1")
            return True, "tickets readable"
        except ToolError as e:
            return False, str(e)

    def find(self, marker, since):
        rows = []
        for page in range(1, 6):           # a sweep makes ~90 tickets with one marker
            js = self._get("/Tickets?search=" + urllib.parse.quote(marker) +
                           f"&order=id&orderdesc=true&pageinate=true&page_size=100&page_no={page}") or {}
            got = js.get("tickets") or []
            rows += got
            if len(got) < 100:
                break
        out = []
        for t in rows:
            if marker not in str(t.get("summary")):
                continue
            try:
                d = datetime.fromisoformat(str(t.get("dateoccurred"))[:19]).replace(tzinfo=UTC)
            except ValueError:
                d = now_utc()
            if d >= since - timedelta(minutes=15):
                out.append(t)
        return sorted(out, key=lambda x: int(x.get("id") or 0))

    def ticket(self, tid):
        return self._get(f"/Tickets/{tid}?includedetails=true") or {}

    def notes(self, tid):
        js = self._get(f"/Actions?ticket_id={tid}&count=50") or {}
        out = [{"text": strip_html(a.get("note") or a.get("note_html") or ""),
                "at": a.get("datetime"), "ts": parse_ts(a.get("datetime"))}
               for a in js.get("actions") or []]
        return sorted(out, key=lambda n: n["ts"] or datetime.min.replace(tzinfo=UTC))

    def is_closed(self, t):
        return str(t.get("status_id")) in ("9", "8") or bool(t.get("closed"))

    def ref(self, t):
        return t.get("id")


class Freshservice(Tool):
    key, name = "fs", "Freshservice"

    def __init__(self):
        self.url = env("FRESHSERVICE_URL").rstrip("/")
        k = env("FRESHSERVICE_API_KEY")
        self.h = {"Authorization": "Basic " + base64.b64encode(
            f"{k}:X".encode()).decode(), "Accept": "application/json"}
        self.ok = bool(self.url and k)

    def configured(self):
        return self.ok

    def _get(self, path):
        st, js, raw = http(self.url + "/api/v2" + path, headers=self.h)
        if st != 200:
            raise ToolError(f"Freshservice HTTP {st}: {raw[:160]}")
        return js or {}

    def connect(self):
        try:
            self._get("/tickets?per_page=1")
            return True, "tickets readable"
        except ToolError as e:
            return False, str(e)

    def find(self, marker, since):
        stamp = iso(since - timedelta(minutes=2))
        out = []
        for page in range(1, 8):
            js = self._get(f"/tickets?updated_since={stamp}&per_page=100"
                           f"&order_type=desc&page={page}")
            rows = js.get("tickets") or []
            out += [t for t in rows if marker in str(t.get("subject"))]
            if len(rows) < 100:
                break
        return sorted(out, key=lambda x: int(x.get("id") or 0))

    def ticket(self, tid):
        return self._get(f"/tickets/{tid}").get("ticket") or {}

    def notes(self, tid):
        js = self._get(f"/tickets/{tid}/conversations")
        out = [{"text": c.get("body_text") or strip_html(c.get("body")),
                "at": c.get("created_at"), "ts": parse_ts(c.get("created_at"))}
               for c in js.get("conversations") or []]
        return sorted(out, key=lambda n: n["ts"] or datetime.min.replace(tzinfo=UTC))

    def is_closed(self, t):
        return str(t.get("status")) in ("4", "5")

    def ref(self, t):
        return t.get("id")

    def agents(self, active=True):
        out, page = [], 1
        while page < 10:
            js = self._get(f"/agents?per_page=100&page={page}&active={'true' if active else 'false'}")
            rows = js.get("agents") or []
            out += rows
            if len(rows) < 100:
                break
            page += 1
        return out

    def groups(self):
        return self._get("/groups?per_page=100").get("groups") or []

    def requester_email(self, rid):
        """E-mail of a ticket's requester (a requester or an agent)."""
        for path, key in ((f"/requesters/{rid}", "requester"), (f"/agents/{rid}", "agent")):
            try:
                d = self._get(path).get(key) or {}
            except ToolError:
                continue
            e = d.get("primary_email") or d.get("email")
            if e:
                return str(e)
        return None

    def form_fields(self):
        return self._get("/ticket_form_fields").get("ticket_fields") or []


class Glpi(Tool):
    """GLPI legacy REST API (apirest.php): App-Token + user token -> session."""
    key, name = "glpi", "GLPI"

    def __init__(self):
        u = env("GLPI_URL").rstrip("/")
        self.base = u if "apirest.php" in u else (u + "/apirest.php" if u else "")
        self.app, self.user = env("GLPI_APP_TOKEN"), env("GLPI_USER_TOKEN")
        self.sess = None

    def configured(self):
        return bool(self.base and self.app and self.user)

    def _h(self):
        if not self.sess:
            st, js, raw = http(self.base + "/initSession", headers={
                "App-Token": self.app, "Authorization": "user_token " + self.user})
            if not (js or {}).get("session_token"):
                raise ToolError(f"GLPI login failed (HTTP {st}): {raw[:120]}")
            self.sess = js["session_token"]
        return {"App-Token": self.app, "Session-Token": self.sess}

    def _get(self, path):
        st, js, raw = http(self.base + path, headers=self._h())
        if st == 401:
            self.sess = None
            st, js, raw = http(self.base + path, headers=self._h())
        if st not in (200, 206):
            raise ToolError(f"GLPI HTTP {st}: {raw[:160]}")
        return js

    def connect(self):
        try:
            self._get("/Ticket?range=0-0")
            return True, "tickets readable"
        except ToolError as e:
            return False, str(e)

    def find(self, marker, since):
        rows = self._get("/Ticket?range=0-199&order=DESC") or []
        out = []
        for t in rows if isinstance(rows, list) else []:
            if marker not in str(t.get("name")):
                continue
            d = parse_ts(t.get("date"))
            if d is None or d >= since - timedelta(minutes=2):
                out.append(t)
        return sorted(out, key=lambda x: int(x.get("id") or 0))

    def ticket(self, tid):
        t = self._get(f"/Ticket/{tid}") or {}
        if isinstance(t, dict) and t.get("content"):
            t["content"] = html.unescape(str(t["content"]))
        return t

    def notes(self, tid):
        out = []
        for sub in ("ITILFollowup", "ITILSolution"):
            try:
                rows = self._get(f"/Ticket/{tid}/{sub}") or []
            except ToolError:
                rows = []
            for n in rows if isinstance(rows, list) else []:
                out.append({"text": strip_html(html.unescape(str(n.get("content") or ""))),
                            "at": n.get("date"), "ts": parse_ts(n.get("date_creation") or n.get("date"))})
        return sorted(out, key=lambda n: n["ts"] or datetime.min.replace(tzinfo=UTC))

    def is_closed(self, t):
        return str(t.get("status")) in ("5", "6")

    def ref(self, t):
        return t.get("id")
