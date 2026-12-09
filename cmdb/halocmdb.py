"""
halocmdb.py - read Site24x7 assets in HaloITSM, shaped like the SDP CIs so the same field
checks (fields.py) work for every tool.

Uses the account's Halo values in accounts/<acct>/.itsm.env: HALO_URL, HALO_API_KEY
(header X-Halo-Api-Key, the same header Site24x7 sends - s247_Integrations CMDB/connector/halo.json).

How Site24x7 writes assets in Halo (s247_Integrations product_package/CMDB/connector/halo.json):
  * one asset per monitor, inventory_number = "{name} ({monitor id})" (payload.externalValueTemplate)
  * fields by label: "Monitor Name", "Monitor ID", "Monitor Type", "Monitor Tags", "FQDN", "IpV4",
    "Host Name", "Port" (halo_cmdb_mapper.json)
  * "inactive" = true when the monitor is DOWN / TROUBLE / CRITICAL / SUSPENDED / MAINTENANCE
    (payload.nativeStatus); deletion = inactive, or the asset is deleted (deletion block)
"""
import json
import urllib.error
import urllib.parse
import urllib.request

FIELD_MAP = {"Monitor ID": "txt_monitor_id", "Host Name": "txt_hostname", "FQDN": "txt_fqdn",
             "IpV4": "txt_ipv4", "IPv4": "txt_ipv4", "Port": "txt_port",
             "Monitor Tags": "txt_monitor_tags", "Monitor Group Tags": "txt_monitor_group_tags",
             "Location": "txt_location"}


class HaloBlocked(Exception):
    """Halo assets cannot be read."""


class Halo:
    name = "HaloITSM"

    def __init__(self, env):
        miss = [k for k in ("HALO_URL", "HALO_API_KEY") if not env.get(k)]
        if miss:
            raise HaloBlocked("Halo values missing in .itsm.env: " + ", ".join(miss))
        self.base = env["HALO_URL"].rstrip("/").split("/api")[0]
        self.h = {"X-Halo-Api-Key": env["HALO_API_KEY"], "Accept": "application/json"}

    def call(self, method, path):
        req = urllib.request.Request(self.base + path, method=method, headers=self.h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            return e.code, {"_raw": e.read().decode("utf-8", "replace")[:200]}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return 0, {"_raw": str(e)[:200]}

    def check_access(self):
        c, b = self.call("GET", "/api/Asset?pageinate=true&page_size=1&page_no=1")
        if c == 401:
            raise HaloBlocked("Halo API key refused (HTTP 401) - check HALO_API_KEY")
        if c != 200:
            raise HaloBlocked(f"Halo asset read failed HTTP {c}: {str(b)[:150]}")
        return True

    def _search(self, text):
        q = urllib.parse.urlencode({"search": text, "includeinactive": "true", "pageinate": "true",
                                    "page_size": 50, "page_no": 1})
        c, b = self.call("GET", f"/api/Asset?{q}")
        return (b.get("assets") or []) if c == 200 and isinstance(b, dict) else None

    def shape(self, a):
        c, d = self.call("GET", f"/api/Asset/{a['id']}?includedetails=true")
        d = d if c == 200 and isinstance(d, dict) else a
        attrs = {}
        for f in d.get("fields") or []:
            k, v = f.get("name"), f.get("value")
            if k in FIELD_MAP and v not in (None, "", "[]"):
                attrs[FIELD_MAP[k]] = v
        inv = d.get("inventory_number") or ""
        name = inv.rsplit(" (", 1)[0] if inv.endswith(")") else inv
        return {"id": d.get("id"), "name": name, "class": d.get("assettype_name"),
                "state": "Inactive" if d.get("inactive") else "Active", "ci_attributes": attrs,
                "raw": {"inventory_number": inv, "fields": {f.get("name"): f.get("value") for f in d.get("fields") or []}}}

    def find(self, kind, name):
        """All Site24x7 assets whose name (inventory_number before ' (id)') equals `name`."""
        rows = self._search(name)
        if rows is None:
            return {"error": "Halo asset read failed"}
        want = name.strip().lower() + " ("
        mine = [r for r in rows if (r.get("inventory_number") or "").lower().startswith(want)]
        out = [self.shape(r) for r in mine]
        return {"type": ",".join(sorted({o["class"] or "-" for o in out})) or "-", "cis": out}

    def by_monitor_id(self, kind, mid, rows=200):
        return [self.shape(r) for r in (self._search(f"({mid})") or [])
                if (r.get("inventory_number") or "").endswith(f"({mid})")]

    def delete(self, kind, ci_id):
        return self.call("DELETE", f"/api/Asset/{ci_id}")

    def state(self, ci):
        return ci.get("state")
