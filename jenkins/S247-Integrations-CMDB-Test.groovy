// =====================================================================
// S247 Integrations - CMDB TEST job (ServiceDesk Plus Cloud first)
// Runs run_cmdb.py from the suite on what is ALREADY on the grid (no deploy).
//   Dry run = read-only checks: Site24x7 login, local logs, SDP CMDB access,
//             current CMDB settings. Nothing is changed on any account.
//   Plan    = HTML report of every case a full run does. Nothing is run or changed.
//   Full    = the real test: changes CMDB settings, creates "CMDB AUTO" test
//             monitors. Settings are left as the test ends (backup written).
// INTEGRATION:
//   Test existing = use the saved SDP OD integration as it is (CMDB must be Yes).
//   Re-add        = switch CMDB to No, then to Yes (new set-up), then test.
//                   Switching to No does not delete CIs (web_mon code).
// Same accounts, grids and Jenkins credentials as the other S247 jobs.
// Extra credential: S247_ZLOGS_SESSION (local-logs session, uploaded by
// jenkins_secrets.py from .zlogs_session.env). Without it logs = BLOCKED.
// =====================================================================

import groovy.transform.Field

@Field Map GRIDS = [
    'integrations-qa' : 'https://integrations-qa.localsite24x7.com',
    'eum-dev'         : 'https://eum-dev.localsite24x7.com',
    's247integrations': 'https://s247integrations.localsite24x7.com',
    'pmclient'        : 'https://pmclient.localsite24x7.com',
]

// Small Python helper. This server blocks some Linux commands for Jenkins
// (rm is "Permission denied", git is missing), so file jobs are done in Python.
@Field String SUITE_TOOLS_PY = '''
import sys, os, shutil, tarfile, glob, time

NL = chr(10)

def fail(msg, code=2):
    print("ERROR: " + msg)
    sys.exit(code)

def extract(tar_path, dest):
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)
    with tarfile.open(tar_path) as t:
        for m in t.getmembers():
            parts = m.name.split("/", 1)
            if len(parts) < 2 or not parts[1] or m.issym() or m.islnk():
                continue
            m.name = parts[1]
            if hasattr(tarfile, "data_filter"):
                t.extract(m, dest, filter="data")
            else:
                t.extract(m, dest)
    os.remove(tar_path)
    if not os.path.isfile(os.path.join(dest, "run_cmdb.py")):
        fail("run_cmdb.py was not found in the code downloaded from GitHub")
    print("Suite code downloaded OK")

def place(acct, acc_env, itsm_env, token_env):
    d = os.path.join("accounts", acct)
    if not os.path.isdir(d):
        fail("accounts/" + acct + " is not in the GitHub repo")
    tok = os.path.abspath(".token." + acct + ".env")
    itsm = os.path.join(d, ".itsm.env")
    acc = os.path.join(d, "account.env")
    shutil.copyfile(token_env, tok)
    shutil.copyfile(itsm_env, itsm)
    shutil.copyfile(acc_env, acc)
    with open(acc, "a") as f:
        f.write(NL + 'export S247_TOKEN_SCRIPT="' + os.path.abspath("get_token.sh") + '"' + NL)
        f.write('export TOKEN_ENV_FILE="' + tok + '"' + NL)
    for p in (tok, itsm, acc):
        os.chmod(p, 0o600)
    if os.path.isfile("get_token.sh"):
        os.chmod("get_token.sh", 0o755)
    print("Secrets for " + acct + " placed (workspace only, deleted after the run)")

def logs(src):
    if not src or not os.path.isfile(src):
        print("No local-logs session on Jenkins (credential S247_ZLOGS_SESSION) - logs will show BLOCKED")
        return
    shutil.copyfile(src, ".zlogs_session.env")
    os.chmod(".zlogs_session.env", 0o600)
    print("Local-logs session placed (workspace only, deleted after the run)")

def start(ws):
    out = os.path.join(ws, "suite-report")
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(out)
    with open(os.path.join(ws, ".suite_start"), "w") as f:
        f.write(str(time.time()))

def cleanup(suite):
    n = 0
    for pat in (".token.*.env", ".zlogs_session.env", "accounts/*/.itsm.env", "accounts/*/account.env",
                "accounts/*/.session*.env", "accounts/*/cmdb_backup_*.json"):
        for p in glob.glob(os.path.join(suite, pat)):
            os.remove(p)
            n += 1
    print("Secrets removed from workspace: " + str(n) + " file(s)")

TOOL_NAMES = {"sdpod": "ServiceDesk Plus Cloud (SDP OD)", "servicenow": "ServiceNow", "halo": "HaloITSM"}

def cmdbreport(ws):
    # One tool: its report is the page. Several tools: one summary page linking each tool report.
    import json
    with open(os.path.join(ws, ".suite_start")) as f:
        t0 = float(f.read().strip())
    files = [p for p in glob.glob(os.path.join(ws, "suite", "accounts", "*", "reports", "cmdb_*.html"))
             if os.path.getmtime(p) >= t0]
    if not files:
        fail("run_cmdb.py did not write a report during this run", 1)
    newest = {}
    for p in sorted(files, key=os.path.getmtime):
        name = os.path.basename(p)
        tool = next((t for t in TOOL_NAMES if "_" + t in name), "sdpod")
        newest[tool] = p
    out = os.path.join(ws, "suite-report")
    os.makedirs(out, exist_ok=True)
    tools = [t for t in TOOL_NAMES if t in newest]
    if len(tools) == 1:
        h = newest[tools[0]]
        shutil.copyfile(h, os.path.join(out, "cmdb_report.html"))
        if os.path.isfile(h[:-5] + ".json"):
            shutil.copyfile(h[:-5] + ".json", os.path.join(out, "cmdb_report.json"))
        print("CMDB report: " + h)
        return
    rows = ""
    for t in tools:
        h = newest[t]
        shutil.copyfile(h, os.path.join(out, "cmdb_report_" + t + ".html"))
        res, col = "Plan (not run)", "#5f6b7a"
        if os.path.isfile(h[:-5] + ".json"):
            shutil.copyfile(h[:-5] + ".json", os.path.join(out, "cmdb_report_" + t + ".json"))
            R = json.load(open(h[:-5] + ".json"))
            v = [c.get("verdict") for c in R.get("cases", [])]
            b = R.get("blockers", [])
            res = "PASS " + str(v.count("PASS")) + " / FAIL " + str(v.count("FAIL")) + " / BLOCKED " + str(v.count("BLOCKED"))
            if not v and b:
                res = "BLOCKED"
            if b:
                res = res + "<br><small>" + "<br>".join(x.replace("<", "&lt;") for x in b[:3]) + "</small>"
            col = "#c62828" if "FAIL" in v else ("#a15c00" if (b or "BLOCKED" in v) else "#1a7f37")
        rows += ("<tr><td><b>" + TOOL_NAMES[t] + "</b></td><td style='color:" + col + "'>" + res
                 + "</td><td><a href='cmdb_report_" + t + ".html'>Open report</a></td></tr>")
        print("CMDB report (" + t + "): " + h)
    page = ("<!doctype html><meta charset='utf-8'><title>CMDB - all tools</title>"
            "<style>body{font:14px -apple-system,Segoe UI,Arial;background:#f5f6f8;margin:0}"
            ".w{max-width:1000px;margin:0 auto;padding:28px 18px}table{border-collapse:collapse;width:100%;background:#fff;"
            "border:1px solid #e3e6ea;border-radius:10px}td,th{padding:12px 14px;border-bottom:1px solid #e3e6ea;text-align:left;"
            "vertical-align:top}th{background:#fafbfc;color:#667080;font-size:12.5px}.b{background:#0b62c4;color:#fff;"
            "border-radius:10px;padding:14px 18px;font-size:16px;font-weight:600;margin:12px 0}</style>"
            "<div class=w><h1 style='font-size:22px;margin:0'>CMDB automation - all tools</h1>"
            "<div class=b>One row per ITSM tool. Open a tool to see every case and its evidence.</div>"
            "<table><tr><th>Tool</th><th>Result</th><th></th></tr>" + rows + "</table></div>")
    with open(os.path.join(out, "cmdb_report.html"), "w") as f:
        f.write(page)

def verdicts(ws):
    import json
    bad, total = False, ""
    for p in sorted(glob.glob(os.path.join(ws, "suite-report", "cmdb_report*.json"))):
        R = json.load(open(p))
        v = [c.get("verdict") for c in R.get("cases", [])]
        total += (os.path.basename(p) + ": PASS " + str(v.count("PASS")) + "  FAIL " + str(v.count("FAIL"))
                  + "  BLOCKED " + str(v.count("BLOCKED")) + "  blockers " + str(len(R.get("blockers", []))) + NL)
        bad = bad or "FAIL" in v or "BLOCKED" in v or bool(R.get("blockers"))
    print(total)
    sys.exit(1 if bad else 0)

cmd, args = sys.argv[1], sys.argv[2:]
{"extract": extract, "place": place, "logs": logs, "start": start,
 "cleanup": cleanup, "cmdbreport": cmdbreport, "verdicts": verdicts}[cmd](*args)
'''

pipeline {
    agent { label 'built-in' }

    parameters {
        choice(name: 'ACCOUNT', choices: ['automation', 'tpt1', 'tpt'], description: 'Which Site24x7 account (its SDP OD details come from the Jenkins credentials S247_<ACCOUNT>_*).')
        choice(name: 'GRID', choices: ['integrations-qa', 'eum-dev', 's247integrations', 'pmclient'], description: 'Which grid. Nothing is deployed: the build already on the grid is tested.')
        choice(name: 'TOOL', choices: ['All 3 - SDP OD, ServiceNow, HaloITSM', 'ServiceDesk Plus Cloud (SDP OD)', 'ServiceNow', 'HaloITSM'], description: 'Which ITSM tool CMDB to test. All 3 runs them one after the other with one summary report. ServiceNow and HaloITSM use the job own integrations QA CMDB ServiceNow / QA CMDB Halo (created by a Re-add full run, one suspended alert monitor, ServiceNow ticket type None).')
        choice(name: 'INTEGRATION', choices: ['Test existing integration', 'Re-add integration (CMDB No then Yes)'], description: 'Test existing = the saved SDP OD integration as it is (CMDB must already be Yes). Re-add = switch CMDB to No, then Yes, then test (covers a new CMDB set-up).')
        choice(name: 'MODE', choices: ['Dry run - read-only checks (about 3 min)', 'Plan - HTML report of all cases, runs nothing (1 min)', 'Full run - CHANGES the account (about 4.5 h)'], description: 'Dry run and Plan change nothing. Full run changes CMDB settings and creates CMDB AUTO test monitors.')
        string(name: 'TEST_NOTES', defaultValue: '', description: 'Why this run (shown on the build page)')
    }

    environment {
        SUITE_REPO   = 'https://github.com/muhamadh-mufeedh-19738/site24x7-itsm-e2e-suite.git'
        SUITE_BRANCH = 'main'
    }

    options {
        timeout(time: 10, unit: 'HOURS')
    }

    stages {
        stage('1. Check inputs') {
            steps {
                script {
                    if (params.MODE == null) {
                        error('The boxes are not loaded yet (happens once after the job is created or updated). Click "Build with Parameters" again.')
                    }
                    String url = GRIDS[params.GRID ?: '']
                    if (url == null) {
                        error("GRID '${params.GRID}' is not known. Known grids: ${GRIDS.keySet().join(', ')}.")
                    }
                    if (params.INTEGRATION == null || params.TOOL == null) {
                        error('The boxes are not loaded yet (happens once after the job is updated). Click "Build with Parameters" again.')
                    }
                    env.CMDB_FLAG = params.MODE.startsWith('Dry') ? '--check' : (params.MODE.startsWith('Full') ? '--run' : '')
                    env.CMDB_SETUP = params.INTEGRATION.startsWith('Re-add') ? 'readd' : 'existing'
                    env.CMDB_TOOLS = params.TOOL.startsWith('All') ? 'sdpod servicenow halo' :
                                     (params.TOOL.startsWith('ServiceNow') ? 'servicenow' : (params.TOOL.startsWith('Halo') ? 'halo' : 'sdpod'))
                    String m = params.MODE.startsWith('Dry') ? 'dry run' : (params.MODE.startsWith('Full') ? 'FULL' : 'plan')
                    echo "CMDB TEST (${m}) on ${params.GRID} (${url}), account ${params.ACCOUNT}"
                    echo "  tool        : ${params.TOOL}"
                    echo "  integration : ${params.INTEGRATION}"
                    echo "  notes : ${params.TEST_NOTES ?: '-'}"
                    currentBuild.displayName = "#${env.BUILD_NUMBER} ${params.ACCOUNT} | ${params.TOOL.startsWith('All') ? 'all 3' : env.CMDB_TOOLS} | ${m} | ${env.CMDB_SETUP}"
                }
            }
        }

        stage('2. Run CMDB test (on Jenkins server)') {
            tools { nodejs 'NodeJS-22' }
            options {
                lock(resource: "account-${params.ACCOUNT}")
            }
            environment {
                PLAYWRIGHT_BROWSERS_PATH = '/var/lib/jenkins/pw-browsers'
                S247_BROWSER_CHANNEL     = 'chromium'
                S247_HISTORY_DIR         = '/var/lib/jenkins/.s247-history'
            }
            steps {
                script {
                    writeFile file: 'suite_tools.py', text: SUITE_TOOLS_PY

                    // 1) Latest suite code from GitHub
                    String ghRepo = env.SUITE_REPO.replaceFirst('^https://github.com/', '').replaceFirst('[.]git$', '')
                    withEnv(["GH_REPO=${ghRepo}"]) {
                        withCredentials([usernamePassword(credentialsId: 'GITHUB_SUITE', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
                            sh '''
                                set +x
                                echo "--- Downloading suite code: $GH_REPO (branch $SUITE_BRANCH) ---"
                                code=$(curl -sL -w "%{http_code}" -o "$WORKSPACE/suite.tar.gz" -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" "https://api.github.com/repos/$GH_REPO/tarball/$SUITE_BRANCH")
                                if [ "$code" != "200" ]; then
                                    echo "ERROR: GitHub download failed (HTTP $code). 401/404 = GITHUB_SUITE token is wrong, expired, or has no access to this repo."
                                    exit 1
                                fi
                            '''
                        }
                    }
                    sh 'set +x; python3 "$WORKSPACE/suite_tools.py" extract "$WORKSPACE/suite.tar.gz" "$WORKSPACE/suite"'
                    sh 'set +x; python3 "$WORKSPACE/suite_tools.py" start "$WORKSPACE"'

                    // 2) Plan: no login, no secrets needed. Writes the plan as an HTML report.
                    if (env.CMDB_FLAG == '') {
                        sh 'set +x; cd "$WORKSPACE/suite" && for t in $CMDB_TOOLS; do python3 run_cmdb.py --account "$ACCOUNT" --grid "$GRID" --tool "$t" --setup "$CMDB_SETUP" < /dev/null || true; done'
                        sh 'set +x; python3 "$WORKSPACE/suite_tools.py" cmdbreport "$WORKSPACE"'
                        publishHTML(target: [
                            allowMissing         : false,
                            alwaysLinkToLastBuild: true,
                            keepAll              : true,
                            reportDir            : 'suite-report',
                            reportFiles          : 'cmdb_report.html',
                            reportName           : 'CMDB Report'
                        ])
                        archiveArtifacts artifacts: 'suite-report/**', allowEmptyArchive: false
                        if (params.TEST_NOTES) { currentBuild.description = params.TEST_NOTES }
                        echo "PLAN ONLY: nothing was changed. Open 'CMDB Report' on the left."
                        return
                    }

                    // 3) Dry run / Full run: account secrets + local-logs session, login, read-only checks
                    String A = params.ACCOUNT.toUpperCase()
                    def creds = [
                        file(credentialsId: "S247_${A}_ACCOUNT_ENV", variable: 'ACC_ENV'),
                        file(credentialsId: "S247_${A}_ITSM_ENV",    variable: 'ITSM_ENV'),
                        file(credentialsId: "S247_${A}_TOKEN_ENV",   variable: 'TOKEN_ENV')
                    ]
                    int rc = 2
                    try {
                        // Logs session is optional: without it the report says BLOCKED for logs
                        String zl = ''
                        try {
                            withCredentials([file(credentialsId: 'S247_ZLOGS_SESSION', variable: 'ZL')]) {
                                sh 'set +x; cp "$ZL" "$WORKSPACE/.zl_tmp" && chmod 600 "$WORKSPACE/.zl_tmp"'
                                zl = "${env.WORKSPACE}/.zl_tmp"
                            }
                        } catch (e) {
                            echo "No Jenkins credential S247_ZLOGS_SESSION yet: local logs will be BLOCKED."
                        }
                        withEnv(["ZL_FILE=${zl}"]) {
                            withCredentials(creds) {
                                rc = sh(returnStatus: true, script: '''
                                    set +x
                                    cd "$WORKSPACE/suite" || exit 2
                                    python3 "$WORKSPACE/suite_tools.py" place "$ACCOUNT" "$ACC_ENV" "$ITSM_ENV" "$TOKEN_ENV" || exit 2
                                    python3 "$WORKSPACE/suite_tools.py" logs "$ZL_FILE"

                                    echo "--- Installing Playwright + Chromium (cached after first run) ---"
                                    npm install --no-audit --no-fund --no-save playwright > /dev/null || exit 2
                                    npx playwright install chromium || exit 2

                                    echo "--- Site24x7 login (read-only) ---"
                                    python3 itsm.py --grid "$GRID" --account "$ACCOUNT" --login-only < /dev/null || exit 2

                                    worst=0
                                    for t in $CMDB_TOOLS; do
                                        echo "--- Running: python3 run_cmdb.py --account $ACCOUNT --grid $GRID --tool $t --setup $CMDB_SETUP $CMDB_FLAG ---"
                                        # Jenkins runs sh with -e: "|| r=$?" keeps a blocked tool from stopping the next one
                                        r=0
                                        python3 run_cmdb.py --account "$ACCOUNT" --grid "$GRID" --tool "$t" --setup "$CMDB_SETUP" $CMDB_FLAG < /dev/null || r=$?
                                        if [ $r -gt $worst ]; then worst=$r; fi
                                    done
                                    exit $worst
                                ''')
                            }
                        }
                    } catch (e) {
                        if (!String.valueOf(e.message).toLowerCase().contains('credentials')) { throw e }
                        error("COULD NOT LOAD SECRETS for account '${params.ACCOUNT}': ${e.message}")
                    } finally {
                        sh 'set +x; python3 "$WORKSPACE/suite_tools.py" cleanup "$WORKSPACE/suite" || echo "WARNING: could not clean secrets"; python3 -c "import os; p=os.path.join(os.environ[\'WORKSPACE\'], \'.zl_tmp\'); os.path.isfile(p) and os.remove(p)"'
                    }
                    echo "CMDB run finished with exit code ${rc}  (0 = OK, 2 = blocked)"

                    // 4) Publish THIS run's report
                    int found = sh(returnStatus: true, script: 'set +x; python3 "$WORKSPACE/suite_tools.py" cmdbreport "$WORKSPACE"')
                    if (found == 0) {
                        publishHTML(target: [
                            allowMissing         : false,
                            alwaysLinkToLastBuild: true,
                            keepAll              : true,
                            reportDir            : 'suite-report',
                            reportFiles          : 'cmdb_report.html',
                            reportName           : 'CMDB Report'
                        ])
                        archiveArtifacts artifacts: 'suite-report/**', allowEmptyArchive: false
                        if (params.TEST_NOTES) { currentBuild.description = params.TEST_NOTES }
                    }
                    if (found != 0) {
                        error("NO CMDB REPORT (exit code ${rc}). Read the output above for the reason.")
                    }
                    if (env.CMDB_FLAG == '--run') {
                        // Full run: the verdicts are in the report
                        int bad = sh(returnStatus: true, script: 'set +x; python3 "$WORKSPACE/suite_tools.py" verdicts "$WORKSPACE"')
                        if (rc == 0 && bad == 0) {
                            echo "FULL RUN: ALL PASS for '${params.ACCOUNT}'. Open 'CMDB Report'."
                        } else {
                            unstable("FULL RUN: FAIL / BLOCKED cases for '${params.ACCOUNT}'. Open 'CMDB Report'.")
                        }
                    } else if (rc == 0) {
                        echo "DRY RUN OK for '${params.ACCOUNT}'. Open 'CMDB Report' on the left. Nothing was changed."
                    } else {
                        unstable("DRY RUN BLOCKED for '${params.ACCOUNT}'. Open 'CMDB Report': the blockers are listed at the top. Nothing was changed.")
                    }
                }
            }
        }
    }
}
