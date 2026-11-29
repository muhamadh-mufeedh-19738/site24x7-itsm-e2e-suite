// =====================================================================
// DUMMY job - Notification Template options preview
// Shows the same Build with Parameters options as the real NT job.
// It does NOTHING: no login, no secrets, no tickets, no account change.
// It only prints what the real job WOULD run. Safe to delete afterwards.
// =====================================================================

pipeline {
    agent any

    parameters {
        choice(name: 'ACCOUNT', choices: ['automation', 'tpt', 'tpt1'], description: 'Which Site24x7 account to test.')
        choice(name: 'GRID', choices: ['integrations-qa', 'eum-dev', 's247integrations', 'pmclient'], description: 'Which grid. Nothing is deployed: the build already on the grid is tested.')
        booleanParam(name: 'SDP_OD', defaultValue: true, description: 'INTEGRATIONS (untick to skip): ServiceDesk Plus Cloud (SDP OD)')
        booleanParam(name: 'SERVICENOW_INCIDENT', defaultValue: true, description: 'ServiceNow - Incident')
        booleanParam(name: 'SERVICENOW_EVENTS', defaultValue: true, description: 'ServiceNow - Events')
        booleanParam(name: 'HALOITSM', defaultValue: true, description: 'HaloITSM')
        booleanParam(name: 'FRESHSERVICE', defaultValue: true, description: 'Freshservice')
        choice(name: 'RUN_TYPE', choices: ['Basic sanity (25-30 min)', 'Full sanity (about 4 hours)'], description: 'Basic = both templates, real DOWN/TROUBLE/CRITICAL/UP alerts, main sheet cases. Full = everything, plus every field value and every edge case.')
        string(name: 'TEST_NOTES', defaultValue: '', description: 'Why this run (shown on the build page), e.g. "build 29 Nov"')
    }

    stages {
        stage('Preview only (nothing is tested)') {
            steps {
                script {
                    if (params.RUN_TYPE == null) {
                        error('The options are not loaded yet (normal on the very first build). Click "Build with Parameters" again.')
                    }
                    def picked = []
                    if (params.SDP_OD)              { picked << 'SDP OD' }
                    if (params.SERVICENOW_INCIDENT) { picked << 'ServiceNow Incident' }
                    if (params.SERVICENOW_EVENTS)   { picked << 'ServiceNow Events' }
                    if (params.HALOITSM)            { picked << 'HaloITSM' }
                    if (params.FRESHSERVICE)        { picked << 'Freshservice' }
                    if (picked.isEmpty()) {
                        error('Tick at least one integration.')
                    }
                    String level = params.RUN_TYPE.startsWith('Full') ? 'full' : 'basic'
                    echo '================ DUMMY RUN - NOTHING IS TESTED ================'
                    echo "Account      : ${params.ACCOUNT}"
                    echo "Grid         : ${params.GRID}"
                    echo "Integrations : ${picked.join(', ')}"
                    echo "Run type     : ${params.RUN_TYPE}"
                    echo "Notes        : ${params.TEST_NOTES ?: '-'}"
                    echo "The real job would test ${picked.size()} integration(s) at level '${level}'."
                    echo '==============================================================='
                    currentBuild.displayName = "#${env.BUILD_NUMBER} DUMMY ${params.ACCOUNT} | ${level} | ${picked.size()} integ"
                    if (params.TEST_NOTES) { currentBuild.description = params.TEST_NOTES }
                }
            }
        }
    }
}
