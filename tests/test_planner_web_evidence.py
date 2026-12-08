"""Real web adapters must preserve useful evidence in the next planner prompt."""
from __future__ import annotations
from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context import prompt as legacy_prompt

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from general_agent_tools import web_fetch, web_search
from pdf_document_reader import pdf_options, set_pdf_next_request
from backend.tools.contracts import PlannerCatalogSnapshot
from runtime_planner_service import RuntimePlannerService
from backend.context.observations import planner_read_output_evidence


@pytest.fixture(scope="module")
def web_adapters():
    tree = ast.parse((Path(__file__).resolve().parents[1] / "backend/tools/general.py").read_text(encoding="utf-8"))
    names = {"general_web_fetch_tool", "general_web_search_tool"}
    nodes = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
    assert len(nodes) == 2
    return compile(ast.Module(body=nodes, type_ignores=[]), "actual_dashboard_web_adapters", "exec")


def projected(web_adapters, tool, html, params):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, text=html, headers={"content-type": "text/html"}, request=request,
    )))
    env = {"Any": object, "json": json, "general_params": dict,
           "pdf_options": pdf_options, "set_pdf_next_request": set_pdf_next_request,
           "bounded_int": lambda value, default, maximum: min(int(value), maximum),
           "general_web_fetch": lambda *args, **kwargs: web_fetch(*args, client=client, **kwargs),
           "general_web_search": lambda *args, **kwargs: web_search(*args, client=client, **kwargs)}
    exec(web_adapters, env)
    try:
        result = env[f"general_{tool}_tool"](params)
    finally:
        client.close()
    service = RuntimePlannerService(catalog=SimpleNamespace(read=lambda *args, **kwargs: PlannerCatalogSnapshot()), desktop=None)
    prompt = legacy_prompt.build_llm_plan_prompt(service.projection, "Explain the requested page", [], loop_state=[{
        "tool": f"vrcforge_{tool}", "status": "executed", "actionId": "web-call-1",
        "result": result, "outcome": {"status": "ok", "verification": {"state": "passed"}},
    }])
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, service.projection, {"tool": f"vrcforge_{tool}", "result": result})
    evidence = json.loads(observation.split("; readEvidence=", 1)[1]) if "; readEvidence=" in observation else {}
    return result, prompt, evidence


def test_fetch_real_adapter_preserves_body_title_and_public_url(web_adapters):
    url = "https://example.org/docs/setup?lang=en#install"
    html = "<html><title>Setup instructions</title><p>" + "Introduction. " * 25 + "</p><p>INSTALL_MARKER_452: use the portable archive.</p></html>"
    result, prompt, evidence = projected(web_adapters, "web_fetch", html, {"url": url})
    assert "INSTALL_MARKER_452" in result["text"]
    assert "INSTALL_MARKER_452" in prompt
    assert evidence["title"] == "Setup instructions"
    assert evidence["url"] == url
    assert evidence["truncated"] is False
    assert evidence["authority"] == "untrusted_tool_output"


def test_search_real_adapter_keeps_multiple_clickable_results(web_adapters):
    html = ''.join(f'<a class="result__a" href="https://example.org/docs/{i}">Guide {i}</a><a class="result__snippet">Evidence marker {i}</a>' for i in range(3))
    result, prompt, evidence = projected(web_adapters, "web_search", html, {"query": "setup"})
    assert len(result["results"]) == 3
    assert "https://example.org/docs/2" in prompt
    assert evidence["results"][2] == {"title": "Guide 2", "url": "https://example.org/docs/2", "snippet": "Evidence marker 2"}
    assert evidence["truncated"] is False


def test_web_evidence_bounds_redaction_and_honest_continuation(web_adapters):
    html = '<title>Long page</title><p>api_key=SYNTHETIC_PRIVATE_572 C:\\private\\file.txt /private/file.txt https://example.org/next ' + '"quoted" ' * 4000 + '</p>'
    _, prompt, evidence = projected(web_adapters, "web_fetch", html, {"url": "https://example.org/long"})
    from diagnostic_privacy import redact_public_evidence
    assert "SYNTHETIC_PRIVATE_572" in prompt and "/private/file.txt" in prompt
    assert r"C:\private\file.txt" in evidence["text"]
    exported = redact_public_evidence(evidence["text"])
    assert "SYNTHETIC_PRIVATE_572" not in exported and r"C:\private\file.txt" not in exported
    assert "https://example.org/next" in evidence["text"]
    assert len(json.dumps(evidence, ensure_ascii=False)) > 6000
    assert evidence["omittedChars"] == 0
    assert evidence["truncated"] == evidence["sourceTruncated"]
    if evidence["sourceTruncated"]:
        assert "no offset" in evidence["continuation"]


def test_search_projection_reports_omitted_results(web_adapters):
    html = ''.join(f'<a class="result__a" href="https://example.org/{i}">Guide {i}</a><a class="result__snippet">' + 'detail ' * 200 + '</a>' for i in range(10))
    result, _, evidence = projected(web_adapters, "web_search", html, {"query": "setup", "maxResults": 10})
    assert len(result["results"]) == 10
    assert evidence["truncated"] is False
    assert evidence["returnedItems"] == 10
    assert evidence["omittedItems"] == 10 - len(evidence["results"])
    assert evidence["omittedItems"] == 0
    assert evidence["continuation"] == ""


def test_web_projection_keeps_complete_urls_and_export_removes_credentials():
    evidence = planner_read_output_evidence("vrcforge_web_fetch", {
        "url": "https://example.org/" + "long" * 500,
        "text": "Visit https://alice:PRIVATE_CREDENTIAL_832@example.org/docs and https://example.org/?api_key=PRIVATE_KEY_921",
    })
    assert evidence["url"] == "https://example.org/" + "long" * 500
    assert evidence["truncated"] is False
    assert "https://alice:PRIVATE_CREDENTIAL_832@example.org/docs" in evidence["text"]
    assert "https://example.org/?api_key=PRIVATE_KEY_921" in evidence["text"]
    from diagnostic_privacy import redact_public_evidence
    exported = redact_public_evidence(evidence)
    assert exported["url"] == evidence["url"]
    assert "PRIVATE_CREDENTIAL_832" not in json.dumps(exported)
    assert "PRIVATE_KEY_921" not in json.dumps(exported)
    assert "https://example.org/docs" in exported["text"]


def test_web_source_truncation_remains_visible_even_for_short_projection():
    evidence = planner_read_output_evidence("vrcforge_web_fetch", {
        "url": "https://example.org/", "text": "Short prefix", "truncated": True,
    })
    assert evidence["sourceTruncated"] is True
    assert evidence["truncated"] is True
    assert evidence["continuation"]
