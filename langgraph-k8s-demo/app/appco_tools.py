"""SUSE Application Collection MCP server (https://mcp.apps.rancher.io) - the server behind Rancher's
"SUSE-Application-Collection" agent - exposed as `appco_<tool>`. Read-only:

  search_applications, get_application_details, get_helm_chart_documentation,
  get_container_image_documentation

Used in triage to recommend supported, hardened SUSE images/charts and the right chart values.
Auth: HTTP Basic with the Application Collection credentials already configured in Rancher; the
deploy script copies that Secret into rancher-aiops and the pod reads it via envFrom (prefix APPCO_),
so the values never pass through scripts or this repo.

  APPCO_MCP_URL                     default https://mcp.apps.rancher.io
  APPCO_username, APPCO_password    from Secret appco-mcp-auth

Enable with TOOLSETS=...,appco.
"""
import base64
import logging
import os

from app import mcp_common

log = logging.getLogger("aiops.mcp")
URL = os.environ.get("APPCO_MCP_URL", "https://mcp.apps.rancher.io")
# Only these known read-only tools are exposed; anything the server adds later is ignored until reviewed.
READ = {"search_applications", "get_application_details", "get_helm_chart_documentation",
        "get_container_image_documentation"}


def _load():
    user, pw = os.environ.get("APPCO_username"), os.environ.get("APPCO_password")
    if not (user and pw):
        log.warning("appco toolset needs APPCO_username/APPCO_password (Secret appco-mcp-auth); loading no tools")
        return []
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    server = mcp_common.load_server("appco", URL, {"Authorization": f"Basic {auth}"})
    if server.keys() - READ:
        log.info("Application Collection MCP offers unreviewed tools (not exposed): %s", sorted(server.keys() - READ))
    return [mcp_common.wrap(server[n], f"appco_{n}", "(SUSE Application Collection, read-only)")
            for n in sorted(READ & server.keys())]


def reload():
    """Retry loading (the MCP server may have been unreachable at startup). See toolsets.load(refresh=True)."""
    global READ_TOOLS, ALL_TOOLS
    READ_TOOLS = ALL_TOOLS = _load()


READ_TOOLS, WRITE_TOOLS, ALL_TOOLS = [], [], []
reload()
