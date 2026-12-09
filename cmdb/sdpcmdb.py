"""
sdpcmdb.py - read / hand-delete CIs in ServiceDesk Plus Cloud CMDB (v3 API).

Uses the account's SDP OAuth values in accounts/<acct>/.itsm.env:
  SDP_CMDB_REFRESH_TOKEN (optional, else SDP_REFRESH_TOKEN), SDP_CLIENT_ID,
  SDP_CLIENT_SECRET, SDP_ACCOUNTS_URL, SDP_API_URL, SDP_PORTAL
The token needs scope SDPOnDemand.cmdb.ALL (plus requests.ALL for tickets).
Secrets are never printed.
"""
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

CI_TYPE = {"URL": "ci_application", "PING": "ci_ping", "PORT": "ci_port", "SERVER": "ci_server", "SMTP": "ci_smtp"}
ACCEPT = "application/vnd.manageengine.sdp.v3+json"


class SdpBlocked(Exception):
    pass


class Sdp:
    def __init__(self, env):
        miss = [k for k in ("SDP_CLIENT_ID", "SDP_CLIENT_SECRET", "SDP_PORTAL") if not env.get(k)]
        if miss:
            raise SdpBlocked("SDP values missing in .itsm.env: " + ", ".join(miss))
        self.env = env
        self.rt = env.get("SDP_CMDB_REFRESH_TOKEN") or env.get("SDP_REFRESH_TOKEN")
        self.acc = (env.get("SDP_ACCOUNTS_URL") or "https://accounts.zoho.com").rstrip("/")
        self.base = (env.get("SDP_API_URL") or "https://sdpondemand.manageengine.com").rstrip("/") + "/app/" + env["SDP_PORTAL"]
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.tok, self.tok_t, self.scope = None, 0, ""

    def _token(self):
        if self.tok and time.time() - self.tok_t < 2700:
            return self.tok
        data = urllib.parse.urlencode({"grant_type": "refresh_token", "client_id": self.env["SDP_CLIENT_ID"],
                                       "client_secret": self.env["SDP_CLIENT_SECRET"], "refresh_token": self.rt}).encode()
        try:
            with urllib.request.urlopen(self.acc + "/oauth/v2/token", data, context=self.ctx, timeout=30) as r:
                js = json.load(r)
        except Exception as e:  # noqa: BLE001
            raise SdpBlocked(f"SDP token refresh failed: {str(e)[:120]}")
        if not js.get("access_token"):
            raise SdpBlocked(f"SDP token refresh refused: {js.get('error')}")
        self.tok, self.tok_t, self.scope = js["access_token"], time.time(), js.get("scope", "")
        return self.tok

    def call(self, method, path, input_data=None):
        url = self.base + path
        if input_data is not None:
            url += ("&" if "?" in url else "?") + "input_data=" + urllib.parse.quote(json.dumps(input_data))
        req = urllib.request.Request(url, method=method, headers={
            "Authorization": "Zoho-oauthtoken " + self._token(), "Accept": ACCEPT})
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=60) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"_raw": raw[:200]}

    def check_access(self):
        c, b = self.call("GET", "/api/v3/cmdb/ci_application", {"list_info": {"row_count": 1}})
        if c == 401:
            raise SdpBlocked("SDP token cannot read CMDB (HTTP 401). Generate a new grant with scope "
                             "SDPOnDemand.cmdb.ALL,SDPOnDemand.requests.ALL and run save_sdp_grant.py")
        if c != 200:
            raise SdpBlocked(f"SDP CMDB read failed HTTP {c}: {str(b)[:150]}")
        return True

    def find(self, kind, name):
        """All CIs of this monitor kind whose name equals `name` (case-insensitive). Full details."""
        t = CI_TYPE[kind]
        c, b = self.call("GET", f"/api/v3/cmdb/{t}", {"list_info": {"row_count": 50, "search_fields": {"name": name}}})
        if c != 200:
            return {"error": f"HTTP {c}"}
        rows = [x for x in b.get(t, []) if (x.get("name") or "").strip().lower() == name.strip().lower()]
        out = []
        for r in rows:
            c2, d = self.call("GET", f"/api/v3/cmdb/{t}/{r['id']}")
            out.append(d.get(t, r) if c2 == 200 else r)
        return {"type": t, "cis": out}

    def by_monitor_id(self, kind, mid, rows=200):
        """CIs of this type that carry txt_monitor_id = mid (types that have that field)."""
        t = CI_TYPE[kind]
        hits = []
        for start in (1, 101):
            c, b = self.call("GET", f"/api/v3/cmdb/{t}", {"list_info": {"row_count": 100, "start_index": start,
                                                                     "sort_field": "created_time", "sort_order": "desc"}})
            if c != 200:
                break
            for x in b.get(t, []):
                if str((x.get("ci_attributes") or {}).get("txt_monitor_id") or "") == str(mid):
                    hits.append(x)
            if not (b.get("list_info") or {}).get("has_more_rows"):
                break
        return hits

    def delete(self, kind, ci_id):
        return self.call("DELETE", f"/api/v3/cmdb/{CI_TYPE[kind]}/{ci_id}")


def state_name(ci):
    st = ci.get("state")
    return st.get("name") if isinstance(st, dict) else st
