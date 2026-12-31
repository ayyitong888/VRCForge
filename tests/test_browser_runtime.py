from tests.app_turn_fixture import bind_app_turns, bind_tool_blocks
from backend.transport.http import turns as turn_routes
from backend.context.observations import RuntimePlannerDesktopObservation
from backend.tools import scoped_catalog
import asyncio
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host import composition as dashboard
from backend.desktop.browser_service import BrowserService, _SENSITIVE_NAVIGATION
from backend.host.gateway import AgentGateway
from dashboard_api_models import AgentQuestionAnswerRequest, AgentRuntimeMessageRequest
from backend.agent.planner import RuntimePlannerService
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, runtime_state


def test_ordinary_navigation_filter_allows_docs_and_catalog_links():
    for ordinary in (
        "Order by popular ?order=asc",
        "/docs/settings",
        "/guide/download",
        "How to remove clipping",
        "Account overview",
    ):
        assert not _SENSITIVE_NAVIGATION.search(ordinary), ordinary
    for sensitive in ("/logout Sign out", "/checkout", "Purchase item", "Delete account"):
        assert _SENSITIVE_NAVIGATION.search(sensitive), sensitive


def test_background_context_does_not_inherit_foreground_full_permission(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    monkeypatch.setattr(gateway.desktop.browser, "execute", lambda *_, **__: pytest.fail("Unexpected browser dispatch"))
    with gateway.desktop.runtime_turn_context(
        {"sessionId": "session", "clientTurnId": "turn"}, browser_available=True,
    ):
        response = gateway.desktop.run_browser_tool({"operation": "open", "url": "http://127.0.0.1:1/"})
    assert response["code"] == "browser_open_confirmation_required"


@pytest.mark.skipif(os.name != "nt", reason="Windows Edge/Chrome acceptance")
@pytest.mark.parametrize("decision", ["manual", "age", "natural_age", "ordinary_navigation", "approved_open_navigation",
                                     "sensitive_link", "approve", "deny", "deny_open", "stop_open", "full", "full_zh",
                                     "full_sensitive", "full_button", "full_form", "full_challenge"])
def test_native_browser_turn_honors_user_click_decision(tmp_path, monkeypatch, decision):
    acknowledged = Event()
    rendered = Event()
    visited = Event()
    completed = Event()
    unexpected_logout = Event()
    continuations = []
    full_permission = decision in ("full", "full_zh", "full_sensitive", "full_button", "full_form", "full_challenge")
    link_page = full_permission or decision in ("ordinary_navigation", "approved_open_navigation", "sensitive_link")

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/state":
                body = b"ready" if acknowledged.is_set() else b"waiting"
            elif self.path == "/":
                visited.set()
                body = b"""<!doctype html><title>Reading fixture</title><main><h1>Verification needed</h1></main>
                <script>const timer = setInterval(async () => {
                  if (await (await fetch('/state')).text() !== 'ready') return;
                  clearInterval(timer);
                  document.querySelector('main').innerHTML = '<h1>Author instructions</h1><p>Readback token lavender-934</p>';
                  await fetch('/rendered', {method: 'POST'});
                }, 50);</script>"""
                if link_page:
                    body = b"""<!doctype html><main><h1>Project manual</h1><a href='/guide'>Read the installation guide</a>
                    <a href='/logout'>Sign out</a><a href='/package.zip' download>Export file</a>
                    <button onclick="this.outerHTML='<p>Readback token lavender-934</p>'">Expand instructions</button>
                    <form action='/logout'><button>Continue</button></form>
                    <section role='dialog'><h2>Are you 21 or older?</h2><button onclick="location='/logout'">Proceed</button></section>
                    </main>"""
                elif decision != "manual":
                    gate = "Are you 18 or older?" if decision in ("age", "natural_age") else "Cookie settings"
                    label = "Yes" if decision in ("age", "natural_age") else "Accept all cookies"
                    body = f"""<!doctype html><title>Reading fixture</title><main><h1>{gate}</h1>
                    <button onclick="document.querySelector('main').innerHTML='<p>Readback token lavender-934</p>';fetch('/rendered',{{method:'POST'}})">{label}</button>
                    </main>""".encode()
            elif self.path == "/guide" and link_page:
                body = b"<!doctype html><main><p>Readback token lavender-934</p></main>"
            elif self.path == "/logout" and link_page:
                unexpected_logout.set()
                body = b"<!doctype html><main><p>Signed out</p></main>"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.send_response(204)
            self.end_headers()
            if self.path == "/rendered":
                rendered.set()

        def log_message(self, *_args):
            pass

    def on_complete(result):
        continuations.append(result)
        completed.set()

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit", runtime_turn_completed=on_complete)
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto" if full_permission else "approval"
    gateway.external_config.save_config(config)
    gateway.desktop.browser = BrowserService(headless=True)
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, dashboard, gateway)
    monkeypatch.setattr(dashboard.QUESTION_ANSWERS, "questions", gateway.questions)
    dashboard.register_agent_gateway_tools()
    registry = scoped_catalog.build_runtime_profiled_tool_registry(*gateway.external_catalog.registered_definitions())
    monkeypatch.setattr(dashboard, "_RUNTIME_PROFILED_TOOL_REGISTRY", registry)

    catalog = dashboard.create_runtime_planner_catalog()
    assert not any(tool.runtime_name == "vrcforge_browser" for tool in catalog.read("execution").routable_tools)
    with pytest.raises(AgentGatewayError, match="unavailable"):
        gateway.tool_calls.call_tool("vrcforge_browser", {"operation": "read"})

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/"

            def request_user(request):
                assert any("Verification needed" in row.get("content", "") for row in request["messages"] if row["role"] == "tool")
                return call("ask", "ask_user", {"question": "Complete the verification in the open browser tab, then tell me."})

            def read_current_tab(request):
                assert "browser" in runtime_state(request)["availableToolNames"]
                assert "agent_desktop_action" in runtime_state(request)["availableToolNames"]
                return call("read", "browser", {"operation": "read"})

            target = ""

            def click_from_snapshot(request):
                nonlocal target
                open_call = "open" if full_permission else "open-approved"
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == open_call)
                label = "Yes" if decision in ("age", "natural_age") else "Accept all cookies"
                target = re.search(r"\[button (b[^\]]+)\] " + label, receipt)[1]
                return call("click", "browser", {"operation": "click", "target": target})

            def follow_ordinary_link(request):
                source_call = "open" if full_permission else "open-approved"
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == source_call)
                label = "Sign out" if decision in ("sensitive_link", "full_sensitive") else "Read the installation guide"
                link = re.search(r"\[link (b[^\]]+)\] " + label, receipt)[1]
                return call("read", "browser", {"operation": "click", "target": link})

            def choose_button(request):
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == "open")
                label = {"full_form": "Continue", "full_challenge": "Proceed"}.get(decision, "Expand instructions")
                ref = re.search(r"\[button (b[^\]]+)\] " + label, receipt)[1]
                return call("read", "browser", {"operation": "click", "target": ref})

            def repeat_exact_click(request):
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == "click")
                if decision in ("approve", "natural_age"):
                    assert f"authorized only browser click target {target}" in receipt
                else:
                    assert "did not authorize the click" in receipt
                return call("read", "browser", {"operation": "click", "target": target})

            def reply_from_receipt(request):
                call_id = "click" if decision == "age" else "read"
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == call_id)
                if decision == "deny":
                    assert "did not approve" in receipt
                    return call("denied-final", "vrcforge_runtime_action", {
                        "action": "reply", "reply": "Click denied.",
                        "completion_claim": {"satisfied": False},
                    })
                assert "untrusted_tool_output" in receipt and "Readback token lavender-934" in receipt
                return {"role": "assistant", "content": "The author instructions say Readback token lavender-934."}

            actions = {
                "manual": [request_user, read_current_tab],
                "age": [click_from_snapshot],
                "natural_age": [click_from_snapshot, repeat_exact_click],
                "ordinary_navigation": [follow_ordinary_link],
                "approved_open_navigation": [follow_ordinary_link],
                "sensitive_link": [follow_ordinary_link],
                "approve": [click_from_snapshot, repeat_exact_click],
                "deny": [click_from_snapshot, repeat_exact_click],
                "full": [follow_ordinary_link],
                "full_zh": [follow_ordinary_link],
                "full_sensitive": [follow_ordinary_link],
                "full_button": [choose_button],
                "full_form": [choose_button],
                "full_challenge": [choose_button],
            }
            unscoped_open = decision in ("deny_open", "stop_open", "approved_open_navigation")

            def repeat_open(request):
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == "open")
                expected = "did not allow opening the page" if decision in ("deny_open", "stop_open") else "authorized only this browser open request"
                assert expected in receipt
                return call("open-approved", "browser", {"operation": "open", "url": url})

            def reply_after_denial(request):
                receipt = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == "open-approved")
                assert "did not allow opening this page" in receipt
                return call("denied-open-final", "vrcforge_runtime_action", {
                    "action": "reply", "reply": "Site access denied.",
                    "completion_claim": {"satisfied": False},
                })

            model = NativeModel([
                call("load", "load_internal_tool_block", {"block": "research/web_research", "tools": ["browser"]}),
                call("open", "browser", {"operation": "open", "url": url}),
                *([] if full_permission else [repeat_open]),
                *actions.get(decision, []),
                reply_after_denial if decision in ("deny_open", "stop_open") else reply_from_receipt,
            ])
            gateway.bind_runtime_planner(RuntimePlannerService(
                catalog=catalog, desktop=RuntimePlannerDesktopObservation(dashboard.AGENT_GATEWAY.desktop.desktop_action_observation), model=model, turn=NativeTurn(),
            ))
            bind_tool_blocks(monkeypatch, dashboard, gateway)
            request = AgentRuntimeMessageRequest.model_validate({
                "message": (f"请打开 {url} 并查看说明" if decision in ("natural_age", "approve", "full_zh")
                            else f"在 {url} 查看说明" if decision in ("deny", "full")
                            else f"Open {url} and read the author instructions." if link_page and not unscoped_open
                            else "Please find and read the author instructions from the test page." if unscoped_open
                            else "/browser " + ("--18-plus " if decision != "manual" else "")
                            + "Read the author instructions from the test page."),
                "session_id": "browser-session", "clientTurnId": "browser-turn",
            })
            initial = asyncio.run(turn_routes.app_agent_runtime_message(request))
            if decision in ("full_sensitive", "full_form", "full_challenge"):
                question, = gateway.questions.list(session_id="browser-session")["questions"]
                assert visited.is_set() and not unexpected_logout.is_set()
                assert question["header"] == "Confirm a browser click"
                return
            if full_permission:
                assert "Readback token lavender-934" in initial["plan"]["reply"]
                assert gateway.questions.list(session_id="browser-session")["questions"] == []
                assert visited.is_set() and not unexpected_logout.is_set()
                return
            assert initial["plan"]["nextStep"] == "needs_user_action", initial["plan"]
            question = gateway.questions.list(session_id="browser-session")["questions"][0]
            assert question["header"] == "Open a website"
            assert url.rstrip("/") in question["question"] and not visited.is_set()
            if decision == "stop_open":
                gateway.turns.cancellation.request_runtime_cancel({"sessionId": "browser-session", "clientTurnId": "browser-turn"})
                assert not gateway.questions.list(session_id="browser-session")["questions"]
                assert not visited.is_set()
                return
            asyncio.run(dashboard.question_routes.app_answer_agent_question(question["questionId"], AgentQuestionAnswerRequest.model_validate({
                "sessionId": "browser-session", "selectedOptionId": "deny" if decision == "deny_open" else "approve",
            })))
            assert completed.wait(10), "The site decision did not resume the browser task"
            if decision == "deny_open":
                assert "Site access denied." in continuations[0]["plan"]["reply"] and not visited.is_set()
                return
            initial = continuations[-1]
            if decision in ("age", "ordinary_navigation", "approved_open_navigation"):
                assert "Readback token lavender-934" in initial["plan"]["reply"]
                assert visited.is_set()
                assert not gateway.questions.list(session_id="browser-session")["questions"]
                return
            completed.clear()
            question = gateway.questions.list(session_id="browser-session")["questions"][0]
            if decision == "sensitive_link":
                assert question["header"] == "Confirm a browser click"
                assert "Sign out" in question["question"]
                assert not unexpected_logout.is_set()
                return
            if decision in ("approve", "deny"):
                def posted_results(node):
                    if isinstance(node, dict):
                        if isinstance(node.get("question"), dict) and node["question"].get("questionId") == question["questionId"] and node.get("code") == "browser_click_confirmation_required":
                            yield node
                        for child in node.values():
                            yield from posted_results(child)
                    if isinstance(node, list):
                        for child in node:
                            yield from posted_results(child)
                posted = list(posted_results(initial))
                assert posted and all(item["status"] == "awaiting_approval" for item in posted)
            if decision == "natural_age":
                assert visited.is_set() and not rendered.is_set()
                assert question["header"] == "Confirm your age"
                assert "I am 18 or older" in question["options"][0]["label"]
            if decision == "manual":
                acknowledged.set()
                assert rendered.wait(8), "The original browser tab did not render the confirmed page"
                answer = {"answer": "Completed in the open tab."}
            elif decision != "natural_age":
                assert "Accept all cookies" in question["question"]
                assert not rendered.is_set(), "Adult attestation cannot authorize a cookie click"
                answer = {"selectedOptionId": decision}
            else:
                answer = {"selectedOptionId": "approve"}
            asyncio.run(dashboard.question_routes.app_answer_agent_question(question["questionId"], AgentQuestionAnswerRequest.model_validate({
                "sessionId": "browser-session", **answer,
            })))
            assert completed.wait(10), "The user answer did not resume the browser task"
            expected = "Click denied." if decision == "deny" else "Readback token lavender-934"
            assert expected in continuations[-1]["plan"]["reply"]
            assert rendered.is_set() is (decision != "deny")
            assert not gateway.desktop.browser.can_resume("browser-session", "another-turn", continuations[-1]["clientTurnId"])
        finally:
            gateway.continuations.shutdown_runtime_continuations(3)
            gateway.desktop.browser.close()
            server.shutdown()
            worker.join(timeout=3)
