#!/usr/bin/env bash
# Interview demo: diagnosis -> RBAC boundary -> human approval -> pod killed mid-approval
# -> resume from Postgres checkpoint. Press Enter between steps.
set -euo pipefail
cd "$(dirname "$0")/.."; ENV_FILE="${ENV_FILE:-.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi
NS=agent-demo; URL=http://127.0.0.1:8000; T="demo-$(date +%H%M%S)"
PF_PID=""
pf() {
  [[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true
  kubectl -n $NS port-forward svc/cluster-ops-agent 8000:80 >/dev/null 2>&1 & PF_PID=$!
  for _ in $(seq 30); do curl -sf $URL/healthz >/dev/null && return; sleep 1; done
  echo "agent not reachable"; exit 1
}
trap '[[ -n "$PF_PID" ]] && kill $PF_PID 2>/dev/null' EXIT
j() { if command -v jq >/dev/null; then jq .; elif python -V >/dev/null 2>&1; then python -m json.tool; else python3 -m json.tool; fi; }
say() { echo; echo "=== $* ==="; read -rp "(enter) " _; }
post() { curl -s -X POST "$URL/$1" -H 'content-type: application/json' -d "$2" | j; }

pf
say "0. Which pod is serving (thread id: $T)"
curl -s $URL/healthz | j

say "1. Diagnose: agent picks read-only tools itself, down to the root cause in the logs"
post chat "{\"thread_id\":\"$T\",\"message\":\"Anything unhealthy in the demo namespace? Find the root cause.\"}"

say "2. Least privilege: ask about a namespace its ServiceAccount cannot read"
post chat "{\"thread_id\":\"$T\",\"message\":\"Now list pods in kube-system.\"}"

say "3. Write action: agent must stop and ask for approval"
post chat "{\"thread_id\":\"$T\",\"message\":\"Restart the payments-api deployment in demo.\"}"

say "4. Chaos: delete the agent pod while the approval is pending"
kubectl -n $NS delete pod -l app=cluster-ops-agent --wait=false
kubectl -n $NS rollout status deployment/cluster-ops-agent --timeout=300s
pf
curl -s $URL/healthz | j

say "5. New pod, same thread: state came back from the Postgres checkpointer"
curl -s "$URL/threads/$T" | j

say "6. Human approves -> graph resumes exactly at the interrupt"
post resume "{\"thread_id\":\"$T\",\"approve\":true}"

say "7. Proof the restart really happened"
kubectl -n demo get deploy payments-api -o jsonpath='{.spec.template.metadata.annotations}'; echo
echo; echo "Open LangSmith -> project '${LANGSMITH_PROJECT:-k8s-agent-demo}' and filter by thread $T"
