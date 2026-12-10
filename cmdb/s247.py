"""
s247.py - Site24x7 calls for the CMDB tests, using the suite's saved session.
"""
import copy
import json
import os
import sys
import time
import urllib.error
import urllib.request

SUITE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SUITE)
import integration_setup as I  # noqa: E402
import stage3_verify as S3  # noqa: E402

CMDB_KEYS = ("cmdb_integration", "cmdb_selection_type", "monitor_types", "action_on_suspension",
             "action_on_deletion", "ci_fields_on_suspension", "ci_fields_on_deletion", "associate_ci_id")


SNOW_NAME = "QA CMDB ServiceNow"  # the CMDB job's own ServiceNow integration (no tickets: is_incident_api 3 = None)
HALO_NAME = "QA CMDB Halo"        # the CMDB job's own HaloITSM integration
SNOW_DROP = ("service_id", "service_status", "is_edit_allowed")
# The job's own integration per tool: type id, API path, name, extra values when created.
OWN = {"servicenow": {"type": "11", "path": "service_now", "name": SNOW_NAME, "extra": {"is_incident_api": 3}},
       "halo": {"type": "43", "path": "halo_itsm", "name": HALO_NAME, "extra": {}}}
# Halo has no suspension action (security-json-rest-api.xml template haloITSM): never send these keys
HALO_NO_KEYS = ("action_on_suspension", "ci_fields_on_suspension", "ci_fields_on_deletion")


class S247:
    def __init__(self, account, grid_name, tool="sdpod"):
        self.account, self.grid_name, self.tool = account, grid_name, tool
        self.dir, self.grid, ck, cs = I.account_ctx(account, grid_name)
        self.api = I.Api(self.grid, ck, cs)
        self.use = None  # name of the integration under test when it is not our own one (Test existing)

    def call(self, method, path, body=None):
        if path.startswith("/app/api"):
            path = path[len("/app/api"):]
        return self.api.call(method, path, body)

    # ---------------- the integration under test ----------------
    # Both tools are returned in one shape: {"service_id", "name", "details": {... CMDB keys ...}}.
    # SDP OD keeps the CMDB keys under "details"; ServiceNow keeps them at the top level.
    def tool_services(self):
        c, b = self.call("GET", "/third_party_services")
        return [x for x in (b.get("data") or []) if str(x.get("type")) == OWN[self.tool]["type"]] if c == 200 else []

    def sdpod(self):
        if self.tool == "sdpod":
            c, b = self.call("GET", "/integration/sdpod")
            d = (b.get("data") or {}) if c == 200 else None
            if d:
                d["name"] = "ServiceDesk Plus Cloud"
            return d
        o = OWN[self.tool]
        name = self.use or o["name"]
        own = [x for x in self.tool_services() if x.get("name") == name]
        if not own:
            return None
        c, b = self.call("GET", f"/integration/{o['path']}/{own[0]['service_id']}")
        d = (b.get("data") or {}) if c == 200 else {}
        return {"service_id": str(own[0]["service_id"]), "name": name, "details": d} if d else None

    def use_existing_cmdb(self):
        """Test existing: when our own integration does not sync CMDB, test the one that does.
        Halo allows CMDB on only ONE Halo integration per account (09 Dec: "HALO CMDB Sanity").
        Returns the name used, or None. Reads only, changes nothing."""
        mine = self.sdpod()
        if mine and mine["details"].get("cmdb_integration") is True:
            return None
        o = OWN[self.tool]
        for x in self.tool_services():
            c, b = self.call("GET", f"/integration/{o['path']}/{x['service_id']}")
            if c == 200 and (b.get("data") or {}).get("cmdb_integration") is True:
                self.use = x.get("name")
                return self.use
        return None

    def own_create(self, env=None):
        """Add the job's own integration (QA CMDB ServiceNow / QA CMDB Halo): same instance and credential
        profile as an existing integration of the tool, one suspended alert monitor, CMDB off.
        Returns (service_id or None, message)."""
        o = OWN[self.tool]
        d = self.source(self._host(env.get(self.URL_KEY[self.tool][1])) if env else None)
        if not d:
            return None, f"no {o['path']} integration in this account uses the instance our login reads - nothing to copy"
        body = {k: v for k, v in d.items() if k not in SNOW_DROP + ("type", "monitors", "alert_tags_id")}
        for k in CMDB_KEYS + ("cmdb_service_id", "cmdb_add", "cmdb_suspended_config"):
            body.pop(k, None)
        # The server needs at least one alert monitor. Use a SUSPENDED one (it never alerts), and ticket
        # type None (is_incident_api 3): ServiceNow.java:261-269 builds a ticket URL only for 1 and 2.
        c, b = self.call("GET", "/monitors")
        sus = [m for m in (b.get("data") or []) if m.get("state") == 5] if c == 200 else []
        sus.sort(key=lambda m: m.get("type") != "URL")
        if not sus:
            return None, "no suspended monitor to attach (the server needs one alert monitor; a suspended one never alerts)"
        body.update({"name": o["name"], "selection_type": 2, "monitors": [sus[0]["monitor_id"]]})
        body.update(o["extra"])
        c, b = self.call("POST", f"/integration/{o['path']}", body)
        sid = ((b or {}).get("data") or {}).get("service_id")
        return (str(sid) if sid else None), f"HTTP {c} {(b or {}).get('message', '')}"

    # The checker can only read the instance our saved login is for (SNOW_URL / HALO_URL in .itsm.env).
    URL_KEY = {"servicenow": ("instance_url", "SNOW_URL"), "halo": ("url", "HALO_URL")}

    def _host(self, u):
        return (u or "").split("//")[-1].split("/")[0].lower()

    def own_instance_check(self, env, fix=False):
        """Own integration must point at the instance our login reads. fix=True (Re-add full run): re-point it
        to the instance + credential profile of another integration of this tool that uses that instance."""
        key, ekey = self.URL_KEY[self.tool]
        want = self._host(env.get(ekey))
        d = self.sdpod()
        have = self._host(d["details"].get(key))
        if have == want:
            return True, f"{d['name']} uses {have} - the instance our login reads"
        if not fix:
            return False, (f"{d['name']} sends to {have}, but our {self.tool} login ({ekey}) is for {want}: the CIs "
                           f"could not be checked. Choose Re-add (full run) to point it at {want}.")
        src = self.source(want)
        if not src:
            return False, f"no {self.tool} integration in this account uses {want} to copy the credential from"
        det = dict(d["details"])
        det[key], det["credential_profile_id"] = src[key], src["credential_profile_id"]
        if "credential_type" in src:
            det["credential_type"] = src["credential_type"]
        c, m = self.put_details(det)
        now_host = self._host((self.sdpod() or {}).get("details", {}).get(key))
        return now_host == want, f"{d['name']} re-pointed {have} -> {now_host} (HTTP {c} {m})"

    def source(self, host=None):
        """Another integration of this tool (to copy instance + credential from), preferring `host`."""
        o = OWN[self.tool]
        key = self.URL_KEY[self.tool][0]
        rows = []
        for x in self.tool_services():
            if x.get("name") == o["name"]:
                continue
            c, b = self.call("GET", f"/integration/{o['path']}/{x['service_id']}")
            if c == 200 and b.get("data"):
                rows.append(b["data"])
        rows.sort(key=lambda d: self._host(d.get(key)) != (host or ""))
        if host:
            rows = [d for d in rows if self._host(d.get(key)) == host]
        return rows[0] if rows else None

    def stored(self):
        d = (self.sdpod() or {}).get("details") or {}
        return {k: d.get(k, "<absent>") for k in CMDB_KEYS}

    def put_details(self, det):
        d = self.sdpod()
        if self.tool == "sdpod":
            body = {k: v for k, v in d.items() if k not in ("details", "service_id", "name")}
            body["type"] = 4
            body["details"] = det
            c, r = self.call("PUT", f"/integration/sdpod/{d['service_id']}", body)
            return c, (r or {}).get("message")
        body = {k: v for k, v in det.items() if k not in SNOW_DROP}
        if self.tool == "halo":
            body = {k: v for k, v in body.items() if k not in HALO_NO_KEYS}
        c, r = self.call("PUT", f"/integration/{OWN[self.tool]['path']}/{d['service_id']}", body)
        return c, (r or {}).get("message")

    def other_halo_cmdb_off(self):
        """Halo allows CMDB on only ONE Halo integration per account (09 Dec: save refused, "HALO CMDB Sanity
        already syncs CMDB"). Re-add on our own Halo integration first switches CMDB OFF on the other one.
        Its settings are saved to a backup file first; it is NOT switched back on (user decision 09 Dec).
        Returns [(name, http, message, backup file)]."""
        o, done = OWN["halo"], []
        for x in self.tool_services():
            if x.get("name") == o["name"]:
                continue
            c, b = self.call("GET", f"/integration/{o['path']}/{x['service_id']}")
            det = (b.get("data") or {}) if c == 200 else {}
            if det.get("cmdb_integration") is not True:
                continue
            bk = os.path.join(self.dir, f"cmdb_backup_{x['service_id']}_{time.strftime('%Y%m%d_%H%M')}.json")
            with open(bk, "w") as f:
                json.dump(det, f, indent=1)
            body = {k: v for k, v in det.items() if k not in SNOW_DROP and k not in HALO_NO_KEYS}
            body["cmdb_integration"] = False
            c, r = self.call("PUT", f"/integration/{o['path']}/{x['service_id']}", body)
            done.append((x.get("name"), c, (r or {}).get("message"), bk))
        return done

    def set_cmdb(self, cfg):
        """cfg: {"S":0|1|3,"D":0|1|3,"sv":state,"dv":state} or {"raw":{...}}; plus optional "extra"."""
        det = copy.deepcopy(self.sdpod()["details"])
        if self.tool == "halo" and "raw" not in cfg:
            # Halo step 1: only CMDB on; its deletion values (0/1/2) get their own rounds later
            det["cmdb_integration"] = True
            det.update(cfg.get("extra", {}))
            code, msg = self.put_details(det)
            return {"http": code, "message": msg, "stored": self.stored()}
        for k in ("action_on_suspension", "action_on_deletion", "ci_fields_on_suspension", "ci_fields_on_deletion"):
            det.pop(k, None)
        det["cmdb_integration"] = True
        if "raw" in cfg:
            det.update(cfg["raw"])
        else:
            det["action_on_suspension"], det["action_on_deletion"] = cfg["S"], cfg["D"]
            if cfg["S"] == 3:
                det["ci_fields_on_suspension"] = [{"name": "state", "value": cfg["sv"]}]
            if cfg["D"] == 3:
                det["ci_fields_on_deletion"] = [{"name": "state", "value": cfg["dv"]}]
        det.update(cfg.get("extra", {}))
        code, msg = self.put_details(det)
        return {"http": code, "message": msg, "stored": self.stored()}

    # ---------------- monitors ----------------
    def defaults(self):
        """Profiles new test monitors are created with (first usable of each)."""
        out = {}
        for key, path, idf, namef in (("location_profile_id", "/location_profiles", "profile_id", "profile_name"),
                                      ("notification_profile_id", "/notification_profiles", "profile_id", "profile_name"),
                                      ("user_group_ids", "/user_groups", "user_group_id", "display_name")):
            c, b = self.call("GET", path)
            rows = [r for r in ((b.get("data") or []) if c == 200 else []) if r.get(idf)]
            # only a profile named "Default ..." - never a test profile from other suites
            pick = next((r for r in rows if (r.get(namef) or "").lower().startswith("default")), None)
            if key == "location_profile_id" and not pick:  # location profiles are named after regions
                pick = next((r for r in rows if r.get(namef) in ("India", "Asia Pacific")), rows[0] if rows else None)
            if key == "user_group_ids" and not pick and rows:
                pick = rows[0]
            if pick:
                out[key] = [pick[idf]] if key == "user_group_ids" else pick[idf]
        c, b = self.call("GET", "/threshold_profiles")
        th = {}
        for r in (b.get("data") or []) if c == 200 else []:
            t = r.get("type")
            nm = (r.get("profile_name") or "").lower()
            # only a profile whose name starts with "Default" (e.g. never the 3 ms "Response Time" one)
            if t in ("URL", "PING", "PORT") and nm.startswith("default") and t not in th:
                th[t] = r.get("profile_id")
        if "PORT" not in th:  # port monitors need a threshold profile (portmonitor.xml:174, mandatory)
            th["PORT"] = self.port_threshold()
        out["thresholds"] = th
        return out

    PORT_TP = "CMDB AUTO PORT"

    def port_threshold(self):
        """Our own PORT threshold profile, used only by the CMDB AUTO port monitors.
        09 Dec: automation has no PORT profile at all, so port monitors were refused ("Parameter missing").
        Reused by name; existing profiles are never changed."""
        c, b = self.call("GET", "/threshold_profiles")
        for r in (b.get("data") or []) if c == 200 else []:
            if r.get("profile_name") == self.PORT_TP:
                return r.get("profile_id")
        c, b = self.call("POST", "/threshold_profiles",
                         {"profile_name": self.PORT_TP, "type": "PORT", "profile_type": 1, "down_location_threshold": 1})
        return (b.get("data") or {}).get("profile_id") if c in (200, 201) else None

    def create(self, kind, name, host, base):
        b = {"display_name": name, "type": kind, "check_frequency": "15", "timeout": 10,
             "location_profile_id": base.get("location_profile_id"),
             "notification_profile_id": base.get("notification_profile_id"),
             "user_group_ids": base.get("user_group_ids"),
             "threshold_profile_id": base["thresholds"].get(kind)}
        b = {k: v for k, v in b.items() if v is not None}  # missing profile -> account default
        if kind == "URL":
            b.update(website=f"https://{host}", http_method="G", use_ipv6=False, follow_redirect=True, ip_type=0)
        elif kind == "PING":
            b.update(host_name=host, use_ipv6=False)
        elif kind == "PORT":
            b.update(host_name=host, port=443, use_ssl=False, ip_type=0)
        c, r = self.call("POST", "/monitors", b)
        if c not in (200, 201):
            return None, f"HTTP {c} {r.get('message')}"
        return r["data"]["monitor_id"], None

    def monitor(self, mid):
        c, r = self.call("GET", f"/monitors/{mid}")
        return (r.get("data") or {}) if c == 200 else None

    def edit(self, mid, **changes):
        cur = self.monitor(mid)
        if cur is None:
            return 404, "monitor not found"
        body = {k: v for k, v in cur.items() if k not in ("monitor_id", "state", "created_time")}
        body.update(changes)
        c, r = self.call("PUT", f"/monitors/{mid}", body)
        return c, r.get("message")

    def action(self, verb, mid):
        if verb == "suspend":
            c, r = self.call("PUT", f"/monitors/suspend/{mid}")
        elif verb == "activate":
            c, r = self.call("PUT", f"/monitors/activate/{mid}")
        elif verb == "delete":
            c, r = self.call("DELETE", f"/monitors/{mid}")
        else:
            raise ValueError(verb)
        return c, r.get("message")

    def bulk(self, verb, kind, mids):
        t = {"bulk_activate": 6, "bulk_suspend": 7, "bulk_delete": 8}[verb]
        c, r = self.call("PUT", "/monitors/bulk_action", {"bulk_action_type": t, "type": kind, "monitors": mids})
        return c, r.get("message")

    def tag(self, name, value):
        """Create (or reuse) a tag; returns tag_id."""
        c, b = self.call("GET", "/tags")
        for t in (b.get("data") or []) if c == 200 else []:
            if t.get("tag_name") == name and str(t.get("tag_value")) == str(value):
                return t["tag_id"]
        c, b = self.call("POST", "/tags", {"tag_name": name, "tag_value": value, "tag_color": "#3d8adb"})
        return (b.get("data") or {}).get("tag_id") if c in (200, 201) else None

    # ---------------- app logs (CMDB_SYNC summary) ----------------
    def cmdb_applog(self, t_from, t_to):
        hours = max(1, int((time.time() - t_from) / 3600) + 1)
        url = S3.build_url(self.grid, hours, 'logtype="s247integrationlog" and requesttype="CMDB_SYNC"')
        try:
            req = urllib.request.Request(url, headers=self.api.h)
            with urllib.request.urlopen(req, context=self.api.ctx, timeout=60) as r:
                docs = (json.load(r).get("data") or {}).get("docs") or []
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}"}
        out = []
        for d in docs:
            ts = int(d.get("_zl_timestamp") or 0) / 1000
            if t_from <= ts <= t_to + 60:
                out.append({"time": time.strftime("%H:%M:%S", time.localtime(ts)), "message": d.get("message"),
                            "integration": d.get("integrationname"), "account": d.get("accountid")})
        return {"entries": out}

    def account_id(self):
        """The id CMDB logs use as user= (accountid in the integration app log, else id prefix)."""
        r = self.cmdb_applog(time.time() - 30 * 86400, time.time())
        for e in r.get("entries") or []:
            if e.get("account"):
                return str(e["account"])
        c, b = self.call("GET", "/users")
        rows = (b.get("data") or []) if c == 200 else []
        return rows[0]["user_id"][:8] if rows else None
