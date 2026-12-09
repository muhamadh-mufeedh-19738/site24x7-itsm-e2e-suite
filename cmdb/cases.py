"""
cases.py - CMDB test cases (ServiceDesk Plus Cloud), mapped to the CMDB_Test Plan sheet.

Labels: Wnn = website, Pnn = ping, Tnn = port monitor created by the run.
Expectations: "kept" (CI exists, Operational) | "gone" | "exists" | a state name.
"""


def C(S, D, sv=None, dv=None):
    return {"S": S, "D": D, "sv": sv, "dv": dv}


NONE = C(0, 0)
NAMES = {0: "None", 1: "Delete", 3: "Custom Status"}


def cfg_text(c):
    if "raw" in c:
        return "API-saved " + str(c["raw"])
    return (f"Suspension={NAMES[c['S']]}{'/' + c['sv'] if c['S'] == 3 else ''}, "
            f"Deletion={NAMES[c['D']]}{'/' + c['dv'] if c['D'] == 3 else ''}")


# ---------------- settings: saved exactly, read back ----------------
SETTINGS = [
    dict(id="S01", sheet=["CMDB_02", "CMDB_195"], title="Save Custom/Decommissioned + Custom/Maintenance, read back",
         cfg=C(3, 3, sv="Decommissioned", dv="Maintenance"),
         want={"action_on_suspension": 3, "action_on_deletion": 3,
               "ci_fields_on_suspension": [{"name": "state", "value": "Decommissioned"}],
               "ci_fields_on_deletion": [{"name": "state", "value": "Maintenance"}]}),
    dict(id="S02", sheet=["CMDB_195"], title="Switch both to Delete: no old Custom state left behind",
         cfg=C(1, 1), want={"action_on_suspension": 1, "action_on_deletion": 1,
                            "ci_fields_on_suspension": "<absent>", "ci_fields_on_deletion": "<absent>"}),
    dict(id="S03", sheet=["CMDB_196", "CMDB_67"], title="Associate CIs = Yes survives CMDB Off then On",
         steps=[{"raw": {"associate_ci_id": True, "action_on_suspension": 0, "action_on_deletion": 0}},
                {"raw": {"associate_ci_id": True, "cmdb_integration": False, "action_on_suspension": 0, "action_on_deletion": 0}},
                {"raw": {"cmdb_integration": True, "action_on_suspension": 0, "action_on_deletion": 0}}],
         want={"associate_ci_id": True, "cmdb_integration": True}),
    dict(id="S04", sheet=["CMDB_03"], title="Disable CMDB is saved",
         cfg={"raw": {"cmdb_integration": False, "action_on_suspension": 0, "action_on_deletion": 0}},
         want={"cmdb_integration": False}),
    dict(id="S05", sheet=["CMDB_04"], title="All Monitor Types is saved",
         cfg={"raw": {"cmdb_selection_type": 0, "action_on_suspension": 0, "action_on_deletion": 0}},
         want={"cmdb_selection_type": 0, "cmdb_integration": True}),
]

# ---------------- server must refuse bad values ----------------
REFUSE = [
    dict(id="V01", sheet=["CMDB_231"], title="Deletion = 5 (not an option) must be refused",
         cfg={"raw": {"action_on_suspension": 0, "action_on_deletion": 5}}),
    dict(id="V02", sheet=["CMDB_232"], title="Suspension = 5 (not an option) must be refused",
         cfg={"raw": {"action_on_suspension": 5, "action_on_deletion": 0}}),
    dict(id="V03", sheet=["CMDB_233"], title="Custom Status with empty state (suspension) must be refused",
         cfg={"raw": {"action_on_suspension": 3, "ci_fields_on_suspension": [], "action_on_deletion": 0}}),
    dict(id="V04", sheet=["CMDB_233"], title="Custom Status with empty state (deletion) must be refused",
         cfg={"raw": {"action_on_suspension": 0, "action_on_deletion": 3, "ci_fields_on_deletion": []}}),
    dict(id="V05", sheet=["CMDB_234"], title="State in wrong case ('maintenance') must be refused",
         cfg=C(3, 0, sv="maintenance")),
    dict(id="V06", sheet=["CMDB_234"], title="State SDP does not have ('Retired') must be refused",
         cfg=C(3, 0, sv="Retired")),
]

# ---------------- suspend / delete / custom status / resume ----------------
ROUNDS = [
    dict(id="R01", sheet=["CMDB_12", "CMDB_197", "CMDB_198"], title="None / None: suspend website, ping, port; delete a website",
         cfg=NONE, actions=[["suspend", ["W01", "P01", "T01"]], ["delete", ["W02"]]],
         expect={"W01": "kept", "P01": "kept", "T01": "kept", "W02": "kept"}),
    dict(id="R02", sheet=["CMDB_10", "CMDB_199"], title="Suspension Delete: suspend website, ping, port",
         cfg=C(1, 0), actions=[["suspend", ["W03", "P02", "T02"]], ["delete", ["W04"]]],
         expect={"W03": "gone", "P02": "gone", "T02": "gone", "W04": "kept"}),
    dict(id="R03", sheet=["CMDB_202"], title="Suspension Custom = Operational", cfg=C(3, 0, sv="Operational"),
         actions=[["suspend", ["W05"]]], expect={"W05": "Operational"}),
    dict(id="R04", sheet=["CMDB_203"], title="Suspension Custom = Maintenance", cfg=C(3, 0, sv="Maintenance"),
         actions=[["suspend", ["P03"]]], expect={"P03": "Maintenance"}),
    dict(id="R05", sheet=["CMDB_204"], title="Suspension Custom = Non-Operational", cfg=C(3, 0, sv="Non-Operational"),
         actions=[["suspend", ["T03"]]], expect={"T03": "Non-Operational"}),
    dict(id="R06", sheet=["CMDB_205"], title="Suspension Custom = Decommissioned", cfg=C(3, 0, sv="Decommissioned"),
         actions=[["suspend", ["W06"]]], expect={"W06": "Decommissioned"}),
    dict(id="R07", sheet=["CMDB_200", "CMDB_102", "CMDB_110", "CMDB_120", "CMDB_236"],
         title="Deletion Delete: delete website, ping, port (only those CIs go)", cfg=C(0, 1),
         actions=[["suspend", ["W07"]], ["delete", ["W08", "P04", "T04"]]],
         expect={"W07": "kept", "W08": "gone", "P04": "gone", "T04": "gone"}),
    dict(id="R08", sheet=["CMDB_201"], title="Delete / Delete together", cfg=C(1, 1),
         actions=[["delete", ["W09"]], ["suspend", ["W10"]]], expect={"W09": "gone", "W10": "gone"}),
    dict(id="R09", sheet=["CMDB_206"], title="Deletion Custom = Operational", cfg=C(0, 3, dv="Operational"),
         actions=[["delete", ["W11"]]], expect={"W11": "Operational"}),
    dict(id="R10", sheet=["CMDB_207"], title="Deletion Custom = Maintenance", cfg=C(0, 3, dv="Maintenance"),
         actions=[["delete", ["P05"]]], expect={"P05": "Maintenance"}),
    dict(id="R11", sheet=["CMDB_208"], title="Deletion Custom = Non-Operational", cfg=C(0, 3, dv="Non-Operational"),
         actions=[["delete", ["T05"]]], expect={"T05": "Non-Operational"}),
    dict(id="R12", sheet=["CMDB_209"], title="Deletion Custom = Decommissioned", cfg=C(0, 3, dv="Decommissioned"),
         actions=[["delete", ["W12"]]], expect={"W12": "Decommissioned"}),
    dict(id="R13", sheet=["CMDB_210"], title="Different Custom states for suspension and deletion",
         cfg=C(3, 3, sv="Maintenance", dv="Decommissioned"), actions=[["suspend", ["W13"]], ["delete", ["W14"]]],
         expect={"W13": "Maintenance", "W14": "Decommissioned"}),
    dict(id="R14", sheet=["CMDB_211"], title="Suspension Delete + Deletion Custom Non-Operational",
         cfg=C(1, 3, dv="Non-Operational"), actions=[["suspend", ["W15"]], ["delete", ["P06"]]],
         expect={"W15": "gone", "P06": "Non-Operational"}),
    dict(id="R15", sheet=["CMDB_11", "CMDB_212"], title="Bulk suspend (Custom Maintenance) and bulk delete (Delete)",
         cfg=C(3, 1, sv="Maintenance"), actions=[["bulk_suspend", ["W16", "W17", "P07"]], ["bulk_delete", ["W18", "W19"]]],
         expect={"W16": "Maintenance", "W17": "Maintenance", "P07": "Maintenance", "W18": "gone", "W19": "gone"}),
    dict(id="R16", sheet=["CMDB_13", "CMDB_213"], title="None / Delete: bulk activate must not delete CIs",
         pre={"cfg": NONE, "actions": [["suspend", ["W20"]]]}, cfg=C(0, 1),
         actions=[["bulk_activate", ["W20", "W07"]]], expect={"W20": "kept", "W07": "kept"}),
    dict(id="R17", sheet=["CMDB_214"], title="Delete / Delete: bulk activate must not delete CIs",
         pre={"cfg": NONE, "actions": [["suspend", ["W21", "W22"]]]}, cfg=C(1, 1),
         actions=[["bulk_activate", ["W21", "W22"]]], expect={"W21": "kept", "W22": "kept"}),
    dict(id="R18", sheet=["CMDB_215"], title="Delete / Custom Decommissioned: bulk activate must not change state",
         pre={"cfg": NONE, "actions": [["suspend", ["W23"]]]}, cfg=C(1, 3, dv="Decommissioned"),
         actions=[["bulk_activate", ["W23"]]], expect={"W23": "kept"}),
    dict(id="R19", sheet=["CMDB_216"], title="Delete / Delete: single activate of a port must not delete its CI",
         pre={"cfg": NONE, "actions": [["suspend", ["T06"]]]}, cfg=C(1, 1),
         actions=[["activate", ["T06"]]], expect={"T06": "kept"}),
    dict(id="R20", sheet=["CMDB_14"], title="None -> Delete while a website is already suspended",
         pre={"cfg": NONE, "actions": [["suspend", ["W24"]]]}, cfg=C(1, 0), actions=[], final={"W24": "gone"}),
    dict(id="R21", sheet=["CMDB_15"], title="Delete -> None: earlier suspension deleted, later one kept",
         pre={"cfg": C(1, 0), "actions": [["suspend", ["W25"]]]}, cfg=NONE,
         actions=[["suspend", ["W26"]]], expect={"W25": "gone", "W26": "kept"}),
    dict(id="R22", sheet=["CMDB_189", "CMDB_222"], title="Old record without action keys behaves as None",
         cfg={"raw": {}}, actions=[["suspend", ["P08"]], ["delete", ["W27"]]], expect={"P08": "kept", "W27": "kept"}),
    dict(id="R23", sheet=["CMDB_223"], title="Old record Suspension=Delete, no Deletion key",
         cfg={"raw": {"action_on_suspension": 1}}, actions=[["suspend", ["W28"]], ["delete", ["W29"]]],
         expect={"W28": "gone", "W29": "gone"}),
    dict(id="R24", sheet=["CMDB_224"], title="Old record Deletion=2 (retired option): no crash, CIs unchanged",
         cfg={"raw": {"action_on_deletion": 2}}, actions=[["suspend", ["P09"]], ["delete", ["W30"]]],
         expect={"P09": "kept", "W30": "kept"}),
    dict(id="R25", sheet=["CMDB_225"], title="Old record Suspension=None, no Deletion key",
         cfg={"raw": {"action_on_suspension": 0}}, actions=[["delete", ["W31"]]], expect={"W31": "kept"}),
    dict(id="R26", sheet=["CMDB_226"], title="Suspend then delete within seconds: delete wins",
         cfg=C(3, 1, sv="Maintenance"), actions=[["suspend", ["W32"], 3], ["delete", ["W32"]]], expect={"W32": "gone"}),
    dict(id="R27", sheet=["CMDB_227"], title="Suspend then activate within seconds: ends Operational",
         cfg=C(3, 0, sv="Maintenance"), actions=[["suspend", ["P10"], 3], ["activate", ["P10"]]], expect={"P10": "kept"}),
    dict(id="R28", sheet=["CMDB_228"], title="Suspend a monitor whose CI was deleted by hand: no CI re-created",
         cfg=C(3, 0, sv="Decommissioned"), actions=[["handdel", ["W33"], 5], ["suspend", ["W33"]]], expect={"W33": "gone"}),
    dict(id="R29", sheet=["CMDB_229"], title="Delete a monitor whose CI was deleted by hand: no CI re-created",
         cfg=C(0, 1), actions=[["handdel", ["W34"], 5], ["delete", ["W34"]]], expect={"W34": "gone"}),
    dict(id="R30", sheet=["CMDB_217"], title="Bulk delete when one CI was already hand-deleted: the other CI goes",
         cfg=C(0, 1), actions=[["handdel", ["W35"], 5], ["bulk_delete", ["W35", "W36"]]], expect={"W35": "gone", "W36": "gone"}),
    dict(id="R31", sheet=["CMDB_230"], title="CMDB switched off: suspend/delete must not touch CIs",
         cfg={"raw": {"cmdb_integration": False, "action_on_suspension": 1, "action_on_deletion": 1}},
         actions=[["suspend", ["W37"]], ["delete", ["W38"]]], expect={"W37": "kept", "W38": "kept"}),
    dict(id="R32", sheet=["CMDB_218"], title="Resume after Custom Maintenance: CI back to Operational",
         cfg=C(3, 0, sv="Maintenance"), actions=[["suspend", ["W39"]]], expect={"W39": "Maintenance"},
         later=[["activate", ["W39"]]], final={"W39": "Operational"}),
    dict(id="R33", sheet=["CMDB_219"], title="Resume after Delete suspension: a new CI is created",
         cfg=C(1, 0), actions=[["suspend", ["W40"]]], expect={"W40": "gone"},
         later=[["activate", ["W40"]]], final={"W40": "exists"}),
]

# ---------------- new-monitor sync and fields (batched per 10-minute sync) ----------------
# phase B: these monitors are created and must sync with NO integration change
SYNC_LABELS = ["F01", "F02", "F03", "G01", "G02", "G03", "G04", "G05", "G06", "G07", "G08", "H01", "H02", "H03", "H04"]
# phase C: edits done together, checked after the next 10-minute sync
EDITS = [
    dict(id="E01", sheet=["CMDB_106", "CMDB_143", "CMDB_144"], label="G01", do="rename", title="Ping rename updates the same CI"),
    dict(id="E02", sheet=["CMDB_98"], label="H01", do="rename", title="Port rename updates the same CI"),
    dict(id="E03", sheet=["CMDB_108", "CMDB_141"], label="G02", do="host", title="Ping host change reaches the CI"),
    dict(id="E04", sheet=["CMDB_100", "CMDB_104"], label="H02", do="host", title="Port host change reaches the CI"),
    dict(id="E05", sheet=["CMDB_155"], label="G03", do="tag", title="Ping tags reach the CI"),
    dict(id="E06", sheet=["CMDB_155"], label="F01", do="tag", title="Website tags reach the CI"),
    dict(id="E07", sheet=["CMDB_152"], label="G04", do="special", title="Special characters in name sync safely"),
    dict(id="E08", sheet=["CMDB_153"], label="G05", do="long", title="Very long name does not break sync"),
    dict(id="E09", sheet=["CMDB_151"], label="G06", do="collide", other="G07", title="Name collision keeps both CIs apart"),
    dict(id="E10", sheet=["CMDB_150"], label="H03", do="rename3", title="Three renames in one window end with the last name"),
    dict(id="E11", sheet=["CMDB_148", "CMDB_149"], label="G08", do="frequency", title="Unmapped field change: no garbage written"),
]
# phase D: after phase C sync
FOLLOW = [
    dict(id="E12", sheet=["CMDB_99", "CMDB_107"], label="G01", do="revert", title="Ping name reverted to the first name"),
    dict(id="E13", sheet=["CMDB_101", "CMDB_109"], label="F02", do="handdel", title="Hand-deleted CI comes back on re-sync"),
    dict(id="E14", sheet=["CMDB_103", "CMDB_112", "CMDB_124"], label="H04", do="readd", title="Delete and re-add same host: one CI, no duplicate"),
]
