"""Re-emit a Secret (JSON on stdin) under a new name/namespace, keeping type and data only.

  kubectl get secret src -o json | python3 scripts/copy_secret.py <new-name> <namespace> | kubectl apply -f -

Values are copied as-is (still base64) and never decoded or printed.
"""
import json
import sys

s = json.load(sys.stdin)
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": s.get("type", "Opaque"), "data": s["data"],
                  "metadata": {"name": sys.argv[1], "namespace": sys.argv[2]}}))
