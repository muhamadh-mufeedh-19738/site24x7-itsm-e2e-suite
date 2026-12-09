"""
fields.py - compare one CI with the Site24x7 monitor it came from, field by field.

Each check -> {"field", "expected", "actual", "verdict": PASS|FAIL|WARN, "why"}
FAIL = wrong / missing value the customer would see.  WARN = suspicious but not proven wrong.
"""
import ipaddress
import re
import urllib.parse

GIBBERISH = re.compile(r"^[A-Za-z0-9+/=_-]{40,}$")


def _attrs(ci):
    return ci.get("ci_attributes") or {}


def _host(mon, kind):
    if kind == "URL":
        return urllib.parse.urlparse(mon.get("website") or "").hostname or ""
    return mon.get("host_name") or ""


def _is_ip(h):
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def _norm(v):
    return "" if v in (None, "", "Not Assigned", "-", "null") else str(v).strip()


def _row(field, exp, act, ok, why="", warn=False):
    return {"field": field, "expected": exp, "actual": act,
            "verdict": "PASS" if ok else ("WARN" if warn else "FAIL"), "why": why}


def expected_name(mon, kind):
    return _host(mon, kind) if kind == "URL" else (mon.get("display_name") or "")


def compare(ci, mon, kind, mid, tag_names=None, group_names=None, no_id_column=False):
    """mon = GET /monitors/<id> data. tag_names / group_names = names the monitor really has."""
    a = _attrs(ci)
    host = _host(mon, kind)
    out = []
    # name
    exp = expected_name(mon, kind)
    got = _norm(ci.get("name")).lower()
    if kind == "URL" and got != exp.lower() and got == re.sub(r"^www\.", "", exp.lower()):
        out.append(_row("name", exp, ci.get("name"), False,
                        "website CI name drops the leading 'www.' - not proven a bug, ask the developer", warn=True))
    else:
        out.append(_row("name", exp, ci.get("name"), got == exp.lower(),
                        "CI name must follow the monitor (website: host name; others: display name)"))
    # Monitor ID (CMDB_131/132: mandatory on every CI)
    ids = {str(a.get(k)) for k in ("txt_monitor_id", "txt_monitorid") if a.get(k)}
    ids |= {str(m.get("integration_id")) for m in ci.get("integration_mapping") or [] if m.get("integration_id")}
    if no_id_column and not ids:
        # ServiceNow website CIs (u_cmdb_ci_application) have no Monitor ID column at all.
        # The test plan wants one (CMDB_131/132) - not proven a bug, ask the developer.
        out.append(_row("Monitor ID", mid, "(no Monitor ID column in this CI class)", False,
                        "the ServiceNow website table has no Monitor ID column - ask the developer", warn=True))
    else:
        out.append(_row("Monitor ID", mid, ", ".join(sorted(ids)) or "(none)", str(mid) in ids,
                        "every CI must carry the Site24x7 monitor id"))
    # host / fqdn / ip / port
    if kind in ("PING", "PORT", "SMTP"):
        out.append(_row("txt_hostname", host, a.get("txt_hostname"), _norm(a.get("txt_hostname")).lower() == host.lower()))
        if "txt_fqdn" in a:
            out.append(_row("txt_fqdn", host, a.get("txt_fqdn"), _norm(a.get("txt_fqdn")).lower() == host.lower(), warn=True))
        if _is_ip(host) and "txt_ipv4" in a:
            out.append(_row("txt_ipv4", host, a.get("txt_ipv4"), _norm(a.get("txt_ipv4")) == host))
    if kind == "PORT":
        out.append(_row("txt_port", str(mon.get("port")), a.get("txt_port"), _norm(a.get("txt_port")) == str(mon.get("port"))))
    if kind == "PING" and _norm(a.get("txt_port")):
        out.append(_row("txt_port", "(empty - ping has no port)", a.get("txt_port"), False,
                        "a ping monitor has no port; a value here is wrong data", warn=True))
    # tags and groups (CMDB_155/156 - the most reported gap)
    want_tags = sorted(tag_names or [])
    got_tags = _norm(a.get("txt_monitor_tags"))
    if want_tags:
        missing = [t for t in want_tags if t.split(":")[0] not in got_tags]
        out.append(_row("txt_monitor_tags", ", ".join(want_tags), got_tags or "(empty)", not missing,
                        "monitor tags must reach the CI"))
    elif got_tags:
        out.append(_row("txt_monitor_tags", "(none)", got_tags, False, "CI shows tags the monitor does not have", warn=True))
    want_groups = sorted(group_names or [])
    got_groups = _norm(a.get("txt_monitor_group_tags"))
    if want_groups:
        missing = [g for g in want_groups if g not in got_groups]
        out.append(_row("txt_monitor_group_tags", ", ".join(want_groups), got_groups or "(empty)", not missing,
                        "monitor groups must reach the CI"))
    # location / ip: filled when Site24x7 has them
    if "txt_location" in a and not _norm(a.get("txt_location")):
        out.append(_row("txt_location", "(monitoring location)", "(empty)", False, "location not sent", warn=True))
    # readable values (CMDB_133, 34-45: nothing encrypted or serialized)
    for k, v in sorted(a.items()):
        if isinstance(v, str) and v:
            if GIBBERISH.match(v) or (v.startswith("{") and v.endswith("}")):
                out.append(_row(k, "readable text", v[:60], False, "looks encrypted / serialized"))
            elif v.startswith("[") and v.endswith("]"):
                out.append(_row(k, "plain value", v[:60], False, "value is wrapped in [ ]", warn=True))
    return out


def summary(rows):
    if any(r["verdict"] == "FAIL" for r in rows):
        return "FAIL"
    return "WARN" if any(r["verdict"] == "WARN" for r in rows) else "PASS"
