"""Read native Win32 popups and their text or image evidence."""

import ctypes
from ctypes import wintypes

from backend.diagnostics.tool_receipt import diagnostic_receipt


POPUP_CLASS = "#32768"


class _MenuBarInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcBar", wintypes.RECT),
                ("hMenu", wintypes.HANDLE), ("hwndMenu", wintypes.HWND), ("flags", wintypes.DWORD)]


def read_items(hwnd: int, pid: int) -> list[dict]:
    user = ctypes.WinDLL("user32", use_last_error=True)
    handle = wintypes.HWND(hwnd)
    actual_pid = wintypes.DWORD()
    name = ctypes.create_unicode_buffer(64)
    user.GetWindowThreadProcessId(handle, ctypes.byref(actual_pid))
    user.GetClassNameW(handle, name, len(name))
    if actual_pid.value != pid or name.value != POPUP_CLASS or not user.IsWindowVisible(handle):
        raise ValueError("The observed native popup is no longer visible in the selected process.")
    info = _MenuBarInfo()
    info.cbSize = ctypes.sizeof(info)
    if not user.GetMenuBarInfo(handle, -4, 0, ctypes.byref(info)):  # OBJID_CLIENT
        raise ctypes.WinError(ctypes.get_last_error())
    menu = wintypes.HANDLE(info.hMenu)
    count = user.GetMenuItemCount(menu)
    if count < 0:
        raise ctypes.WinError(ctypes.get_last_error())
    items = []
    by_position = 0x400
    for index in range(count):
        state = user.GetMenuState(menu, index, by_position)
        if state == -1:
            raise ctypes.WinError(ctypes.get_last_error())
        size = user.GetMenuStringW(menu, index, None, 0, by_position)
        caption = ctypes.create_unicode_buffer(size + 1)
        user.GetMenuStringW(menu, index, caption, len(caption), by_position)
        items.append({"index": index, "text": caption.value, "separator": bool(state & 0x800),
                      "enabled": not bool(state & 3)})
    return items


def inspect(window: dict, pid: int, read_image) -> dict:
    hwnd = window["windowHandle"]
    facts = dict(window)
    decision = {"kind": "native_popup_menu", "state": "open", "textSource": "unavailable"}
    try:
        facts["items"] = read_items(hwnd, pid)
    except (OSError, ValueError) as exc:
        facts["nativeReadError"] = str(exc)
    items = [item for item in facts.get("items", []) if not item.get("separator")]
    if items and all(item["text"] for item in items):
        decision["textSource"] = "win32"
    elif read_image:
        try:
            facts.update(read_image(hwnd, pid))
        except (OSError, RuntimeError, ValueError) as exc:
            facts["captureError"] = str(exc)
        if facts.get("ocr", {}).get("items"):
            decision["textSource"] = "ocr"
    if decision["textSource"] == "unavailable" and any(item["text"] for item in items):
        decision["textSource"] = "partial_win32"
    return diagnostic_receipt(facts, decision)


def observe_owned(result: dict, enumerate_windows, read_image=None) -> None:
    """Enrich a bound window observation with native popups owned by that window."""
    window = result["window"]
    hwnd = window["windowHandle"]
    pid = window["processId"]
    if window["className"] == POPUP_CLASS:
        related = [window]
    else:
        related = [candidate for candidate in enumerate_windows(include_untitled=True)
                   if candidate["className"] == POPUP_CLASS and candidate["processId"] == pid
                   and hwnd in (candidate["ownerWindowHandle"], candidate["rootOwnerWindowHandle"])]
    if not related:
        return

    def read_popup(popup_handle, popup_pid):
        frame = result.get("screenshot") if popup_handle == hwnd else None
        if frame and result.get("ocr") is not None:
            return {"screenshot": frame, "ocr": result["ocr"]}
        return read_image(popup_handle, popup_pid, capture=frame)

    menus = [inspect(popup, pid, read_popup if read_image is not None else None) for popup in related]
    result["menus"] = menus
    result.update(diagnostic_receipt({"menus": menus}, {"nativePopupMenuOpen": True}))
