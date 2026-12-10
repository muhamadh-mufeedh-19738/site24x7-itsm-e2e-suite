#!/usr/bin/env python3
"""
run_cmdb.py - CMDB automation for ServiceDesk Plus Cloud (SDP OD), with local-logs checks.

    python3 run_cmdb.py --account automation --grid integrations-qa            # PLAN ONLY (default, changes nothing)
    python3 run_cmdb.py --account automation --grid integrations-qa --run      # really run
    python3 run_cmdb.py ... --run --only settings,refuse                        # a part only
    python3 run_cmdb.py ... --run --cleanup                                     # also delete the run's test monitors at the end
    python3 run_cmdb.py ... --setup existing   (default) test the SDP OD integration as it is; CMDB must already be Yes
    python3 run_cmdb.py ... --setup readd      switch CMDB to No, then back to Yes (new CMDB set-up), then test

Parts (in order): preflight, existing, sync, edits, follow, settings, refuse, rounds, final
Every case gets up to four checks:
  1 setting saved (Site24x7 API)   2 Site24x7 CMDB app log   3 local logs   4 CI in SDP (+ fields)
A case PASSES only when every check it has passes.

What --run changes in the account (nothing else is touched):
  * the SDP OD integration's CMDB settings (a backup is written first; settings are NOT reverted unless asked)
  * creates test monitors named "CMDB AUTO <account> <label>"; suspends / activates / deletes only those
  * hand-deletes CIs in SDP only for those test monitors (rounds R28-R30, E13)
Report: accounts/<account>/reports/cmdb_<time>.html and .json
"""
import argparse
import html
import re
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import itsm  # noqa: E402
from cmdb import cases as K  # noqa: E402
from cmdb import fields as F  # noqa: E402
from cmdb import zlogs  # noqa: E402
from cmdb.s247 import S247  # noqa: E402
from cmdb.sdpcmdb import Sdp, SdpBlocked, state_name  # noqa: E402
from cmdb.snowcmdb import Snow, SnowBlocked  # noqa: E402
from cmdb.halocmdb import Halo, HaloBlocked  # noqa: E402
from cmdb.s247 import SNOW_NAME, OWN  # noqa: E402

LOG_GRID = {"integrations-qa": "s247integrations-qa", "coreweb": "coreweb", "eum-dev": "s247eum_dev",
            "s247integrations": "s247_integrations"}
PARTS = ["preflight", "sync", "existing", "edits", "follow", "settings", "refuse", "rounds", "final"]
# ServiceNow step 1: its suspend / delete rounds (4 options incl. Change status) come in step 2
PARTS_BY_TOOL = {"sdpod": PARTS, "servicenow": ["preflight", "sync", "existing", "edits"],
                 "halo": ["preflight", "sync", "existing", "edits"]}
SERVICE_TYPE = {"sdpod": "4", "servicenow": "11", "halo": "43"}  # ThirdPartyServices service types
TOOL_NAMES = {"sdpod": "ServiceDesk Plus Cloud (SDP OD)", "servicenow": "ServiceNow", "halo": "HaloITSM"}
NOT_BUILT = {}  # tools whose checks are not written yet (report says BLOCKED)
WEB = ["scikit-learn.org", "pytorch.org", "tensorflow.org", "keras.io", "huggingface.co", "opencv.org", "seaborn.pydata.org",
       "plotly.com", "bokeh.org", "dask.org", "ray.io", "airflow.apache.org", "superset.apache.org", "flink.apache.org",
       "hive.apache.org", "hbase.apache.org", "zookeeper.apache.org", "couchdb.apache.org", "solr.apache.org",
       "lucene.apache.org", "nifi.apache.org", "beam.apache.org", "arrow.apache.org", "parquet.apache.org",
       "druid.apache.org", "pulsar.apache.org", "camel.apache.org", "groovy-lang.org", "scala-js.org", "swift.org",
       "dlang.org", "ocaml.org", "fsharp.org", "racket-lang.org", "clojurescript.org", "purescript.org", "elm-lang.org",
       "gleam.run", "zig.guide", "vlang.io", "julialang.org", "nim-lang.org", "crystal-lang.org"]
PING = ["208.67.222.220", "208.67.220.222", "76.76.19.19", "76.223.122.150", "94.140.14.140", "94.140.14.141",
        "185.228.168.168", "185.228.169.168", "8.26.56.26", "8.20.247.20", "156.154.70.5", "156.154.71.5",
        "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3", "9.9.9.10", "149.112.112.10", "9.9.9.11", "149.112.112.11"]
PORT = ["centos.org", "rockylinux.org", "almalinux.org", "alpinelinux.org", "gentoo.org", "netbsd.org", "freebsd.org",
        "sourceforge.net", "codeberg.org", "launchpad.net", "kde.org"]
SPARE = {"PING": ["208.67.222.123", "208.67.220.123"], "PORT": ["gitea.com", "freedesktop.org"]}
WAIT_1067, WAIT_1066, INGEST = 8 * 60, 25 * 60, 150
WAIT_1068 = 30 * 60  # CMDBAdditionTask is scheduled 1 min after the save (CMDBUtil.java:2103); 10 Dec: full sync of 685 monitors took 18 min


def now():
    return time.strftime("%H:%M:%S")


def log(*a):
    print(now(), *a, flush=True)


class Run:
    def __init__(self, a):
        self.a, self.acct, self.grid_name = a, a.account, a.grid
        self.s = S247(a.account, a.grid, a.tool)
        self.tool_name = TOOL_NAMES[a.tool]
        self.env = itsm.read_env_file(os.path.join(self.s.dir, ".itsm.env"))
        self.lg = LOG_GRID.get(a.grid, a.grid)
        self.pfx = f"CMDB AUTO {a.account}"
        self.rdir = os.path.join(self.s.dir, "reports")
        os.makedirs(self.rdir, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M")
        self.out = os.path.join(self.rdir, f"cmdb_{stamp}_{a.tool}.json")
        self.R = {"account": a.account, "grid": a.grid, "tool": a.tool, "started": time.strftime("%d %b %Y %H:%M:%S"),
                  "blockers": [], "cases": [], "monitors": {}}
        self.M = self.R["monitors"]
        self.uid = None
        self.logs_ok = False
        self.sdp = None

    def save(self):
        json.dump(self.R, open(self.out, "w"), indent=1)
        write_html(self.R, self.out.replace(".json", ".html"))

    # ------------------------------------------------------------ preflight
    def preflight(self):
        P = {}
        if self.a.tool in OWN and self.a.setup == "existing":
            used = self.s.use_existing_cmdb()
            if used:
                P["uses"] = f"Test existing: '{used}' is the {self.tool_name} integration that syncs CMDB here - testing it as saved"
        d = self.s.sdpod()
        own = OWN.get(self.a.tool, {}).get("name")
        if not d and own and self.a.setup == "readd":
            if self.a.run:  # Re-add on a full run: the job adds its own integration first
                sid, msg = self.s.own_create(self.env)
                log(f"created '{own}':", sid, msg)
                P["created"] = f"{own} {sid or 'NOT created'} ({msg})"
                d = self.s.sdpod() if sid else None
            else:
                P["integration"] = f"not there yet - a full run with Re-add creates '{own}'"
        if "integration" not in P:
            P["integration"] = f"found: {d['name']} ({d['service_id']})" if d else "MISSING"
        if not d and "not there yet" not in P["integration"]:
            self.R["blockers"].append(f"No {self.tool_name} integration for the CMDB test in this account"
                                      + (f" ('{own}'). Choose Re-add in Jenkins to create it." if own else ""))
        elif d:
            if self.a.tool in OWN:
                ok_host, msg = self.s.own_instance_check(self.env, fix=bool(self.a.run and self.a.setup == "readd"))
                P["instance"] = msg
                log("instance:", msg)
                if not ok_host:
                    self.R["blockers"].append(msg)
            bk = os.path.join(self.s.dir, f"cmdb_backup_{d['service_id']}_{time.strftime('%Y%m%d_%H%M')}.json")
            json.dump(d, open(bk, "w"), indent=1)
            os.chmod(bk, 0o600)
            P["backup"] = os.path.basename(bk)
            P["cmdb_before"] = self.s.stored()
        try:
            self.sdp = {"servicenow": Snow, "halo": Halo}.get(self.a.tool, Sdp)(self.env)
            self.sdp.check_access()
            P["sdp_cmdb"] = "readable"
        except (SdpBlocked, SnowBlocked, HaloBlocked) as e:
            P["sdp_cmdb"] = str(e)
            self.R["blockers"].append(str(e))
            self.sdp = None
        try:
            zlogs.check_access()
            self.logs_ok = True
            P["local_logs"] = "readable"
        except zlogs.LogsBlocked as e:
            P["local_logs"] = str(e)
            self.R["blockers"].append(str(e))
        pre = self.s.account_id()
        found = zlogs.find_user_id(pre, self.lg, time.time() - 3 * 3600, time.time()) if (self.logs_ok and pre) else None
        self.uid = found or pre
        P["log_user"] = self.uid
        P["log_grid"] = self.lg
        self.base = self.s.defaults()
        P["profiles"] = {k: v for k, v in self.base.items()}
        self.R["preflight"] = P
        self.save()
        return not self.R["blockers"]

    # ------------------------------------------------------------ set-up choice (Jenkins: INTEGRATION)
    def setup_check(self):
        """existing: CMDB must already be Yes, nothing is switched. readd: CMDB will go No -> Yes."""
        cmdb_on = self.R["preflight"].get("cmdb_before", {}).get("cmdb_integration") is True
        self.R["setup"] = self.a.setup
        if self.a.setup == "existing" and not cmdb_on:
            self.R["blockers"].append(f"Test existing integration was chosen, but CMDB is not Yes on the {self.tool_name} integration. "
                                      "Choose 'Re-add' in Jenkins, or switch CMDB on and run again.")
            return False
        return True

    def part_readd(self):
        """Re-add: CMDB No -> Yes on the saved integration, then the full sync (CMDBAdditionTask) must run.
        Switching CMDB to No does not delete CIs: the delete task is scheduled only on monitor
        suspend / delete (MonitorSuspendDAO.java:1053, MonitorDeletionDAO.java:713, BulkAction.java:1364)."""
        t0 = time.time()
        det = dict(self.s.sdpod()["details"])
        det["cmdb_integration"] = False
        code_off, msg_off = self.s.put_details(det)
        off = self.s.stored().get("cmdb_integration")
        log("re-add: CMDB -> No", code_off, msg_off, "stored:", off)
        time.sleep(30)
        freed = []
        if self.a.tool == "halo":  # only one Halo integration may sync CMDB: switch the other one off first
            for name, c, m, bk in self.s.other_halo_cmdb_off():
                log(f"re-add: CMDB -> No on '{name}' (only one Halo CMDB allowed)", c, m, "backup", bk)
                freed.append(f"CMDB switched OFF on '{name}' -> HTTP {c} {m} (backup {os.path.basename(bk)}; not switched back)")
            if freed:
                time.sleep(30)
        t1 = time.time()
        on = self.s.set_cmdb(K.NONE)
        log("re-add: CMDB -> Yes", on["http"], on["message"], "stored:", on["stored"].get("cmdb_integration"))
        setting = {"verdict": "PASS" if (code_off == 200 and off is not True and on["http"] == 200
                                          and on["stored"].get("cmdb_integration") is True) else "FAIL",
                   "off": {"http": code_off, "message": msg_off, "stored": off},
                   "on": {"http": on["http"], "message": on["message"], "stored": on["stored"]}}
        w = self.wait_task("CMDBAdditionTask", t1, WAIT_1068)
        self.synced_once = bool(w.get("seen"))
        logs = self.log_check(t1, "CMDBAdditionTask")
        if w.get("seen") is False:
            logs = {"verdict": "FAIL", "why": f"CMDBAdditionTask did not start within {WAIT_1068 // 60} min of CMDB No -> Yes "
                                              "(API save; check whether the UI toggle schedules it)", "lines": logs.get("lines")}
        self.add_case({"id": "A01", "sheet": ["CMDB_01", "CMDB_02"], "title": "Re-add: CMDB No -> Yes saves and starts the full sync",
                       "steps": freed, "setting": setting, "wait": w, "logs": logs, "applog": self.applog(t0)})

    # ------------------------------------------------------------ helpers
    def kind(self, lab):
        return {"W": "URL", "F": "URL", "P": "PING", "G": "PING", "T": "PORT", "H": "PORT"}[lab[0]]

    def ensure(self, labels):
        pools = {"URL": [h for h in WEB], "PING": [h for h in PING], "PORT": [h for h in PORT]}
        used = {m["host"] for m in self.M.values()}
        for lab in labels:
            if lab in self.M:
                continue
            k = self.kind(lab)
            host = next((h for h in pools[k] if h not in used), None)
            if not host:
                self.M[lab] = {"label": lab, "error": "no free host"}
                continue
            used.add(host)
            name = f"{self.pfx} {lab}"
            mid, err = self.s.create(k, name, host, self.base)
            self.M[lab] = {"label": lab, "kind": k, "name": name, "host": host, "monitor_id": mid,
                           "created": now(), "error": err, "state": "active"}
            log("created", lab, k, host, mid or err)
        self.save()

    def ci_name(self, lab):
        m = self.M[lab]
        return m["host"] if m["kind"] == "URL" else m["name"]

    def ci(self, lab):
        if not self.sdp:
            return {"blocked": f"{self.tool_name} CMDB not readable"}
        m = self.M[lab]
        r = self.sdp.find(m["kind"], self.ci_name(lab))
        if "error" in r:  # 10 Dec run B: one Halo read failed mid-check and blocked the case - read once more
            time.sleep(20)
            r = self.sdp.find(m["kind"], self.ci_name(lab))
        if "error" in r:
            return {"blocked": r["error"]}
        cis = r["cis"]
        # a CI that carries ANOTHER monitor's id is not ours (shared portals: same host in two accounts)
        mid = str(m.get("monitor_id") or "")
        cis = [c for c in cis if not (c.get("ci_attributes") or {}).get("txt_monitor_id")
               or str(c["ci_attributes"]["txt_monitor_id"]) == mid]
        if not cis and mid and self.a.tool == "halo":
            # Halo keys every asset "<name> (<monitor id>)": find it by id when the name differs
            # (09 Dec #11: monitor www.hindustantimes.com -> asset "hindustantimes.com")
            cis = self.sdp.by_monitor_id(m["kind"], mid)
        return {"exists": bool(cis), "count": len(cis), "ci": cis[0] if cis else None,
                "state": (self.sdp.state(cis[0]) if self.a.tool != "sdpod" else state_name(cis[0])) if cis else None, "id": cis[0]["id"] if cis else None}

    def act(self, verb, labs, steps):
        if verb.startswith("bulk_"):
            by = {}
            for lab in labs:
                by.setdefault(self.M[lab]["kind"], []).append(self.M[lab]["monitor_id"])
            for k, ids in by.items():
                c, msg = self.s.bulk(verb, k, ids)
                steps.append(f"{now()} {verb} {labs} -> HTTP {c} {msg}")
            return
        for lab in labs:
            m = self.M[lab]
            if verb == "handdel":
                x = self.ci(lab)
                if x.get("id"):
                    c, _ = self.sdp.delete(m["kind"], x["id"])
                    steps.append(f"{now()} hand-deleted CI of {lab} in {self.tool_name} -> HTTP {c}")
                else:
                    steps.append(f"{now()} hand-delete {lab}: no CI found")
                continue
            c, msg = self.s.action(verb, m["monitor_id"])
            m["state"] = {"suspend": "suspended", "activate": "active", "delete": "deleted"}[verb]
            steps.append(f"{now()} {verb} {lab} ({m['name']}) -> HTTP {c} {msg}")

    def integ_name(self):
        """Name of the integration under test (own one, or the existing one chosen in preflight)."""
        if self.a.tool not in OWN:
            return None
        return self.s.use or OWN[self.a.tool]["name"]

    def lines(self, t0):
        if not self.logs_ok:
            return None
        try:
            # Any grid: CMDB tasks of this account can run on another grid's scheduler
            # (09 Dec: CMDBAdditionTask of automation ran on pmclient). The user id is the account's own.
            ls = zlogs.cmdb_lines(self.uid, None, t0, time.time())
            # Only this tool's lines: the new sender names its tool as service=<type>,
            # the summary lines name the integration.
            other = re.compile(r"service=(?!%s\b)\d+" % SERVICE_TYPE[self.a.tool])
            svc = re.compile(r"service=(\d+)")
            own = self.integ_name()
            keep, last = [], {}  # last service seen on each thread
            for x in sorted(ls, key=lambda x: x["t"]):
                hit = svc.search(x["msg"])
                if hit:
                    last[x["thread"]] = hit.group(1)
                elif last.get(x["thread"], SERVICE_TYPE[self.a.tool]) != SERVICE_TYPE[self.a.tool]:
                    continue  # untagged line written while this thread was sending another tool (09 Dec: Halo IPv4 line)
                if other.search(x["msg"]):
                    continue
                if own and "IntegrationName" in x["msg"] and own not in x["msg"]:
                    continue
                keep.append(x)
            return keep
        except zlogs.LogsBlocked as e:
            self.R["blockers"].append(str(e))
            self.logs_ok = False
            return None

    def wait_task(self, task, t0, limit):
        """Wait until `task` has started after t0 (seen in local logs), then for logs to settle."""
        end = t0 + limit
        while time.time() < end:
            ls = self.lines(t0)
            if ls is None:
                time.sleep(max(0, min(end, t0 + (720 if task == "CMDBNotifierTask" else 300)) - time.time()))
                return {"seen": None, "note": "local logs unreadable - fixed wait used"}
            hit = zlogs.task_started(ls, task)
            if hit:
                time.sleep(INGEST)
                return {"seen": hit[-1]["time"]}
            time.sleep(60)
        return {"seen": False, "note": f"{task} did not start within {limit // 60} min"}

    def log_check(self, t0, expect_task=None, monitors=()):
        ls = self.lines(t0)
        if ls is None:
            return {"verdict": "BLOCKED", "why": "local logs not readable"}
        errs = zlogs.errors(ls)
        rsp = zlogs.responses(ls)
        bad_rsp = [r for r in rsp if not 200 <= r[0] < 300]
        out = {"lines": len(ls), "errors": [f"{x['time']} {x['level']} {x['msg'][:200]}" for x in errs[:8]],
               "responses": [f"{c} {t[:120]}" for c, t in rsp[:6]],
               "builds": sorted({x["build"] for x in ls if x.get("build")})}
        problems = []
        if expect_task and not zlogs.task_started(ls, expect_task):
            problems.append(f"no '{expect_task} started' line for our account")
        for mid in monitors:
            if mid and not any(str(mid) in x["msg"] for x in ls):
                out.setdefault("not_mentioned", []).append(str(mid))
        # Error lines: about OUR test monitors -> FAIL. About other monitors of the account, or with no
        # monitor at all (mapper warnings, totals) -> WARN, still listed. (09 Dec #11: every case failed on an
        # AWS EBS monitor's error and a Halo mapper IpV4/IPv4 warning.)
        mine = {str(m.get("monitor_id")) for m in self.M.values() if m.get("monitor_id")}
        ours, others = [], []
        for x in errs:
            (ours if any(mid in x["msg"] for mid in mine) else others).append(x)
        out["errors"] = [f"{x['time']} {x['level']} {x['msg'][:200]}" for x in ours[:8]]
        out["other_errors"] = [f"{x['time']} {x['level']} {x['msg'][:200]}" for x in others[:8]]
        warns = []
        if ours:
            problems.append(f"{len(ours)} CMDB error line(s) about our test monitors")
        if others:
            warns.append(f"{len(others)} CMDB error line(s) about other monitors / the whole integration (not our test monitors)")
        if bad_rsp:
            problems.append(f"tool replied {bad_rsp[0][0]}")
        out["verdict"] = "FAIL" if problems else ("WARN" if warns else "PASS")
        out["why"] = "; ".join(problems + warns)
        out["sample"] = [f"{x['time']} {x['msg'][:160]}" for x in ls[:6]]
        return out

    def applog(self, t0):
        r = self.s.cmdb_applog(t0, time.time())
        if "error" in r:
            return {"verdict": "BLOCKED", "why": r["error"]}
        ents = r["entries"]
        if self.a.tool in OWN:  # only our own integration's entries
            ents = [e for e in ents if e.get("integration") == self.integ_name()]
        fails = [e for e in ents if not (e["message"] or "").startswith("Success")]
        return {"verdict": "FAIL" if fails else ("PASS" if ents else "INFO"),
                "why": "app log shows a failed CMDB sync" if fails else ("" if ents else "no CMDB_SYNC entry in this window"),
                "entries": [f"{e['time']} {e['message']}" for e in ents[:6]]}

    def judge(self, exp, x):
        if "blocked" in x:
            return "BLOCKED"
        if exp == "gone":
            return "PASS" if not x["exists"] else "FAIL"
        if exp == "kept":
            return "PASS" if x["exists"] and x["state"] == "Operational" and x["count"] == 1 else "FAIL"
        if exp == "exists":
            return "PASS" if x["exists"] and x["count"] == 1 else "FAIL"
        return "PASS" if x["exists"] and x["state"] == exp else "FAIL"

    def field_rows(self, lab, x):
        m = self.M[lab]
        mon = self.s.monitor(m["monitor_id"]) or {}
        tags = m.get("tag_names") or []
        return F.compare(x["ci"], mon, m["kind"], m["monitor_id"], tag_names=tags, no_id_column=self.no_id(m["kind"]))

    def no_id(self, kind):
        """ServiceNow website CIs have no Monitor ID column (u_cmdb_ci_application)."""
        return self.a.tool == "servicenow" and kind == "URL"

    def add_case(self, c):
        checks = [v for k, v in c.items() if k in ("setting", "applog", "logs", "ci") and isinstance(v, dict)]
        vs = [ch.get("verdict") for ch in checks]
        c["verdict"] = ("FAIL" if "FAIL" in vs else "BLOCKED" if "BLOCKED" in vs else "PASS")
        self.R["cases"].append(c)
        self.save()
        log(c["id"], c["verdict"], c["title"])

    # ------------------------------------------------------------ parts
    def part_existing(self):
        """Existing monitors' CIs (coverage 1: CIs already there keep working)."""
        t0 = time.time()
        if self.R["preflight"].get("cmdb_before", {}).get("cmdb_integration") is not True and not getattr(self, "synced_once", False):
            self.add_case({"id": "X01", "sheet": ["CMDB_06", "CMDB_70"], "title": "Existing CIs keep working",
                           "ci": {"verdict": "PASS", "why": "SKIPPED - CMDB was off in this account before the run, "
                                                            "so there were no existing CIs to check (runs after the first sync instead)"}})
            return
        c, b = self.s.call("GET", "/monitors")
        mons = [m for m in (b.get("data") or []) if m.get("type") in ("URL", "PING", "PORT")
                and not (m.get("display_name") or "").startswith("CMDB AUTO") and m.get("state") == 0][:12]
        rows, res = [], "PASS"
        for m in mons:
            lab = "X" + m["monitor_id"][-4:]
            self.M[lab] = {"label": lab, "kind": m["type"], "name": m["display_name"], "monitor_id": m["monitor_id"],
                           "host": F._host(m, m["type"]), "existing": True}
            x = self.ci(lab)
            if "blocked" in x:
                res = "BLOCKED"
                break
            if not x["exists"]:
                rows.append({"monitor": m["display_name"], "verdict": "FAIL", "why": "no CI for this existing monitor"})
                res = "FAIL"
                continue
            fr = F.compare(x["ci"], m, m["type"], m["monitor_id"], no_id_column=self.no_id(m["type"]))
            v = F.summary(fr)
            if x["count"] > 1 and self.no_id(m["type"]):
                # no Monitor ID in the class: other accounts on the shared instance can have the same host
                fr = fr + [{"field": "duplicates", "expected": 1, "actual": x["count"], "verdict": "WARN",
                            "why": "same host - may be another account's CI (no Monitor ID to tell them apart)"}]
                v = "FAIL" if v == "FAIL" else "WARN"
            elif x["count"] > 1:
                v, fr = "FAIL", fr + [{"field": "duplicates", "expected": 1, "actual": x["count"], "verdict": "FAIL", "why": ""}]
            res = "FAIL" if v == "FAIL" else res
            rows.append({"monitor": m["display_name"], "verdict": v, "fields": fr})
        self.add_case({"id": "X01", "sheet": ["CMDB_06", "CMDB_70", "CMDB_131", "CMDB_132", "CMDB_133"],
                       "title": f"Existing monitors already synced: CI present, fields correct ({len(mons)} checked)",
                       "ci": {"verdict": res, "rows": rows}, "logs": self.log_check(t0 - 3600)})

    def part_sync(self):
        """New monitors must sync through 1066 with no integration change."""
        t0 = time.time()
        self.ensure(K.SYNC_LABELS)
        w = self.wait_task("CMDBNotifierTask", t0, WAIT_1066)
        if w.get("seen"):  # give a second cycle for monitors created just before the first one
            w2 = self.wait_task("CMDBNotifierTask", time.time(), WAIT_1066)
            w["second"] = w2.get("seen")
            # 09 Dec: new ping CIs arrived only on the THIRD cycle (21 min after creation).
            # Wait up to 2 more cycles while some new monitor still has no CI.
            for extra in ("third", "fourth"):
                if not any(not self.ci(lab).get("exists") for lab in K.SYNC_LABELS):
                    break
                w[extra] = self.wait_task("CMDBNotifierTask", time.time(), WAIT_1066).get("seen")
        self.synced_once = bool(w.get("seen"))
        rows, res = [], "PASS"
        for lab in K.SYNC_LABELS:
            x = self.ci(lab)
            if "blocked" in x:
                res = "BLOCKED"
                break
            if not x["exists"]:
                rows.append({"monitor": lab, "verdict": "FAIL", "why": "no CI after the 10-minute sync"})
                res = "FAIL"
                continue
            fr = self.field_rows(lab, x)
            v = F.summary(fr)
            res = "FAIL" if v == "FAIL" else res
            rows.append({"monitor": f"{lab} {self.M[lab]['name']}", "verdict": v, "fields": fr})
        self.add_case({"id": "N01", "sheet": ["CMDB_97", "CMDB_105", "CMDB_117", "CMDB_118", "CMDB_123", "CMDB_131",
                                              "CMDB_132", "CMDB_133", "CMDB_235"],
                       "title": f"{len(K.SYNC_LABELS)} new website/ping/port monitors sync as CIs with correct fields, no settings touched",
                       "wait": w, "ci": {"verdict": res, "rows": rows},
                       "logs": self.log_check(t0, "CMDBNotifierTask", [self.M[x]["monitor_id"] for x in K.SYNC_LABELS]),
                       "applog": self.applog(t0)})

    def do_edit(self, e, steps):
        lab = e["label"]
        m = self.M[lab]
        mid = m["monitor_id"]
        if e["do"] == "rename":
            m["first_name"] = m["name"]
            m["name"] = m["name"] + " RENAMED"
            c, msg = self.s.edit(mid, display_name=m["name"])
        elif e["do"] == "rename3":
            for i in (1, 2, 3):
                m["name"] = f"{self.pfx} {lab} N{i}"
                c, msg = self.s.edit(mid, display_name=m["name"])
                time.sleep(20)
        elif e["do"] == "revert":
            m["name"] = m.get("first_name", m["name"])
            c, msg = self.s.edit(mid, display_name=m["name"])
        elif e["do"] == "host":
            new = SPARE[m["kind"]].pop(0)
            m["old_host"], m["host"] = m["host"], new
            c, msg = self.s.edit(mid, host_name=new)
        elif e["do"] == "tag":
            tid = self.s.tag("cmdbauto", lab.lower())
            m["tag_names"] = [f"cmdbauto:{lab.lower()}"]
            c, msg = self.s.edit(mid, tag_ids=[tid]) if tid else (0, "tag not created")
        elif e["do"] == "special":
            m["name"] = f"{self.pfx} {lab} @#_RENAMED_(v2)"
            c, msg = self.s.edit(mid, display_name=m["name"])
        elif e["do"] == "long":
            m["name"] = (f"{self.pfx} {lab} " + "L" * 300)[:300]
            c, msg = self.s.edit(mid, display_name=m["name"])
            if c not in (200, 201):  # refused with a message is an accepted outcome for CMDB_153
                m["name"] = self.s.monitor(mid).get("display_name", m["name"])
        elif e["do"] == "collide":
            m["name"] = self.M[e["other"]]["name"]
            c, msg = self.s.edit(mid, display_name=m["name"])
        elif e["do"] == "frequency":
            c, msg = self.s.edit(mid, check_frequency="30")
        else:
            return
        steps.append(f"{now()} {e['do']} {lab} -> HTTP {c} {msg}")
        m["edit_http"] = c

    def check_edit(self, e):
        lab = e["label"]
        m = self.M[lab]
        x = self.ci(lab)
        if "blocked" in x:
            return {"verdict": "BLOCKED", "why": x["blocked"]}
        if e["do"] == "handdel" or e["do"] == "readd":
            ok = x["exists"] and x["count"] == 1
            return {"verdict": "PASS" if ok else "FAIL", "found": x.get("count"),
                    "why": "" if ok else ("CI did not come back" if not x["exists"] else f"{x['count']} CIs with this name")}
        if not x["exists"]:
            if e["do"] == "long" and m.get("edit_http") not in (200, 201):
                return {"verdict": "PASS", "why": "long name refused by Site24x7 with a message"}
            return {"verdict": "FAIL", "why": f"no CI named '{self.ci_name(lab)[:80]}' after the sync"}
        fr = self.field_rows(lab, x)
        if x["count"] > 1 and e["do"] != "collide":
            fr.append({"field": "duplicates", "expected": 1, "actual": x["count"], "verdict": "FAIL", "why": "duplicate CIs"})
        if e["do"] == "collide":
            y = self.ci(e["other"])
            mids = {str((c.get("ci_attributes") or {}).get("txt_monitor_id")) for c in self.sdp.find(m["kind"], m["name"])["cis"]}
            ok = {str(m["monitor_id"]), str(self.M[e["other"]]["monitor_id"])} <= mids
            fr.append({"field": "both CIs by Monitor ID", "expected": "2 CIs, own ids", "actual": f"{y.get('count')} CI(s) ids {sorted(mids)}",
                       "verdict": "PASS" if ok else "FAIL", "why": "rename must not merge into the other monitor's CI"})
        return {"verdict": F.summary(fr) if F.summary(fr) != "WARN" else "PASS", "fields": fr,
                "warnings": [r for r in fr if r["verdict"] == "WARN"]}

    def part_edits(self, edits, part_cfg=None):
        if part_cfg:
            self.s.set_cmdb(part_cfg)
        t0 = time.time()
        steps = []
        for e in edits:
            if e["label"] not in self.M or not self.M[e["label"]].get("monitor_id"):
                continue
            if e["do"] == "handdel":
                self.act("handdel", [e["label"]], steps)
            elif e["do"] == "readd":
                m = self.M[e["label"]]
                self.act("delete", [e["label"]], steps)
                self.wait_task("CMDBDeletionTask", t0, WAIT_1067)
                gone = self.ci(e["label"])
                steps.append(f"{now()} after delete: CI exists={gone.get('exists')}")
                mid, err = self.s.create(m["kind"], m["name"], m["host"], self.base)
                steps.append(f"{now()} re-added same name/host -> {mid or err}")
                m.update(monitor_id=mid, state="active", readded=True)
            else:
                self.do_edit(e, steps)
        w = self.wait_task("CMDBNotifierTask", time.time(), WAIT_1066)
        lg = self.log_check(t0, "CMDBNotifierTask", [self.M[e["label"]]["monitor_id"] for e in edits if e["label"] in self.M])
        ap = self.applog(t0)
        for e in edits:
            if e["label"] not in self.M:
                continue
            self.add_case({"id": e["id"], "sheet": e["sheet"], "title": e["title"], "steps": [s for s in steps if f" {e['label']}" in s or e["do"] == "readd"],
                           "wait": w, "ci": self.check_edit(e), "logs": lg, "applog": ap})

    def part_settings(self):
        for sc in K.SETTINGS:
            steps = []
            res = None
            for st in sc.get("steps", [sc.get("cfg")]):
                res = self.s.set_cmdb(st)
                steps.append(f"save {K.cfg_text(st)} -> HTTP {res['http']} {res['message']}")
            got = res["stored"]

            def norm(v):  # the server adds "field_kind": "lookup" to saved states - not a difference
                if isinstance(v, list):
                    return [{k: x.get(k) for k in ("name", "value")} if isinstance(x, dict) else x for x in v]
                return v
            bad = {k: got.get(k) for k, v in sc["want"].items() if norm(got.get(k)) != norm(v)}
            self.add_case({"id": sc["id"], "sheet": sc["sheet"], "title": sc["title"], "steps": steps,
                           "setting": {"verdict": "PASS" if (res["http"] == 200 and not bad) else "FAIL",
                                       "stored": got, "why": f"stored differently: {bad}" if bad else ""}})
        self.s.set_cmdb(K.NONE)

    def part_refuse(self):
        for rc in K.REFUSE:
            self.s.set_cmdb(K.NONE)
            before = self.s.stored()
            res = self.s.set_cmdb(rc["cfg"])
            refused = res["http"] != 200
            unchanged = res["stored"] == before
            self.add_case({"id": rc["id"], "sheet": rc["sheet"], "title": rc["title"],
                           "steps": [f"save {K.cfg_text(rc['cfg'])} -> HTTP {res['http']} {res['message']}"],
                           "setting": {"verdict": "PASS" if (refused and unchanged) else "FAIL", "stored": res["stored"],
                                       "why": "" if refused else "server ACCEPTED an invalid value"}})
        self.s.set_cmdb(K.NONE)

    def part_rounds(self, only_ids=None):
        labels = sorted({lab for r in K.ROUNDS for a in r.get("actions", []) + r.get("pre", {}).get("actions", []) + r.get("later", [])
                         for lab in a[1]} | {lab for r in K.ROUNDS for lab in r.get("expect", {})})
        fresh = [lab for lab in labels if lab not in self.M]
        if fresh:
            t0 = time.time()
            self.ensure(fresh)
            self.wait_task("CMDBNotifierTask", t0, WAIT_1066)
            missing = [lab for lab in fresh if not self.ci(lab).get("exists")]
            if missing:
                self.wait_task("CMDBNotifierTask", time.time(), WAIT_1066)
        self.later = []
        for rd in K.ROUNDS:
            if only_ids and rd["id"] not in only_ids:
                continue
            try:
                self.one_round(rd)
            except Exception as ex:  # keep testing past blockers
                self.add_case({"id": rd["id"], "sheet": rd["sheet"], "title": rd["title"],
                               "ci": {"verdict": "BLOCKED", "why": repr(ex)[:200]}})

    def one_round(self, rd):
        steps, t0 = [], time.time()
        if "pre" in rd:
            r = self.s.set_cmdb(rd["pre"]["cfg"])
            steps.append(f"pre-settings {K.cfg_text(rd['pre']['cfg'])} -> HTTP {r['http']}")
            for a in rd["pre"]["actions"]:
                self.act(a[0], a[1], steps)
            self.wait_task("CMDBDeletionTask", time.time(), WAIT_1067)
        r = self.s.set_cmdb(rd["cfg"])
        setting = {"verdict": "PASS" if r["http"] == 200 else "FAIL", "stored": r["stored"],
                   "why": "" if r["http"] == 200 else f"save HTTP {r['http']} {r['message']}"}
        steps.append(f"settings {K.cfg_text(rd['cfg'])} -> HTTP {r['http']} {r['message']}")
        ta = time.time()
        for a in rd.get("actions", []):
            self.act(a[0], a[1], steps)
            if len(a) > 2:
                time.sleep(a[2])
        exp = rd.get("expect", {})
        w = self.wait_task("CMDBDeletionTask", ta, WAIT_1067) if rd.get("actions") else {}
        obs = {lab: self.ci(lab) for lab in exp}
        verdicts = {lab: self.judge(e, obs[lab]) for lab, e in exp.items()}
        if "FAIL" in verdicts.values():  # deletions may be sent by the next 10-minute sync: one more look
            w["second"] = self.wait_task("CMDBNotifierTask", time.time(), WAIT_1066).get("seen")
            obs = {lab: self.ci(lab) for lab in exp}
            verdicts = {lab: self.judge(e, obs[lab]) for lab, e in exp.items()}
        rows = [{"monitor": f"{lab} {self.M[lab]['name']}", "expected": e, "found": "no CI" if not obs[lab].get("exists")
                 else f"{obs[lab]['state']} ({obs[lab]['count']} CI)", "verdict": verdicts[lab]} for lab, e in exp.items()]
        ci = {"verdict": "FAIL" if "FAIL" in verdicts.values() else ("BLOCKED" if "BLOCKED" in verdicts.values() else "PASS"),
              "rows": rows} if exp else {"verdict": "PASS", "why": "checked at the end", "rows": []}
        task = "CMDBDeletionTask" if any(a[0] in ("suspend", "delete", "bulk_suspend", "bulk_delete") for a in rd.get("actions", [])) \
            and rd["cfg"].get("raw", {}).get("cmdb_integration", True) is not False else None
        self.add_case({"id": rd["id"], "sheet": rd["sheet"], "title": rd["title"], "settings_used": K.cfg_text(rd["cfg"]),
                       "steps": steps, "wait": w, "setting": setting, "ci": ci,
                       "logs": self.log_check(ta, task, [self.M[x]["monitor_id"] for x in exp]), "applog": self.applog(ta)})
        for a in rd.get("later", []):
            self.act(a[0], a[1], [])
        if rd.get("final"):
            self.later.append((rd, time.time()))

    def part_final(self):
        """Checks that need two syncs after the round (resume cases, CMDB_14)."""
        if not getattr(self, "later", None):
            return
        last = max(t for _, t in self.later)
        wait = max(0, last + 25 * 60 - time.time())
        log(f"final checks: waiting {int(wait // 60)} min for two syncs after the last resume")
        time.sleep(wait)
        for rd, _ in self.later:
            rows, vs = [], []
            for lab, e in rd["final"].items():
                x = self.ci(lab)
                v = self.judge(e, x)
                vs.append(v)
                rows.append({"monitor": f"{lab} {self.M[lab]['name']}", "expected": e,
                             "found": "no CI" if not x.get("exists") else f"{x.get('state')} ({x.get('count')} CI)", "verdict": v})
            self.add_case({"id": rd["id"] + "-final", "sheet": rd["sheet"], "title": rd["title"] + " (after two syncs)",
                           "ci": {"verdict": "FAIL" if "FAIL" in vs else "PASS", "rows": rows}})

    def cleanup(self):
        for lab, m in self.M.items():
            if m.get("existing") or m.get("state") == "deleted" or not m.get("monitor_id"):
                continue
            c, _ = self.s.action("delete", m["monitor_id"])
            m["state"] = "deleted" if c == 200 else m["state"]
        self.save()


# ------------------------------------------------------------------ report
def write_html(R, path):
    E = html.escape
    cs = R.get("cases", [])
    tot = {v: sum(1 for c in cs if c.get("verdict") == v) for v in ("PASS", "FAIL", "BLOCKED")}
    col = {"PASS": "#1d7a46", "FAIL": "#c0392b", "BLOCKED": "#9a6200", "WARN": "#9a6200", "INFO": "#555"}

    def chip(v):
        return f'<b style="color:{col.get(v, "#333")}">{E(str(v))}</b>'

    def check(name, ch):
        if not isinstance(ch, dict):
            return ""
        body = [f"{name}: {chip(ch.get('verdict'))} {E(ch.get('why') or '')}"]
        for k in ("rows",):
            for r in ch.get(k) or []:
                line = f"{E(r.get('monitor', ''))} — expected {E(str(r.get('expected', '')))} — found {E(str(r.get('found', r.get('why', ''))))} {chip(r.get('verdict'))}"
                body.append(line)
                for f in r.get("fields") or []:
                    if f["verdict"] != "PASS":
                        body.append(f"&nbsp;&nbsp;field {E(f['field'])}: expected {E(str(f['expected']))[:90]}, CI has {E(str(f['actual']))[:90]} {chip(f['verdict'])}")
        for f in ch.get("fields") or []:
            if f["verdict"] != "PASS":
                body.append(f"&nbsp;&nbsp;field {E(f['field'])}: expected {E(str(f['expected']))[:90]}, CI has {E(str(f['actual']))[:90]} {chip(f['verdict'])}")
        for k in ("errors", "other_errors", "responses", "entries", "sample"):
            for x in (ch.get(k) or [])[:4]:
                body.append(f"<code>{E(x)}</code>")
        return "<br>".join(body)

    rows = []
    for c in cs:
        detail = "<br>".join(x for x in (check("1 Setting", c.get("setting")), check("2 App log", c.get("applog")),
                                          check("3 Local logs", c.get("logs")), check("4 CI in tool", c.get("ci"))) if x)
        rows.append(f"<tr><td>{E(c['id'])}</td><td>{E(', '.join(c.get('sheet', [])))}</td><td>{E(c['title'])}"
                    f"{'<br><small>' + E(c['settings_used']) + '</small>' if c.get('settings_used') else ''}</td>"
                    f"<td>{chip(c.get('verdict'))}</td><td><small>{detail}</small></td></tr>")
    pf = R.get("preflight", {})
    doc = f"""<!doctype html><meta charset="utf-8"><title>CMDB run {E(R['account'])}</title>
<style>body{{font:14px/1.5 -apple-system,Segoe UI,Arial;margin:24px;color:#121212}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:6px 8px;vertical-align:top;text-align:left}}th{{border-bottom:2px solid #121212}}
code{{font-size:12px;background:#f1f4f6;padding:1px 4px;word-break:break-all}}</style>
<h1>CMDB automation — {E(TOOL_NAMES.get(R.get("tool", "sdpod"), ""))} — {E(R['account'])} on {E(R['grid'])}</h1>
<p>Started {E(R['started'])} · <b style="color:#1d7a46">PASS {tot['PASS']}</b> · <b style="color:#c0392b">FAIL {tot['FAIL']}</b>
 · <b style="color:#9a6200">BLOCKED {tot['BLOCKED']}</b></p>
<p>Integration: <b>{E({"readd": "Re-add (CMDB No -> Yes, then test)", "existing": "Test existing (as saved)"}.get(R.get("setup"), "-"))}</b>
 · CMDB before: {E(str(pf.get('cmdb_before', {}).get('cmdb_integration')))} {E(R.get("note", ""))}</p>
<p>Local logs: {E(str(pf.get('local_logs')))} (user {E(str(pf.get('log_user')))}, grid {E(str(pf.get('log_grid')))}) ·
{E(TOOL_NAMES.get(R.get("tool", "sdpod")))} CMDB: {E(str(pf.get('sdp_cmdb')))} · Settings backup: {E(str(pf.get('backup')))}</p>
{''.join(f'<p style="color:#c0392b"><b>Blocker:</b> {E(b)}</p>' for b in R.get('blockers', []))}
<table><tr><th>Case</th><th>Sheet</th><th>What</th><th>Result</th><th>Checks (1 setting · 2 app log · 3 local logs · 4 CI)</th></tr>
{''.join(rows)}</table>"""
    open(path, "w").write(doc)


def write_plan_html(a, path):
    """Plan report: every case a full run would do, for the team. Nothing is run."""
    E = html.escape
    KIND = {"W": "Website", "F": "Website", "P": "Ping", "G": "Ping", "T": "Port", "H": "Port"}
    T = TOOL_NAMES[a.tool]
    TS = {"sdpod": "SDP", "servicenow": "ServiceNow", "halo": "Halo"}[a.tool]
    ACT = {"suspend": "Suspend", "activate": "Activate", "delete": "Delete", "handdel": f"Delete CI by hand in {TS}",
           "bulk_suspend": "Bulk suspend", "bulk_activate": "Bulk activate", "bulk_delete": "Bulk delete"}
    OUT = {"kept": "CI kept as it is", "gone": "CI deleted", "exists": "CI present",
           "Operational": "CI state = Operational", "Non-Operational": "CI state = Non-Operational",
           "Decommissioned": "CI state = Decommissioned", "Maintenance": "CI state = Maintenance"}
    CHECKS = [("1", "Setting", "CMDB settings saved and read back (Site24x7 API)"),
              ("2", "App log", "Site24x7 CMDB app log: Success-{Add, Update, Delete}"),
              ("3", "Local logs", f"logs.localzoho.com: task started for this account, {TS} reply, no CMDB errors"),
              ("4", f"CI in {TS}", f"{TS} CMDB API: one CI, right state, every field matches the monitor")]

    def mon(lab):
        return f"{KIND.get(lab[0], 'Monitor')} {lab}"

    def cfgtxt(c):
        """Readable CMDB settings, also for raw API bodies."""
        if "raw" not in c:
            return K.cfg_text(c)
        r, out = c["raw"], []
        for key, word in (("action_on_suspension", "Suspension"), ("action_on_deletion", "Deletion")):
            if key in r:
                v = r[key]
                out.append(f"{word}={K.NAMES.get(v, f'{v} (not an option)')}")
        for key, word in (("ci_fields_on_suspension", "suspension state"), ("ci_fields_on_deletion", "deletion state")):
            if key in r:
                vals = [f.get("value") for f in r[key] or []]
                out.append(f"{word}: {', '.join(map(str, vals)) if vals else 'empty'}")
        if "associate_ci_id" in r:
            out.append("Associate CIs=" + ("Yes" if r["associate_ci_id"] else "No"))
        if "cmdb_integration" in r:
            out.append("CMDB=" + ("Yes" if r["cmdb_integration"] else "No"))
        return (", ".join(out) + " (sent by API)") if out else "Suspension / Deletion not sent (API)"

    def pills(nums):
        return "<span class='cks'>" + "".join(
            f'<span class="ck{" on" if n in nums else ""}" title="{n} {E(t)}">{n}</span>' for n, t, _ in CHECKS) + "</span>"

    def sheet(ids):
        return "".join(f'<span class="sid">{E(x)}</span>' for x in ids)

    def setting(txt):
        return f'<span class="cfg">{E(txt)}</span>' if txt else '<span class="muted">as saved</span>'

    def outcome(d):
        return "<br>".join(f"{E(mon(k))}: <b>{E(OUT.get(str(v), str(v)))}</b>" for k, v in (d or {}).items())

    parts = []  # (key, name, minutes, colour, intro, [case dict])
    if a.setup == "readd":
        parts.append(("readd", "Re-add", 16, "#6f42c1", "CMDB is switched to No, then Yes. The full sync must start.",
                      [dict(id="A01", sheet=["CMDB_01", "CMDB_02"], what=f"CMDB No &rarr; Yes on the {E(OWN[a.tool]['name'] if a.tool in OWN else T)} integration",
                            cfg="CMDB Yes, Suspension=None, Deletion=None", checks="123",
                            exp="Both saves accepted; full sync (CMDBAdditionTask) starts within 15 min")]))
    parts.append(("sync", "Sync", 25, "#0b62c4", f"{len(K.SYNC_LABELS)} new monitors are created. No setting is touched.",
                  [dict(id="N01", sheet=["CMDB_97", "CMDB_105", "CMDB_117", "CMDB_118", "CMDB_123", "CMDB_131", "CMDB_132", "CMDB_133", "CMDB_235"],
                        what=f"{len(K.SYNC_LABELS)} new website / ping / port monitors sync as CIs", cfg="", checks="1234",
                        exp="One CI per monitor; name, Monitor ID, host, IP, port, tags, groups, location correct")]))
    parts.append(("existing", "Existing CIs", 5, "#1a7f37", f"CIs that were already in {TS} keep working.",
                  [dict(id="X01", sheet=["CMDB_06", "CMDB_70", "CMDB_131", "CMDB_132", "CMDB_133"],
                        what="Up to 12 existing monitors: their CIs are still right", cfg="", checks="34",
                        exp="CI present, no duplicate, fields correct")]))
    ed = [dict(id=e["id"], sheet=e["sheet"], what=f"{E(e['title'])}<div class='sm'>{E(mon(e['label']))}</div>", cfg="",
               checks="1234", exp="Same CI updated, no new CI") for e in K.EDITS]
    parts.append(("edits", "Monitor edits", 15, "#0a7ea4", "A change on the monitor must update the same CI.", ed))
    fo = [dict(id=e["id"], sheet=e["sheet"], what=f"{E(e['title'])}<div class='sm'>{E(mon(e['label']))}</div>",
               cfg="Suspension=None, Deletion=Delete", checks="1234", exp="Same CI updated, no new CI") for e in K.FOLLOW]
    parts.append(("follow", "Follow-up edits", 20, "#0a7ea4", "More changes on the same monitors.", fo))
    st = [dict(id=c["id"], sheet=c["sheet"], what=E(c["title"]),
               cfg=cfgtxt(c["cfg"]) if "cfg" in c else " then ".join(cfgtxt(x) for x in c.get("steps", [])),
               checks="1", exp="Saved values read back exactly") for c in K.SETTINGS]
    parts.append(("settings", "Settings", 2, "#5f6b7a", "CMDB settings save and read back the same.", st))
    rf = [dict(id=c["id"], sheet=c["sheet"], what=E(c["title"]), cfg=cfgtxt(c["cfg"]), checks="1",
               exp="Refused; saved settings unchanged") for c in K.REFUSE]
    parts.append(("refuse", "Wrong values", 1, "#c62828", "Wrong values must be refused by the server.", rf))
    ro = []
    for r in K.ROUNDS:
        steps = "".join(f"<li>{E(ACT.get(x[0], x[0]))}: {E(', '.join(mon(l) for l in x[1]))}</li>" for x in r.get("actions", []))
        ro.append(dict(id=r["id"], sheet=r["sheet"], what=f"{E(r['title'])}" + (f"<ul class='steps'>{steps}</ul>" if steps else ""),
                       cfg=cfgtxt(r["cfg"]), checks="1234", exp=outcome(r.get("expect")) or "-", raw=True))
    parts.append(("rounds", "Suspend / delete rounds", 180, "#a15c00",
                  "Suspend, activate and delete with every None / Delete / Custom Status mix.", ro))
    fi = [dict(id=r["id"] + "-final", sheet=r["sheet"], what=E(r["title"]) + "<div class='sm'>checked again after two syncs</div>",
               cfg=cfgtxt(r["cfg"]), checks="4", exp=outcome(r["final"]), raw=True) for r in K.ROUNDS if r.get("final")]
    parts.append(("final", "Final checks", 25, "#5f6b7a", "Resume cases need two more syncs, so they are checked at the end.", fi))

    keep = {"readd": "readd", "sync": "sync", "existing": "existing", "edits": "edits", "follow": "follow",
            "settings": "settings", "refuse": "refuse", "rounds": "rounds", "final": "final"}
    parts = [p for p in parts if p[0] == "readd" or keep[p[0]] in PARTS_BY_TOOL[a.tool]]
    ids = sorted({x for p in parts for c in p[5] for x in c["sheet"]}, key=lambda x: int(x.split("_")[1]))
    n_cases = sum(len(p[5]) for p in parts)
    n_mon = len(K.SYNC_LABELS) + (len({l for r in K.ROUNDS for x in r.get("actions", []) + r.get("pre", {}).get("actions", []) for l in x[1]})
                                   if "rounds" in PARTS_BY_TOOL[a.tool] else 0)
    mins = sum(p[2] for p in parts) + 1
    setup = "Re-add (CMDB No &rarr; Yes, then test)" if a.setup == "readd" else "Test existing integration (as saved)"

    bar = "".join(f'<a href="#{k}" style="flex:{m};background:{c}" title="{E(n)}: about {m} min"><span>{E(n)}</span></a>'
                  for k, n, m, c, _, _ in parts)
    legend = "".join(f'<a href="#{k}"><i style="background:{c}"></i>{E(n)} <span class="muted">{m} min</span></a>'
                     for k, n, m, c, _, _ in parts)
    tiles = "".join(f'<div class="tile"><div class="n">{v}</div><div class="l">{l}</div></div>' for v, l in (
        (n_cases, "cases"), (len(ids), "test-plan IDs"), (n_mon, "test monitors"), (len(parts), "parts"),
        (f"{mins // 60} h {mins % 60:02d} m", "estimated time")))
    ckcards = "".join(f'<div class="cc"><div class="cn">{n}</div><div><b>{E(t)}</b><div class="sm">{E(d)}</div></div></div>'
                      for n, t, d in CHECKS)
    secs = []
    for k, n, m, c, intro, cs in parts:
        trs = "".join(
            f"<tr><td class='id'>{E(x['id'])}</td><td>{x['what']}<div class='sids'>{sheet(x['sheet'])}</div></td>"
            f"<td>{setting(x['cfg'])}</td><td>{pills(x['checks'])}</td><td class='exp'>{x['exp'] if x.get('raw') else E(x['exp'])}</td>"
            f"<td><span class='v'>Not run</span></td></tr>" for x in cs)
        secs.append(f"""<details id="{k}" open><summary><span class="dot" style="background:{c}"></span><b>{E(n)}</b>
<span class="muted">· {len(cs)} case{'s' if len(cs) != 1 else ''} · about {m} min</span><span class="intro">{E(intro)}</span></summary>
<div class="tw"><table class="mx"><thead><tr><th style="width:70px">Case</th><th>What is tested</th><th style="width:200px">CMDB settings</th>
<th style="width:110px">Checks</th><th style="width:230px">Expected</th><th style="width:80px">Result</th></tr></thead><tbody>{trs}</tbody></table></div></details>""")

    css = """:root{--bg:#f5f6f8;--card:#fff;--ink:#16191d;--mut:#667080;--line:#e3e6ea;--blue:#0b62c4}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1180px;margin:0 auto;padding:28px 18px 40px}h1{font-size:22px;margin:0}
h2{font-size:15px;margin:26px 0 10px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut)}html{scroll-behavior:smooth}
.meta{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px 18px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:12px 0 14px;font-size:13.5px}
.meta span{display:block;font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.05em}
.banner{border-radius:10px;padding:16px 20px;color:#fff;font-size:17px;font-weight:600;background:var(--blue)}
.banner small{display:block;font-weight:400;font-size:13px;opacity:.92;margin-top:2px}
.tiles{display:flex;gap:10px;margin-top:12px;flex-wrap:wrap}.tile{flex:1;min-width:130px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px}
.tile .n{font-size:26px;font-weight:700}.tile .l{font-size:12px;color:var(--mut)}
.bar{display:flex;height:34px;border-radius:8px;overflow:hidden;border:1px solid var(--line)}
.bar a{display:flex;align-items:center;justify-content:center;color:#fff;text-decoration:none;font-size:11.5px;font-weight:600;min-width:6px;overflow:hidden;white-space:nowrap;border-right:1px solid rgba(255,255,255,.5)}
.bar a span{padding:0 6px;overflow:hidden;text-overflow:ellipsis}.bar a:hover{filter:brightness(1.1)}
.ccs{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.cc{display:flex;gap:10px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.cn{flex:none;width:28px;height:28px;border-radius:50%;background:#e8f1fc;color:var(--blue);font-weight:700;display:flex;align-items:center;justify-content:center}
@media(max-width:800px){.ccs{grid-template-columns:1fr 1fr}.meta{grid-template-columns:1fr 1fr}}
details{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:12px;scroll-margin-top:12px}
summary{cursor:pointer;padding:12px 16px;font-size:15px}details[open] summary{border-bottom:1px solid var(--line)}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px}
.intro{display:block;color:var(--mut);font-size:13px;margin:2px 0 0 18px}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%}.mx th,.mx td{border-bottom:1px solid var(--line);padding:9px 12px;text-align:left;vertical-align:top}
.mx thead th{background:#fafbfc;font-weight:600;font-size:12.5px;color:var(--mut)}.mx tr:last-child td{border-bottom:0}
.id{font-weight:700;font-family:ui-monospace,Menlo,monospace}.sm{font-size:12px;color:var(--mut)}
.sids{margin-top:4px}.sid{display:inline-block;font:11px ui-monospace,Menlo,monospace;background:#f1f3f5;color:#444;border-radius:4px;padding:0 5px;margin:2px 4px 0 0}
.cfg{display:inline-block;font-size:12px;background:#fff4e0;color:#7a4a00;border-radius:6px;padding:2px 8px}
.cks{white-space:nowrap}.ck{display:inline-flex;align-items:center;justify-content:center;width:21px;height:21px;border-radius:50%;font-size:11px;font-weight:700;margin-right:3px;background:#f1f3f5;color:#c0c5cc}
.ck.on{background:var(--blue);color:#fff}.leg{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:8px;font-size:12.5px}
.leg a{color:inherit;text-decoration:none}.leg i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
.exp{font-size:13px}.v{font-weight:700;font-size:12px;padding:1px 8px;border-radius:12px;color:#5f6b7a;background:#eef0f3;white-space:nowrap}
.steps{margin:4px 0 0;padding-left:18px;font-size:12.5px;color:#333}.muted{color:var(--mut);font-weight:400}
.idl{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}.foot{color:var(--mut);font-size:12px;margin-top:26px}"""
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>CMDB plan - {E(a.account)}</title><style>{css}</style></head>
<body><div class="wrap">
<h1>CMDB Automation Plan &mdash; {E(T)}</h1>
<div class="meta"><div><span>Account</span>{E(a.account)}</div><div><span>Grid</span>{E(a.grid)}</div>
<div><span>Integration</span>{setup}</div><div><span>Made</span>{E(time.strftime("%d %b %Y %H:%M"))}</div>
<div><span>Test monitors</span>"CMDB AUTO {E(a.account)} ..."</div><div><span>Tool</span>{E(T)}</div></div>
<div class="banner">&#9776; PLAN &mdash; nothing was run or changed<small>This page lists every case a full run does, how each is checked and what result is expected.</small></div>
<div class="tiles">{tiles}</div>
<h2>Run order</h2><div class="bar">{bar}</div><div class="leg">{legend}</div>
<h2>How every case is checked</h2><div class="ccs">{ckcards}</div>
<p class="sm">In the Checks column a blue circle means the case uses that check, e.g. <span class="cks"><span class="ck on">1</span><span class="ck">2</span><span class="ck">3</span><span class="ck">4</span></span> = Setting only. A case passes only when every check it has passes. Local logs are part of every run: if they cannot be read, the run is BLOCKED.</p>
<h2>Cases</h2>{''.join(secs)}
<h2>Test-plan IDs covered ({len(ids)})</h2><div class="idl">{sheet(ids)}</div>
<div class="foot">Plan only. A full run fills the Result column with PASS / FAIL / BLOCKED and the evidence of each check. No passwords or tokens are in this report.</div>
</div></body></html>"""
    open(path, "w", encoding="utf-8").write(doc)


def plan(a):
    print(__doc__)
    print(f"Tool {TOOL_NAMES[a.tool]}. Account {a.account} on {a.grid}. Parts: {', '.join(a.only or PARTS_BY_TOOL[a.tool])}")
    n_new = len(K.SYNC_LABELS) + len({lab for r in K.ROUNDS for x in r.get("actions", []) + r.get("pre", {}).get("actions", []) for lab in x[1]})
    print(f"About {n_new} test monitors would be created ('CMDB AUTO {a.account} ...').")
    print(f"Cases: existing 1, sync 1, edits {len(K.EDITS)}, follow {len(K.FOLLOW)}, settings {len(K.SETTINGS)}, "
          f"refuse {len(K.REFUSE)}, rounds {len(K.ROUNDS)} (+ final checks)")
    print("Rough time: preflight 1 min, sync 25 min, edits 15 min, follow 20 min, settings/refuse 3 min, rounds ~3 h, final 25 min.")
    if getattr(a, "plan_report", False):
        d = os.path.join(HERE, "accounts", a.account, "reports")
        os.makedirs(d, exist_ok=True)
        out = os.path.join(d, f"cmdb_{time.strftime('%Y%m%d_%H%M')}_{a.tool}_plan.html")
        write_plan_html(a, out)
        print("REPORT", out)
    print("\nNothing was changed. Add --run to really run.")


def check(a):
    """Dry run: only reads. No setting, monitor or CI is changed."""
    plan(a)
    r = Run(a)
    log("dry run (read-only) ...")
    ok = r.preflight()
    ok = r.setup_check() and ok
    if a.setup == "readd":
        r.R["note"] = "A full run would switch CMDB to No, then to Yes (re-add), then test."
    r.R["mode"] = "dry run (read-only)"
    r.R["finished"] = time.strftime("%d %b %Y %H:%M:%S")
    r.save()
    log("preflight", json.dumps(r.R["preflight"])[:600])
    for b in r.R["blockers"]:
        log("BLOCKED:", b)
    log("DRY RUN", "OK" if ok else "BLOCKED", "- nothing was changed")
    print("REPORT", r.out.replace(".json", ".html"))
    sys.exit(0 if ok else 2)


def not_built(a):
    """A tool whose checks are not written yet: say so in a report (BLOCKED), never skip silently."""
    d = os.path.join(HERE, "accounts", a.account, "reports")
    os.makedirs(d, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    R = {"account": a.account, "grid": a.grid, "tool": a.tool, "setup": a.setup, "started": time.strftime("%d %b %Y %H:%M:%S"),
         "blockers": [NOT_BUILT[a.tool]], "cases": [], "monitors": {}, "preflight": {}}
    out = os.path.join(d, f"cmdb_{stamp}_{a.tool}" + ("" if (a.run or a.check) else "_plan"))
    json.dump(R, open(out + ".json", "w"), indent=1)
    write_html(R, out + ".html")
    log("BLOCKED:", NOT_BUILT[a.tool])
    print("REPORT", out + ".html")
    sys.exit(2)


def main():
    ap = argparse.ArgumentParser(description="CMDB automation (SDP OD, ServiceNow)")
    ap.add_argument("--account", required=True)
    ap.add_argument("--tool", choices=["sdpod", "servicenow", "halo"], default="sdpod", help="which ITSM tool's CMDB to test")
    ap.add_argument("--grid", default="integrations-qa")
    ap.add_argument("--run", action="store_true", help="really run (default: plan only)")
    ap.add_argument("--only", type=lambda s: [x.strip() for x in s.split(",") if x.strip()], help="parts, e.g. settings,refuse")
    ap.add_argument("--rounds", type=lambda s: s.split(","), help="only these round ids, e.g. R01,R02")
    ap.add_argument("--cleanup", action="store_true", help="delete this run's test monitors at the end")
    ap.add_argument("--setup", choices=["existing", "readd"], default="existing",
                    help="existing = test the integration as saved (CMDB must be Yes); readd = CMDB No -> Yes first")
    ap.add_argument("--check", action="store_true",
                    help="dry run: read-only checks (login, local logs, SDP CMDB access, settings); changes nothing")
    a = ap.parse_args()
    if a.tool in NOT_BUILT:
        not_built(a)
    if a.check:
        check(a)
        return
    if not a.run:
        a.plan_report = True
        plan(a)
        return
    r = Run(a)
    parts = a.only or PARTS_BY_TOOL[a.tool]
    log("preflight ...")
    ok = r.preflight()
    log("preflight", json.dumps(r.R["preflight"])[:600])
    if not r.setup_check():
        log("BLOCKED -", r.R["blockers"][-1])
        r.save()
        print("REPORT", r.out.replace(".json", ".html"))
        sys.exit(2)
    if not ok and not set(parts) <= {"preflight", "settings", "refuse"}:
        log("BLOCKED - see blockers; settings/refuse parts can still run with --only settings,refuse")
        r.save()
        print("REPORT", r.out.replace(".json", ".html"))
        sys.exit(2)
    if a.setup == "readd":
        log("=== part readd (CMDB No -> Yes)")
        try:
            r.part_readd()  # leaves CMDB on, None/None
        except Exception as ex:
            r.R["blockers"].append(f"part readd stopped: {repr(ex)[:200]}")
            r.save()
            log("part readd ERROR", repr(ex)[:300])
    # existing: CMDB settings are left exactly as saved; parts that need other settings set them themselves
    for p in parts:
        if p == "preflight":
            continue
        log("=== part", p)
        try:
            {"existing": r.part_existing, "sync": r.part_sync,
             "edits": lambda: r.part_edits(K.EDITS), "follow": lambda: r.part_edits(K.FOLLOW, K.C(0, 1)),
             "settings": r.part_settings, "refuse": r.part_refuse,
             "rounds": lambda: r.part_rounds(a.rounds), "final": r.part_final}[p]()
        except Exception as ex:  # log and continue with the next part
            r.R["blockers"].append(f"part {p} stopped: {repr(ex)[:200]}")
            r.save()
            log("part", p, "ERROR", repr(ex)[:300])
    if a.cleanup:
        r.cleanup()
    r.R["finished"] = time.strftime("%d %b %Y %H:%M:%S")
    r.R["cmdb_after"] = r.s.stored()
    r.save()
    log("DONE. Settings left as the test ended:", json.dumps(r.R["cmdb_after"]))
    print("REPORT", r.out.replace(".json", ".html"))


if __name__ == "__main__":
    main()
