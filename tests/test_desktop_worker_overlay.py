from contextlib import contextmanager

from desktop_executor import WindowsDesktopController
from desktop_worker import EmbeddedDesktopWorker


def test_worker_updates_the_overlay_without_waiting_for_terminal_dwell(tmp_path):
    events = []

    class Broker:
        def desktop_action_cancel_requested(self, _action_id):
            return False

        def authorize_application(self, *_args):
            pass

        def checkpoint_input(self, _action):
            return ""

        @contextmanager
        def desktop_capture_lease(self, action_id):
            events.append(("guard", action_id))
            yield

        def complete_desktop_action(self, confirmation):
            events.append(("settled", confirmation["status"]))

    class Controller(WindowsDesktopController):
        def __init__(self):
            pass

        def execute(self, action, _cancelled):
            with action["_captureGuard"]():
                pass
            action["_desktopProgress"](target_hwnd=42, app_name="Fixture Editor", step_label="Open document")
            action["_desktopActivityHandoff"]("editor.exe", lambda: None)
            action["_desktopActivityHandoff"]("editor.exe", None)
            return {"stepCount": 2}

    class Overlay:
        def show(self, _cancel, **appearance):
            events.append(("show", appearance["appearance"]))

        def update(self, *, state, **detail):
            events.append((state, detail.get("steps"), detail.get("target_hwnd"), detail.get("app_name"), detail.get("step_label")))

    worker = EmbeddedDesktopWorker(Broker(), tmp_path)
    worker._controller = Controller()
    worker._activity_overlay = Overlay()
    worker._execute_claimed_action("bridge", "fixture", {"actionId": "action", "params": {
        "_visualAppearance": {"card": "#112233"},
    }})
    assert events == [
        ("show", {"card": "#112233"}), ("running", None, None, None, None), ("guard", "action"),
        ("running", None, 42, "Fixture Editor", "Open document"),
        ("waiting_for_user", None, None, "Fixture Editor", ""),
        ("running", None, None, "Fixture Editor", "Open document"), ("settled", "completed"), ("completed", 2, None, None, None),
    ]
