#!/usr/bin/env bash
# One-time (and key-rotation) setup of the Secrets the Fleet bundles reference but never contain:
#   agent-secrets   LLM / LangSmith keys, DASHBOARD_TOKEN, RANCHER_TOKEN, SLACK_WEBHOOK_URL
#   agent-db        Postgres password (kept if it exists)
#   appco-mcp-auth  Application Collection credentials (pilot; copied from Rancher's AppCo agent)
#
#   KUBECONFIG=~/.kube/rancher-local.yaml ./scripts/bootstrap-fleet-secrets.sh rancher-aiops
#   KUBECONFIG=~/.kube/harvester-01.yaml  ./scripts/bootstrap-fleet-secrets.sh agent-demo
#
# Values come from the existing script-managed Secret agent-llm when present (copied as-is, never
# decoded or printed), else from .env (or ENV_FILE). The pilot's DASHBOARD_TOKEN is kept stable.
# Re-run any time to add/rotate SLACK_WEBHOOK_URL or AIOPS_RANCHER_TOKEN (the restricted aiops-responder
# user's token, stored as RANCHER_TOKEN) from .env; the agent is restarted to pick them up.
set -euo pipefail
cd "$(dirname "$0")/.."
# python3 may be a non-working stub on Windows (Git Bash); use whichever Python actually runs.
PY=python3; "$PY" -c "" 2>/dev/null || PY=python
NS="${1:?usage: $0 <namespace>   (rancher-aiops | agent-demo)}"
SECRET_KEYS="GOOGLE_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY LANGSMITH_API_KEY DASHBOARD_TOKEN RANCHER_TOKEN SLACK_WEBHOOK_URL"
ENV_FILE="${ENV_FILE:-.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi
echo "==> Context: $(kubectl config current-context), namespace $NS"
kubectl get ns "$NS" >/dev/null 2>&1 || kubectl create ns "$NS"

if ! kubectl -n "$NS" get secret agent-db >/dev/null 2>&1; then
  kubectl -n "$NS" create secret generic agent-db \
    --from-literal=password="$(openssl rand -hex 16 2>/dev/null || "$PY" -c "import secrets; print(secrets.token_hex(16))")"
  echo "    created agent-db"
fi

if kubectl -n "$NS" get secret agent-secrets >/dev/null 2>&1; then
  echo "    agent-secrets exists - keeping it (only adding/rotating keys from $ENV_FILE below)"
elif kubectl -n "$NS" get secret agent-llm >/dev/null 2>&1; then
  # Keep only secret keys from the script-managed Secret; non-secret settings now live in Git.
  kubectl -n "$NS" get secret agent-llm -o json | "$PY" -c '
import json, sys
s, keys = json.load(sys.stdin), sys.argv[1].split()
data = {k: v for k, v in s["data"].items() if k in keys}
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "data": data,
                  "metadata": {"name": "agent-secrets", "namespace": sys.argv[2]}}))' "$SECRET_KEYS" "$NS" \
    | kubectl apply -f - >/dev/null
  echo "    agent-secrets <- secret keys of agent-llm: $(kubectl -n "$NS" get secret agent-secrets -o json | "$PY" -c 'import json,sys; print(sorted(json.load(sys.stdin)["data"]))')"
else
  args=()
  for k in $SECRET_KEYS; do [[ -n "${!k:-}" ]] && args+=(--from-literal="$k=${!k}"); done
  [[ -n "${AIOPS_RANCHER_TOKEN:-}" ]] && args+=(--from-literal=RANCHER_TOKEN="$AIOPS_RANCHER_TOKEN")
  if [[ "$NS" == rancher-aiops && -z "${DASHBOARD_TOKEN:-}" ]]; then
    args+=(--from-literal=DASHBOARD_TOKEN="$(openssl rand -hex 16)")
  fi
  kubectl -n "$NS" create secret generic agent-secrets "${args[@]}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  echo "    agent-secrets <- $ENV_FILE"
fi

# Add/rotate optional keys from the env file (values passed via environment, never printed).
patch=$(SLACK_WEBHOOK_URL="${SLACK_WEBHOOK_URL:-}" RANCHER_TOKEN="${AIOPS_RANCHER_TOKEN:-}" "$PY" -c '
import json, os
d = {k: os.environ[k] for k in ("SLACK_WEBHOOK_URL", "RANCHER_TOKEN") if os.environ.get(k)}
print(json.dumps({"stringData": d}) if d else "")')
if [[ -n "$patch" ]]; then
  kubectl -n "$NS" patch secret agent-secrets --type merge -p "$patch" >/dev/null
  echo "    agent-secrets: added/rotated $(echo "$patch" | "$PY" -c 'import json,sys; print(sorted(json.load(sys.stdin)["stringData"]))')"
  if kubectl -n "$NS" get deploy cluster-ops-agent >/dev/null 2>&1; then
    kubectl -n "$NS" rollout restart deploy/cluster-ops-agent >/dev/null && echo "    restarted the agent to load them"
  fi
fi

if [[ "$NS" == rancher-aiops ]] && ! kubectl -n "$NS" get secret appco-mcp-auth >/dev/null 2>&1; then
  APPCO_SECRET=$(kubectl -n cattle-ai-agent-system get aiagentconfigs.ai.cattle.io -o \
    jsonpath='{range .items[?(@.spec.mcpURL=="https://mcp.apps.rancher.io")]}{.spec.authenticationSecret}{end}' 2>/dev/null || true)
  if [[ -n "$APPCO_SECRET" ]]; then
    kubectl -n cattle-ai-agent-system get secret "$APPCO_SECRET" -o json \
      | "$PY" scripts/copy_secret.py appco-mcp-auth "$NS" | kubectl apply -f - >/dev/null
    echo "    appco-mcp-auth <- $APPCO_SECRET"
  fi
fi
echo "==> Secrets ready in $NS. Fleet manages everything else from Git."
