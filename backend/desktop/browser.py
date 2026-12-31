"""Execute a browser operation under the current desktop turn's authority."""

from __future__ import annotations

import threading
from typing import Any, Callable

from backend.desktop.browser_service import BrowserService


def execute_browser_turn(
    browser_service: BrowserService,
    context: threading.local,
    params: dict[str, Any],
    *,
    full_permission: bool,
    cancel_requested: Callable[..., bool],
) -> dict[str, Any]:
    session_id, turn_id, client_turn_id = context.session_id, context.turn_id, context.client_turn_id
    parent_turn_id = context.browser_parent_turn_id
    task_navigation = False
    if params.get("operation") == "open":
        site = browser_service.open_site(params)
        if not site:
            return {"ok": False, "status": "failed", "summary": "Choose an HTTP(S) page and, optionally, Edge or Chrome."}
        url, browser = params["url"], params.get("browser", "")
        decision = context.browser_open_decision
        if decision is not None and decision[:2] == (url, browser):
            if not decision[2]:
                return {"ok": False, "status": "denied", "summary": "The user did not allow opening this page."}
            # Consume the approved URL once. The new tab belongs to this
            # continuation, since no browser existed when the question was asked.
            context.browser_open_decision = (url, browser, False)
            context.browser_parent_turn_id = parent_turn_id = ""
            context.browser_available = True
            task_navigation = True
        elif full_permission:
            task_navigation = True
        elif ((context.browser_available or context.browser_requested)
                and not browser_service.has_tab(session_id, client_turn_id)):
            return {
                "ok": False, "status": "needs_user_action", "code": "browser_open_confirmation_required",
                "site": site, "summary": "Ask the user before opening this website.",
            }
        else:
            return {"ok": False, "status": "failed", "summary": "Opening another page is unavailable. Use the current tab if one is open."}
    # The current foreground task can operate ordinary controls. An outstanding
    # site decision is narrower and cannot confer authority on a different ref.
    click_authority = ""
    if params.get("operation") == "click" and full_permission and not context.browser_click_target:
        click_authority = "task"
    if (params.get("operation") == "click" and context.browser_click_target
            and context.browser_click_target == params.get("target")):
        if not context.browser_click_approved:
            return {"ok": False, "status": "denied", "summary": "The user did not approve this browser click."}
        context.browser_click_approved = False
        if full_permission:
            context.browser_click_target = ""
        click_authority = "approved"
    return browser_service.execute(
        params,
        session_id=session_id,
        client_turn_id=client_turn_id,
        parent_turn_id=parent_turn_id,
        adult_confirmed=context.browser_adult_confirmed,
        click_authority=click_authority,
        task_navigation=task_navigation,
        cancelled=lambda: cancel_requested(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        ),
    )
