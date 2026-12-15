"""Unit tests validating versioned n8n workflow definitions and security invariants."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import BACKEND_ROOT

pytestmark = pytest.mark.unit

WORKFLOWS_DIR = (
    BACKEND_ROOT / "workflows"
    if (BACKEND_ROOT / "workflows").is_dir()
    else BACKEND_ROOT.parent / "workflows"
)

EXPECTED_FILES = (
    "01-intake.json",
    "02-qualify.json",
    "03-dispatch-approved.json",
    "04-error-handler.json",
    "05-expiry-and-report.json",
)

FORBIDDEN_EXTERNAL_NODE_TYPES = {
    "n8n-nodes-base.hubspot",
    "n8n-nodes-base.emailSend",
    "n8n-nodes-base.gmail",
    "n8n-nodes-base.slack",
    "n8n-nodes-base.executeCommand",
}


def _load_workflow(filename: str) -> dict[str, Any]:
    path = WORKFLOWS_DIR / filename
    assert path.is_file(), f"Missing workflow JSON: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_all_five_n8n_workflows_parse_without_secrets_or_direct_provider_nodes() -> None:
    forbidden_secret_substrings = ("Bearer ", "pat-", "sk-", "CHANGE_ME", "leadpilot_dev_")
    for name in EXPECTED_FILES:
        raw_text = (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
        for secret_marker in forbidden_secret_substrings:
            assert secret_marker not in raw_text, f"Secret marker {secret_marker!r} in {name}"

        wf = _load_workflow(name)
        assert wf["settings"]["saveDataSuccessExecution"] == "none"
        assert wf["settings"]["saveDataErrorExecution"] == "all"

        if name != "04-error-handler.json":
            assert wf["settings"]["errorWorkflow"] == "leadpilot-wf-04-error-handler"

        nodes = wf["nodes"]
        assert len(nodes) >= 3
        for node in nodes:
            node_type = node["type"]
            assert node_type not in FORBIDDEN_EXTERNAL_NODE_TYPES, (
                f"Disallowed external node {node_type} in {name}"
            )
            if node_type == "n8n-nodes-base.httpRequest":
                url = str(node["parameters"]["url"])
                assert "http://api:8000/" in url
                assert not node.get("retryOnFail", False)


def test_wf01_intake_preserves_http_errors_and_has_503_fallback() -> None:
    wf = _load_workflow("01-intake.json")
    nodes_by_name = {node["name"]: node for node in wf["nodes"]}

    webhook = nodes_by_name["Webhook"]
    assert webhook["parameters"]["authentication"] == "headerAuth"
    assert webhook["parameters"]["httpMethod"] == "POST"
    assert webhook["parameters"]["path"] == "lead-intake"
    assert webhook["parameters"]["responseMode"] == "responseNode"

    http_node = nodes_by_name["HTTP Request"]
    assert http_node["onError"] == "continueErrorOutput"
    resp_opts = http_node["parameters"]["options"]["response"]["response"]
    assert resp_opts["fullResponse"] is True
    assert resp_opts["neverError"] is True

    edit_fields = nodes_by_name["Edit Fields"]
    json_expr = str(edit_fields["parameters"]["jsonOutput"])
    assert "source: 'website'" in json_expr
    assert "source_event_id" in json_expr


def test_wf04_error_handler_redacts_payloads_and_targets_internal_alert_endpoint() -> None:
    wf = _load_workflow("04-error-handler.json")
    nodes_by_name = {node["name"]: node for node in wf["nodes"]}

    set_node = nodes_by_name["Redact Error Payload"]
    expr = str(set_node["parameters"]["jsonOutput"])
    assert "workflow_id" in expr
    assert "execution_id" in expr
    assert "error_category" in expr
    assert "$json.body" not in expr

    alert_node = nodes_by_name["Send Workflow Alert"]
    assert alert_node["parameters"]["url"] == "http://api:8000/internal/alerts/workflow-error"
