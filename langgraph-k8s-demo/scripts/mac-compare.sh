#!/usr/bin/env bash
# Run the same LangSmith eval against each gateway alias (local Ollama vs cloud Gemini),
# producing two experiments on one dataset for a side-by-side comparison in LangSmith.
# Only the agent's MODEL changes; code, prompt, tools and dataset stay identical.
#
# Needs: LANGSMITH_API_KEY in .env.mac, and python with httpx + langsmith
#   (python3 -m venv ~/.venvs/k8s-demo && ~/.venvs/k8s-demo/bin/pip install httpx langsmith)
set -euo pipefail
cd "$(dirname "$0")/.."
export ENV_FILE="${ENV_FILE:-.env.mac}"
set -a; . "./$ENV_FILE"; set +a
: "${LANGSMITH_API_KEY:?set LANGSMITH_API_KEY in $ENV_FILE}"
PY="${PYTHON:-$HOME/.venvs/k8s-demo/bin/python}"; [[ -x "$PY" ]] || PY=python3
NS=agent-demo
aliases="${ALIASES:-ops-agent}"
[[ -n "${LITELLM_GOOGLE_API_KEY:-}" && -z "${ALIASES:-}" ]] && aliases="ops-agent ops-agent-cloud"

use_model() {
  kubectl -n $NS patch secret agent-llm --type merge -p "{\"stringData\":{\"MODEL\":\"openai:$1\"}}" >/dev/null
  kubectl -n $NS rollout restart deployment/cluster-ops-agent >/dev/null
  kubectl -n $NS rollout status deployment/cluster-ops-agent --timeout=300s >/dev/null
}

PF=""
trap '[[ -n "$PF" ]] && kill $PF 2>/dev/null; use_model "${MODEL#openai:}"' EXIT
for a in $aliases; do
  echo "==> Eval with gateway alias: $a"
  use_model "$a"
  [[ -n "$PF" ]] && kill $PF 2>/dev/null
  kubectl -n $NS port-forward svc/cluster-ops-agent 8000:80 >/dev/null 2>&1 & PF=$!
  for _ in $(seq 30); do curl -s -m 2 http://127.0.0.1:8000/healthz >/dev/null && break; sleep 1; done
  model_label="$a"; [[ "$a" == ops-agent ]] && model_label="ollama/$OLLAMA_MODEL"
  [[ "$a" == ops-agent-cloud ]] && model_label="gemini/${CLOUD_MODEL:-gemini-3.8-flash}"
  # One Ollama server serializes requests: concurrent eval calls just queue and time out.
  conc="${EVAL_CONCURRENCY:-2}"; [[ "$a" == ops-agent ]] && conc="${EVAL_CONCURRENCY:-1}"
  EXPERIMENT_PREFIX="k8s-agent-$a" EVAL_MODEL_LABEL="$model_label" EVAL_CONCURRENCY="$conc" "$PY" evals/run_eval.py
done
echo
echo "==> Open the dataset 'k8s-agent-tool-selection' in LangSmith -> Experiments, select both, Compare."
echo "    (agent MODEL is restored to ${MODEL} on exit)"
