#!/usr/bin/env bash
# Deploy the LangGraph cluster-ops agent to the current kube context.
#
# Required env:
#   MODEL                e.g. google_genai:gemini-2.5-flash | openai:gpt-4.1-mini | anthropic:claude-sonnet-4-5
#   GOOGLE_API_KEY, OPENAI_API_KEY or ANTHROPIC_API_KEY (matching MODEL)
# Any of these can live in ./.env (git-ignored) instead of the shell environment;
# ENV_FILE picks another file (e.g. ENV_FILE=.env.mac, used by scripts/mac-up.sh).
# Optional env:
#   LANGSMITH_API_KEY    enables tracing (strongly recommended for the demo)
#   LANGSMITH_PROJECT    default: k8s-agent-demo
#   LANGSMITH_ENDPOINT   default: https://api.smith.langchain.com
#   OPENAI_BASE_URL      point at a self-hosted vLLM/OpenAI-compatible endpoint
set -euo pipefail
cd "$(dirname "$0")/.."
ENV_FILE="${ENV_FILE:-.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; . "./$ENV_FILE"; set +a; fi

: "${MODEL:?set MODEL, e.g. export MODEL=openai:gpt-4.1-mini}"
echo "==> Context: $(kubectl config current-context)"
kubectl auth can-i create namespaces >/dev/null || { echo "Your user cannot create namespaces here"; exit 1; }

kubectl apply -f k8s/00-namespaces-and-demo-workloads.yaml

# Secrets from env vars - nothing sensitive lives in the repo.
if ! kubectl -n agent-demo get secret agent-db >/dev/null 2>&1; then
  kubectl -n agent-demo create secret generic agent-db \
    --from-literal=password="$(openssl rand -hex 16 2>/dev/null || python3 -c "import secrets; print(secrets.token_hex(16))")"
fi
args=(--from-literal=MODEL="$MODEL"
      --from-literal=LANGSMITH_PROJECT="${LANGSMITH_PROJECT:-k8s-agent-demo}"
      --from-literal=LANGSMITH_ENDPOINT="${LANGSMITH_ENDPOINT:-https://api.smith.langchain.com}")
[[ -n "${GOOGLE_API_KEY:-}" ]]    && args+=(--from-literal=GOOGLE_API_KEY="$GOOGLE_API_KEY")
[[ -n "${OPENAI_API_KEY:-}" ]]    && args+=(--from-literal=OPENAI_API_KEY="$OPENAI_API_KEY")
[[ -n "${ANTHROPIC_API_KEY:-}" ]] && args+=(--from-literal=ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY")
[[ -n "${OPENAI_BASE_URL:-}" ]]   && args+=(--from-literal=OPENAI_BASE_URL="$OPENAI_BASE_URL")
[[ -n "${SYSTEM_PROMPT_EXTRA:-}" ]] && args+=(--from-literal=SYSTEM_PROMPT_EXTRA="$SYSTEM_PROMPT_EXTRA")
if [[ -n "${LANGSMITH_API_KEY:-}" ]]; then
  args+=(--from-literal=LANGSMITH_API_KEY="$LANGSMITH_API_KEY" --from-literal=LANGSMITH_TRACING=true)
fi
kubectl -n agent-demo create secret generic agent-llm "${args[@]}" \
  --dry-run=client -o yaml | kubectl apply -f -

# Code + requirements as ConfigMaps (lab shortcut instead of an image build).
kubectl -n agent-demo create configmap agent-code --from-file=app/ \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n agent-demo create configmap agent-reqs --from-file=requirements.txt \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f k8s/10-rbac.yaml -f k8s/20-postgres.yaml -f k8s/40-networkpolicy.yaml
kubectl -n agent-demo rollout status statefulset/agent-db --timeout=180s

kubectl apply -f k8s/30-agent.yaml
kubectl -n agent-demo rollout restart deployment/cluster-ops-agent >/dev/null 2>&1 || true  # pick up code changes
kubectl -n agent-demo rollout status deployment/cluster-ops-agent --timeout=300s

echo
echo "==> Deployed. Next:"
echo "    kubectl -n agent-demo port-forward svc/cluster-ops-agent 8000:80"
echo "    ./scripts/demo.sh"
