"""Guardrails that decide whether a write may even reach the approval queue."""
import pytest

from app import policy


def check(tool, **args):
    return policy._check(tool, args)


def test_allowed_workload_restart_outside_platform_namespaces():
    assert check("downstream_rollout_restart", cluster="c", namespace="demo", kind="deployment", name="web") is None


@pytest.mark.parametrize("ns", ["kube-system", "cattle-system", "cattle-fleet-system", "fleet-default",
                                "harvester-system", "longhorn-system", "cert-manager", "rancher-aiops"])
def test_platform_namespaces_are_protected(ns):
    assert "protected" in check("mcp_patchKubernetesResource", cluster="c", namespace=ns, kind="Deployment", name="x")
    assert "protected" in check("downstream_rollout_restart", cluster="c", namespace=ns, kind="deployment", name="x")


def test_unknown_write_tools_are_refused():
    assert "allowed-action list" in check("delete_everything")


@pytest.mark.parametrize("kind", ["Secret", "ClusterRoleBinding", "RoleBinding", "Role", "ServiceAccount",
                                  "CustomResourceDefinition", "MutatingWebhookConfiguration", "NetworkPolicy"])
def test_mcp_create_patch_refuses_sensitive_kinds(kind):
    for tool in ("mcp_createKubernetesResource", "mcp_patchKubernetesResource"):
        assert "not allowed" in check(tool, cluster="c", namespace="demo", kind=kind, name="x")


def test_mcp_cluster_scoped_resources_refused():
    assert "cluster-scoped" in check("mcp_createKubernetesResource", cluster="c", namespace="", kind="ConfigMap", name="x")


def test_mcp_configmap_in_app_namespace_allowed():
    assert check("mcp_createKubernetesResource", cluster="c", namespace="demo", kind="ConfigMap", name="x") is None


def test_node_pool_scaling_limits():
    assert check("mcp_scaleClusterNodePool", cluster="c", nodePoolName="p", amountToAdd=1) is None
    assert "limited" in check("mcp_scaleClusterNodePool", cluster="c", nodePoolName="p", amountToAdd=5)
    assert "limited" in check("mcp_scaleClusterNodePool", cluster="c", nodePoolName="p", amountToSubtract=3)
    assert "zero" in check("mcp_scaleClusterNodePool", cluster="c", nodePoolName="p", desiredSize=0)


def test_observe_mode_blocks_everything(monkeypatch):
    monkeypatch.setattr(policy, "MODE", "observe")
    assert "observe" in check("fleet_force_redeploy", gitrepo="g", namespace="fleet-local")
