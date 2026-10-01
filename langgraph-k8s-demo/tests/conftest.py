"""Unit tests run without a cluster, an LLM or a database: mock K8s tools, default k8s toolset."""
import os
import sys
from pathlib import Path

os.environ.setdefault("K8S_MOCK", "1")
os.environ.setdefault("TOOLSETS", "k8s")
os.environ.setdefault("AIOPS_MODE", "propose")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
