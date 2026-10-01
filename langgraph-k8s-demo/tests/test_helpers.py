"""Pure helpers: MCP output compaction, Rancher quantity/time formatting, workload ownership, toolsets."""
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from app import mcp_common, toolsets
from app.downstream_tools import _owner
from app.rancher_tools import _ago, _gi, _stale


def test_mcp_text_keeps_llm_part_and_drops_noise():
    raw = json.dumps({"llm": [{"metadata": {"name": "p", "managedFields": [{"x": 1}],
                                            "annotations": {"short": "ok", "long": "y" * 500}}}],
                      "uiContext": {"big": "z" * 10000}})
    out = json.loads(mcp_common.text(raw))
    assert out == [{"metadata": {"name": "p", "annotations": {"short": "ok"}}}]


def test_mcp_text_caps_size_and_handles_content_blocks():
    out = mcp_common.text([{"type": "text", "text": "a" * 20000}])
    assert len(out) < mcp_common.MAX_CHARS + 100 and "truncated" in out


@pytest.mark.parametrize("q,expected", [("16377032Ki", "15.6Gi"), ("2520Mi", "2.5Gi"), ("4Gi", "4.0Gi"), (None, "?")])
def test_memory_quantity(q, expected):
    assert _gi(q) == expected


def test_age_and_staleness():
    now = dt.datetime.now(dt.timezone.utc)
    iso = lambda d: (now - d).isoformat().replace("+00:00", "Z")  # noqa: E731
    assert _ago(iso(dt.timedelta(minutes=5))) == "5m ago"
    assert _ago(iso(dt.timedelta(days=3))) == "3d ago"
    assert _ago(None) == "never"
    assert not _stale(iso(dt.timedelta(minutes=14)))   # healthy Fleet agents check in ~every 15 min
    assert _stale(iso(dt.timedelta(minutes=40)))
    assert _stale(None)


def test_owner_maps_replicaset_pods_to_deployment():
    pod = SimpleNamespace(metadata=SimpleNamespace(
        name="web-76b79c7cdc-9xpts", labels={"pod-template-hash": "76b79c7cdc"},
        owner_references=[SimpleNamespace(kind="ReplicaSet", name="web-76b79c7cdc")]))
    assert _owner(pod) == "Deployment/web"


def test_unknown_toolset_rejected():
    with pytest.raises(ValueError):
        toolsets.load(["nope"])


def test_k8s_toolset_shape():
    tools, writes, _ = toolsets.load(["k8s"])
    assert {t.name for t in writes} == {"restart_deployment"}
    assert {"list_pods", "get_pod_logs"} <= {t.name for t in tools}
