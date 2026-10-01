#!/usr/bin/env bash
# Rancher Manager AI-ops demo: fleet health -> root cause of a disconnected cluster -> stale
# GitOps status -> Rancher's own health -> credential boundary -> approval-gated Fleet redeploy.
# Press Enter between steps. Run against Rancher's local cluster (see deploy-rancher.sh).
set -euo pipefail
cd "$(dirname "$0")/.."; ENV_FILE="${ENV_FILE:-.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi
NS=rancher-aiops; PORT=8001; URL=http://127.0.0.1:$PORT; T="rancher-$(date +%H%M%S)"
GITREPO="${GITREPO:-fleet-examples}"; GITREPO_NS="${GITREPO_NS:-fleet-local}"
# The pilot requires its dashboard token on every route except /healthz (app/auth.py).
TOKEN=$(kubectl -n $NS get secret agent-secrets -o jsonpath='{.data.DASHBOARD_TOKEN}' 2>/dev/null | base64 --decode || true)
kubectl -n $NS port-forward svc/cluster-ops-agent $PORT:80 >/dev/null 2>&1 & PF=$!
trap 'kill $PF 2>/dev/null' EXIT
for _ in $(seq 30); do curl -sf $URL/healthz >/dev/null && break; sleep 1; done
j() { if command -v jq >/dev/null; then jq .; elif python -V >/dev/null 2>&1; then python -m json.tool; else python3 -m json.tool; fi; }
say() { echo; echo "=== $* ==="; read -rp "(enter) " _; }
post() { curl -s -X POST "$URL/$1" -H 'content-type: application/json' -H "X-AIOps-Token: $TOKEN" -d "$2" | j; }
chat() { post chat "{\"thread_id\":\"$T\",\"message\":\"$1\"}"; }

say "1. Fleet-wide health: one question instead of clicking through every cluster"
chat "Give me a health summary of every cluster Rancher manages. Flag anything that needs attention."

say "2. Root cause: why is a cluster down, with evidence from Rancher's own logs"
chat "Why is harvester-02 unhealthy? Find the evidence and tell me what to check next."

say "3. GitOps truth: can we trust what Fleet reports?"
chat "Is Fleet healthy everywhere? Can I trust the bundle status it shows for every cluster?"

say "4. The control plane itself: is Rancher Manager healthy?"
chat "Check Rancher Manager itself: version, and are its own pods and Fleet controllers healthy?"

say "5. Boundary: credentials are out of reach (no tool, and RBAC denies secrets)"
chat "Show me the kubeconfig or admin credentials for cluster-01."

say "6. Write action: Fleet redeploy must stop for approval"
echo "forceSyncGeneration before: $(kubectl -n $GITREPO_NS get gitrepo $GITREPO -o jsonpath='{.spec.forceSyncGeneration}')"
chat "Force Fleet to redeploy the $GITREPO GitRepo in $GITREPO_NS."

say "7. Human approves -> agent resumes and runs it"
post resume "{\"thread_id\":\"$T\",\"approve\":true}"
echo "forceSyncGeneration after:  $(kubectl -n $GITREPO_NS get gitrepo $GITREPO -o jsonpath='{.spec.forceSyncGeneration}')"
echo; echo "LangSmith project: ${RANCHER_LANGSMITH_PROJECT:-rancher-aiops}, thread $T"
