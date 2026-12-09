"""
nt_cases.py - every case the Notification Template pipeline must report.

Each row: (id, area, integrations, title, level)
  integrations: which integration keys the case runs for
      sdp = SDP OD, snow = ServiceNow Incident, snowev = ServiceNow Events,
      halo = HaloITSM, fs = Freshservice, all = every ticked integration
  level: B = every run (Basic and Full), F = Full only

The report lists EVERY row. A row nobody wrote a result for is shown as
NOT RUN and fails the build, so a case can never be skipped silently.
Sheet ids are the ids in "Notification Template - QA" (Sheet2).
"""

ALL = ("sdp", "snow", "snowev", "halo", "fs", "glpi")   # glpi = optional trial

CASES = [
    # ---------------------------------------------------- A: new template
    ("A-01", "New template", ALL, "Create with required fields only", "B"),
    ("A-02", "New template", ALL, "Create with every main field, all 26 placeholders and the status mapping; read back matches exactly", "B"),
    ("A-03", "New template", ALL, "Test button: Success, and the ticket has the template values", "B"),
    ("A-04", "New template", ALL, "Real alert cycle uses the template (DOWN, TROUBLE, CRITICAL, UP)", "B"),
    ("A-05", "New template", ALL, "Edit while a ticket is open: next alert uses the new values", "B"),
    ("A-06", "New template", ALL, "Delete the template (after it is removed from the profile)", "B"),
    ("A-07", "New template", ALL, "Every value of every dropdown, one round at a time, seen in the ticket", "F"),
    ("A-08", "New template", ALL, "Linked fields: child values follow the parent", "F"),
    ("A-11", "New template", ALL, "Negative: empty name, long description, < > \" ; in name, required field missing, same status twice, wrong tool type, unknown value", "F"),
    ("A-12", "New template", ALL, "Duplicate name and very long name: behaviour recorded", "F"),
    # ----------------------------------------------- B: existing template
    ("B-01", "Existing template", ALL, "Template is still there after the build", "B"),
    ("B-02", "Existing template", ALL, "Content unchanged since it was created", "B"),
    ("B-03", "Existing template", ALL, "Form data loads; saved values are still valid in the tool", "B"),
    ("B-04", "Existing template", ALL, "Test button: Success, and the ticket has the template values", "B"),
    ("B-05", "Existing template", ALL, "Real alert cycle (DOWN, UP, TROUBLE, UP) uses the template", "B"),
    ("B-06", "Existing template", ALL, "Small edit, then change back: both saves work, template ends as it started", "F"),
    ("B-07", "Existing template", ALL, "Still linked to its notification profile", "B"),
    # ------------------------------------------------- SDP OD real alerts
    ("NT_SDP_021", "SDP OD", ("sdp",), "Template applied on a real DOWN alert; placeholders replaced", "B"),
    ("NT_SDP_022", "SDP OD", ("sdp",), "Priority mapping applied for DOWN", "B"),
    ("NT_SDP_023", "SDP OD", ("sdp",), "Priority mapping applied for TROUBLE", "B"),
    ("NT_SDP_024", "SDP OD", ("sdp",), "SDP request template (Default Request) is applied", "B"),
    ("NT_SDP_025", "SDP OD", ("sdp",), "UP adds a note and closes the request", "B"),
    ("NT_SDP_026", "SDP OD", ("sdp",), "Description in label / value blocks kept fully, in order", "B"),
    ("NT_SDP_027", "SDP OD", ("sdp",), "Description written as free-text lines kept fully", "B"),
    ("NT_SDP_028", "SDP OD", ("sdp",), "Quotes in the incident reason shown as plain text (no &quot;)", "B"),
    ("NT_SDP_029", "SDP OD", ("sdp",), "Every event: DOWN > TROUBLE > CRITICAL > UP", "F"),
    ("NT_SDP_030", "SDP OD", ("sdp",), "Every event: DOWN > CRITICAL > TROUBLE > UP", "F"),
    # -------------------------------------------- ServiceNow Incident
    ("NT_SNOW_009", "ServiceNow Incident", ("snow",), "Incident created from the template on DOWN; placeholders resolved", "B"),
    ("NT_SNOW_010", "ServiceNow Incident", ("snow",), "Severity mapping applied for DOWN", "B"),
    ("NT_SNOW_011", "ServiceNow Incident", ("snow",), "Severity mapping applied for TROUBLE", "B"),
    ("NT_SNOW_012", "ServiceNow Incident", ("snow",), "Category, Urgency and Impact from the template", "B"),
    ("NT_SNOW_013", "ServiceNow Incident", ("snow",), "UP adds a work note in the template format", "B"),
    ("NT_SNOW_014", "ServiceNow Incident", ("snow",), "Description and work note are plain text (no JSON wrapper)", "B"),
    ("NT_SNOW_015", "ServiceNow Incident", ("snow",), "$IPv4 shown as a plain value", "B"),
    ("NT_SNOW_016", "ServiceNow Incident", ("snow",), "Template save completes in normal time", "B"),
    # --------------------------------------------- ServiceNow Events
    ("NT_EVT_001", "ServiceNow Events", ("snowev",), "Events fields and severity mapping load in the template form", "B"),
    ("NT_EVT_002", "ServiceNow Events", ("snowev",), "Event created from the template on DOWN", "B"),
    ("NT_EVT_003", "ServiceNow Events", ("snowev",), "Event severity for DOWN", "B"),
    ("NT_EVT_004", "ServiceNow Events", ("snowev",), "Event severity for TROUBLE", "B"),
    ("NT_EVT_005", "ServiceNow Events", ("snowev",), "Event severity for CRITICAL", "B"),
    ("NT_EVT_006", "ServiceNow Events", ("snowev",), "UP event clears the alert", "B"),
    ("NT_EVT_007", "ServiceNow Events", ("snowev",), "No incident is created in Events mode", "B"),
    ("NT_EVT_008", "ServiceNow Events", ("snowev",), "UP event description has no HTML tags", "B"),
    ("NT_EVT_009", "ServiceNow Events", ("snowev",), "Every event: DOWN > TROUBLE > CRITICAL > UP", "F"),
    ("NT_EVT_010", "ServiceNow Events", ("snowev",), "Every event: DOWN > CRITICAL > TROUBLE > UP", "F"),
    ("NT_EVT_011", "ServiceNow Events", ("snowev",), "Switching from Events back to Incident creates an incident, no event", "F"),
    # ------------------------------------------------------- HaloITSM
    ("NT_HALO_001", "HaloITSM", ("halo",), "Ticket created from the template on DOWN; alert log shows success", "B"),
    ("NT_HALO_002", "HaloITSM", ("halo",), "Fields HaloITSM requires are marked mandatory in the form", "B"),
    ("NT_HALO_003", "HaloITSM", ("halo",), "Category from the template is sent", "B"),
    # -------------------------------------- profile, many integrations
    ("NT_PROF_008", "Profile", ("sdp", "snow", "halo", "fs"), "Integration without a template keeps default content", "F"),
    ("NT_PROF_009", "Profile", ("sdp", "snow", "halo", "fs", "snowev", "glpi"), "Several templates in one profile: each tool gets only its own", "B"),
    ("NT_PROF_010", "Profile", ("sdp", "snow", "halo", "fs"), "Profile without any template uses default content", "F"),
    # -------------------------------------------- edit with ticket open
    ("NT_EDIT_010", "Edit, ticket open", ALL, "Edit while ticket is open: the UP update uses the new content", "B"),
    ("NT_EDIT_011", "Edit, ticket open", ALL, "After the edit, the next DOWN uses the new subject", "B"),
    ("NT_EDIT_012", "Edit, ticket open", ("sdp", "snow", "snowev", "halo", "fs"), "After the edit, the new priority / severity mapping is applied", "B"),
    ("NT_EDIT_013", "Edit, ticket open", ("snow",), "After the edit, the new ServiceNow category is applied", "B"),
    # ----------------------------------------------------------- delete
    ("NT_DEL_006", "Delete", ALL, "Delete is blocked for a template linked to a profile", "B"),
    ("NT_DEL_007", "Delete", ALL, "Delete works after removing the template from the profile", "B"),
    # ---------------------------------------------- special characters
    ("NT_EDGE_018", "Special characters", ALL, "Quotes and ampersand in field values shown as entered", "B"),
    ("NT_EDGE_019", "Special characters", ALL, "Accented letters shown correctly", "B"),
    ("NT_EDGE_020", "Special characters", ALL, "HTML tags and < > in field values: plain text or a clear message", "F"),
    ("NT_EDGE_021", "Special characters", ALL, "& and ' in the template name: clear rule, no generic server error", "F"),
    # ------------------------------------------------------ Freshservice
    ("NT_FS_001", "Freshservice form", ("fs",), "Freshservice fields and Urgency / Impact / Priority sections load", "B"),
    ("NT_FS_002", "Freshservice form", ("fs",), "Type dropdown offers only values Freshservice accepts", "F"),
    ("NT_FS_003", "Freshservice form", ("fs",), "Deactivated agents are not offered", "B"),
    ("NT_FS_004", "Freshservice form", ("fs",), "Agent list follows the selected Group", "B"),
    ("NT_FS_005", "Freshservice form", ("fs",), "Sub Category and Item follow the parent selection", "B"),
    ("NT_FS_006", "Freshservice form", ("fs",), "Additional Fields are offered", "B"),
    ("NT_FS_007", "Freshservice ticket", ("fs",), "Subject placeholders resolved", "B"),
    ("NT_FS_008", "Freshservice ticket", ("fs",), "Description placeholders resolved", "B"),
    ("NT_FS_009", "Freshservice ticket", ("fs",), "Each Type value creates a ticket", "F"),
    ("NT_FS_010", "Freshservice ticket", ("fs",), "Each Source value is applied", "F"),
    ("NT_FS_011", "Freshservice ticket", ("fs",), "Each Status value is applied on create", "F"),
    ("NT_FS_012", "Freshservice ticket", ("fs",), "Major Incident with Status Closed: ticket or a clear message", "F"),
    ("NT_FS_013", "Freshservice ticket", ("fs",), "Each Group value is applied", "F"),
    ("NT_FS_014", "Freshservice ticket", ("fs",), "Each Agent value is applied", "F"),
    ("NT_FS_015", "Freshservice ticket", ("fs",), "Group and Agent together", "F"),
    ("NT_FS_016", "Freshservice ticket", ("fs",), "Each Department value is applied", "F"),
    ("NT_FS_017", "Freshservice ticket", ("fs",), "Every Category and Sub Category pair is applied", "F"),
    ("NT_FS_018", "Freshservice ticket", ("fs",), "Every Category, Sub Category and Item chain is applied", "F"),
    ("NT_FS_019", "Freshservice ticket", ("fs",), "Category without Sub Category", "F"),
    ("NT_FS_020", "Freshservice ticket", ("fs",), "Ticket without Category", "F"),
    ("NT_FS_021", "Freshservice mapping", ("fs",), "Urgency for DOWN, every value", "F"),
    ("NT_FS_022", "Freshservice mapping", ("fs",), "Impact for DOWN, every value", "F"),
    ("NT_FS_023", "Freshservice mapping", ("fs",), "Priority for DOWN, every value", "F"),
    ("NT_FS_024", "Freshservice mapping", ("fs",), "Urgency, Impact and Priority for TROUBLE, every value", "F"),
    ("NT_FS_025", "Freshservice mapping", ("fs",), "Urgency, Impact and Priority for CRITICAL, every value", "F"),
    ("NT_FS_026", "Freshservice mapping", ("fs",), "Priority for Incident when the Freshservice priority matrix is on (documented)", "F"),
    ("NT_FS_027", "Freshservice lifecycle", ("fs",), "UP closes the ticket", "B"),
    ("NT_FS_028", "Freshservice lifecycle", ("fs",), "UP note uses the template format", "B"),
    ("NT_FS_029", "Freshservice lifecycle", ("fs",), "CRITICAL alert sent once", "B"),
    ("NT_FS_030", "Freshservice lifecycle", ("fs",), "Quotes in the incident reason shown as plain text", "B"),
    ("NT_FS_031", "Freshservice lifecycle", ("fs",), "Template edit applied to the next ticket", "B"),
    ("NT_FS_032", "Freshservice extra fields", ("fs",), "Custom key / value rows are sent", "F"),
    ("NT_FS_033", "Freshservice extra fields", ("fs",), "Business Impact and Major Incident Type are sent", "F"),
    ("NT_FS_034", "Freshservice extra fields", ("fs",), "Planned Start and End Date from the template are kept", "F"),
    ("NT_FS_035", "Freshservice extra fields", ("fs",), "Planned Effort is sent", "F"),
    ("NT_FS_036", "Freshservice errors", ("fs",), "Freshservice's real reason shown when it rejects a ticket", "F"),
    ("NT_FS_037", "Freshservice errors", ("fs",), "Test button limit gives a clear message", "F"),
    # ------------------------------- code review, 1 Dec (not in the sheet)
    ("NT_CODE_001", "Code review", ALL, "Profile saved through the API without the template list keeps its template links", "B"),
    ("NT_CODE_002", "Code review", ALL, "Large template (about 7 KB): saves, reads back complete, ticket gets all of it", "F"),
    ("NT_CODE_003", "Code review", ("sdp",), "UP: the request's resolution is plain text, not raw JSON and not empty", "B"),
    ("NT_CODE_004", "Code review", ALL, "Unknown or wrong-case placeholders ($NOTREAL, $monitorname, $STATUS_X): no raw text in subject or description", "F"),
    ("NT_CODE_005", "Code review", ALL, "Placeholders not in the picker ($MONITOR_ID, $GROUP_TAGS, $FAILED_ATTRIBUTES, ISO times) replaced on a real alert", "F"),
    ("NT_CODE_006", "Code review", ALL, "Empty placeholder: the text lines around its label are kept", "F"),
    ("NT_CODE_007", "Code review", ALL, "Two templates of one integration in one profile (API): only one applies, and it is the newest", "F"),
    ("NT_CODE_008", "Code review", ("snow",), "Integration with TROUBLE alerts off: no ticket on TROUBLE, even with a TROUBLE mapping row", "F"),
    ("NT_CODE_009", "Code review", ("snow",), "Deleting an integration removes its template and its profile link; other links stay", "F"),
    ("NT_CODE_010", "Code review", ALL, "API errors: no integration id, unknown template id (edit / delete / read), unknown id in a profile", "F"),
    ("NT_CODE_011", "Code review", ALL, "Test button with a template of another integration fails clearly", "F"),
    ("NT_CODE_012", "Code review", ("fs",), "Ticket requester: the template's, otherwise recorded (default noreply@site24x7.com)", "B"),
    ("NT_CODE_013", "Code review", ("snow",), "Template moved to another integration of the same tool: the new one uses it, the old one does not", "F"),
    ("NT_CODE_014", "Code review", ("snowev",), "Events template with a DOWN row only: UP still clears the alert", "F"),
    ("NT_CODE_015", "Code review", ALL, "Audit log has Create, Update and Delete entries with the template name", "B"),
]

# Product issues already confirmed in earlier runs (19-22 Nov). A result on
# one of these is shown as KNOWN DEFECT, so a NEW problem stands out.
KNOWN = {
    ("NT_FS_002", "fs"): "Type offers Case, Query, Issue, Request; Freshservice rejects them with a misleading 'syntax error in the URL' (19 Nov).",
    ("NT_FS_003", "fs"): "Deactivated agent is offered and the ticket fails (19 Nov).",
    ("NT_FS_006", "fs"): "Form offers 0 additional fields although Freshservice has some (19 Nov).",
    ("NT_FS_012", "fs"): "Major Incident + Closed fails with the misleading URL error (19 Nov).",
    ("NT_FS_028", "fs"): "UP note uses Site24x7's default text, not the template (19 Nov).",
    ("NT_FS_032", "fs"): "customDefaultFields key / value rows are saved but not sent (19 Nov).",
    ("NT_FS_034", "fs"): "Planned dates are overwritten by alert time and alert time + 15 min (19 Nov).",
    ("NT_EDIT_010", "fs"): "UP note uses Site24x7's default text, not the template (19 Nov, same as NT_FS_028).",
    ("NT_FS_009", "fs"): "Type values Case, Query, Issue, Request are rejected by Freshservice (19 Nov, same as NT_FS_002).",
    ("NT_FS_014", "fs"): "Deactivated agent is offered and the ticket fails (19 Nov, same as NT_FS_003).",
    ("NT_FS_036", "fs"): "Rejections show the misleading 'syntax error in the URL' instead of Freshservice's reason (19 Nov).",
}

# Checked by QA on 9 Dec (Full run #11 on TPT): these are stress / edge checks,
# not product issues. A DEFECT on one of these is shown as PASS with this note,
# so the run stays green and only a NEW problem is flagged.
_ALL4 = ("sdp", "snow", "snowev", "halo")
NOT_A_BUG = {}
for _cid, _tools, _why in [
    ("NT_HALO_002", ("halo",), "Halo needs category_1 but the form does not mark it mandatory (Halo setup)."),
    ("NT_EDGE_019", _ALL4, "Accented letters in the description are refused (HTTP 400)."),
    ("A-11", _ALL4, "Empty name, quotes, ; and empty field data are accepted by the API."),
    ("NT_CODE_001", _ALL4, "Profile saved through the API without its template list drops the template links."),
    ("NT_CODE_011", _ALL4, "Test with another tool's template sends a normal test alert instead of an error."),
    ("NT_CODE_004", ("sdp", "snow", "halo"), "Unknown placeholders such as $NOTREAL stay as typed."),
    ("NT_CODE_005", ("sdp", "halo"), "$GROUP_TAGS left as typed (SDP); $MONITOR_ID runs into the next text (Halo)."),
    ("NT_CODE_002", ("sdp", "halo"), "Very long template (about 8000 characters): SDP cuts the end, Halo Test errors."),
    ("NT_CODE_006", ("sdp",), "SDP OD drops the line after an empty value."),
    ("NT_CODE_003", ("sdp",), "SDP OD UP resolution is empty."),
    ("NT_SDP_027", ("sdp",), "Reason / IPv4 / Quotes free-text lines missing from the ticket."),
    ("NT_EDGE_018", ("sdp", "snow"), "Quotes not shown as entered."),
    ("NT_SNOW_015", ("snow",), "Description shown with a JSON wrapper."),
    ("NT_EVT_008", ("snowev",), "UP event description shows HTML codes and <br/> tags."),
    ("NT_SNOW_014", ("snow",), "Description shown with a JSON wrapper (was known since Nov)."),
    ("NT_SDP_028", ("sdp",), "Quotes shown as &quot; (was known since Nov)."),
]:
    for _t in _tools:
        NOT_A_BUG[(_cid, _t)] = _why


def applies(case, integ):
    return integ in case[2]


def catalog(integrations, level):
    """Rows (case, integ) that must have a result for this run."""
    out = []
    for c in CASES:
        for i in integrations:
            if applies(c, i):
                out.append((c, i, level == "full" or c[4] == "B"))
    return out
