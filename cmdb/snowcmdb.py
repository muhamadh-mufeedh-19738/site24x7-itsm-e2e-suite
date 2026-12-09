"""
snowcmdb.py - read Site24x7 CIs in ServiceNow (Table API), shaped like the SDP CIs so the
same field checks (fields.py) work for both tools.

Uses the account's ServiceNow login in accounts/<acct>/.itsm.env: SNOW_URL, SNOW_USER, SNOW_PASSWORD.

Where Site24x7 writes CIs in ServiceNow (web_mon ServicenowCmdb.java):
  * every CI is a row of a class under cmdb_ci named u_cmdb_ci_<type> (getServicenowTableCiTypeName, :1236)
  * website monitors -> u_cmdb_ci_application, named by host; ping -> u_cmdb_ci_ping with u_monitor_id
  * suspend / delete with "Change status" write "Monitor is suspended" / "Monitor has been deleted"
    on the mapped status field, else on `comments` (CMDBUtil.java:182, CMDBEnabledApp.java:81)
"""
import base64
import json
import urllib.error
import urllib.parse
import urllib.request

# ServiceNow column -> the SDP-style name fields.py compares
FIELD_MAP = {"u_monitor_id": "txt_monitor_id", "u_hostname": "txt_hostname", "u_fqdn": "txt_fqdn",
             "u_ipv4": "txt_ipv4", "u_ipv4_address": "txt_ipv4", "u_port": "txt_port",
             "u_monitor_tags": "txt_monitor_tags", "u_monitor_group_tags": "txt_monitor_group_tags",
             "u_location": "txt_location"}
ID_TABLES = {"PING": ["u_cmdb_ci_ping"], "PORT": ["u_cmdb_ci_port", "u_cmdb_ci_ping"], "URL": []}


class SnowBlocked(Exception):
    """ServiceNow CMDB cannot be read (no login, hibernating instance, no rights)."""


class Snow:
    name = "ServiceNow"

    def __init__(self, env):
        miss = [k for k in ("SNOW_URL", "SNOW_USER", "SNOW_PASSWORD") if not env.get(k)]
        if miss:
            raise SnowBlocked("ServiceNow values missing in .itsm.env: " + ", ".join(miss))
        self.base = env["SNOW_URL"].rstrip("/")
        raw = f'{env["SNOW_USER"]}:{env["SNOW_PASSWORD"]}'.encode()
        self.auth = "Basic " + base64.b64encode(raw).decode()

    def call(self, method, path):
        req = urllib.request.Request(self.base + path, method=method,
                                     headers={"Authorization": self.auth, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"_raw": raw[:200]}
        except (urllib.error.URLError, OSError) as e:
            return 0, {"_raw": str(e)[:200]}
        try:
            return 200, (json.loads(raw) if raw.strip() else {})
        except ValueError:  # a sleeping developer instance answers with an HTML page
            return 200, {"_raw": raw[:200], "_html": True}

    def check_access(self):
        c, b = self.call("GET", "/api/now/table/cmdb_ci?sysparm_limit=1&sysparm_fields=sys_id")
        if c == 200 and b.get("_html"):
            raise SnowBlocked("ServiceNow instance is hibernating or asks for a login - wake it at developer.servicenow.com")
        if c == 401:
            raise SnowBlocked("ServiceNow login refused (HTTP 401) - check SNOW_USER / SNOW_PASSWORD")
        if c != 200:
            raise SnowBlocked(f"ServiceNow CMDB read failed HTTP {c}: {str(b)[:150]}")
        return True

    def _rows(self, table, query, limit=50):
        q = urllib.parse.urlencode({"sysparm_query": query, "sysparm_limit": limit, "sysparm_exclude_reference_link": "true"})
        c, b = self.call("GET", f"/api/now/table/{table}?{q}")
        if c != 200 or b.get("_html"):
            return None
        return b.get("result") or []

    def shape(self, rec):
        """A ServiceNow record in the SDP shape: id, name, state, ci_attributes."""
        attrs = {}
        for k, v in rec.items():
            if k in FIELD_MAP and v not in (None, ""):
                attrs[FIELD_MAP[k]] = v
        return {"id": rec.get("sys_id"), "name": rec.get("name"), "class": rec.get("sys_class_name"),
                "created": rec.get("sys_created_on"),
                "state": (rec.get("comments") or "").strip() or None, "ci_attributes": attrs,
                "raw": {k: v for k, v in rec.items() if k.startswith("u_") or k in ("comments", "operational_status", "install_status")}}

    def find(self, kind, name):
        """All Site24x7 CIs (any u_cmdb_ci_* class) whose name equals `name`. Full records."""
        # newest first: a website CI has no Monitor ID, so an older CI with the same host
        # (an earlier run, or another account on this shared instance) must not be read first
        rows = self._rows("cmdb_ci", f"name={name}^sys_class_nameSTARTSWITHu_cmdb_ci^ORDERBYDESCsys_created_on")
        if rows is None:
            return {"error": "ServiceNow CMDB read failed"}
        out = []
        for r in rows:
            full = self._rows(r["sys_class_name"], f"sys_id={r['sys_id']}", 1) or [r]
            out.append(self.shape(full[0]))
        return {"type": ",".join(sorted({r["sys_class_name"] for r in rows})) or "-", "cis": out}

    def by_monitor_id(self, kind, mid, rows=200):
        hits = []
        for t in ID_TABLES.get(kind, []):
            for r in self._rows(t, f"u_monitor_id={mid}", rows) or []:
                hits.append(self.shape(r))
        return hits

    def delete(self, kind, ci_id):
        return self.call("DELETE", f"/api/now/table/cmdb_ci/{ci_id}")

    def state(self, ci):
        return ci.get("state")
