"""Workspace auth-domain helper.

The destination workspace is created (with an empty ``authorizationDomain`` -- the import applies it)
via the toolkit's ``TerraWorkspace.create_workspace`` (see ``pipeline._create_workspace_resilient``).
This module extracts a workspace's auth domain(s) from a workspace response (read via the toolkit).
See docs/export_import_flow.md sections 4 and 6.
"""

from __future__ import annotations


def workspace_auth_domains(workspace: dict) -> list[str]:
    """Extract the auth-domain group names from a workspace response (for QC verification)."""
    ws = workspace.get("workspace", workspace)
    return [g["membersGroupName"] for g in (ws.get("authorizationDomain") or [])]
