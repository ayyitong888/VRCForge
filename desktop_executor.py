from __future__ import annotations

import ctypes
import os
import re
import struct
import sys
import time
from contextlib import nullcontext
from contextvars import ContextVar
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Protocol

from backend.desktop import native_menu
from desktop_apps import DesktopAppCatalogError, WindowsAppCatalog
from desktop_capture import DesktopCaptureError, WindowsGraphicsCapture, screenshot_coordinates
from desktop_ocr import DesktopOcrCancelled, DesktopOcrError, WindowsMediaOcrAdapter
from desktop_operations import (
    DESKTOP_INTERACTIVE_OPERATIONS,
    WINDOWS_DESKTOP_OPERATIONS,
    canonical_desktop_operation,
    canonical_desktop_params,
)
from desktop_overlay import is_activity_window
from desktop_uia import DesktopUiaCancelled, DesktopUiaError, WindowsUiaAdapter


class DesktopExecutorError(RuntimeError):
    def __init__(self, message: str, *, mutation_started: bool = False, retryable: bool = True) -> None:
        super().__init__(message)
        self.mutation_started = mutation_started
        self.failed_step_mutation_started = mutation_started
        self.completed_steps: list[dict[str, Any]] = []
        self.retryable = retryable


class DesktopActionCancelled(DesktopExecutorError):
    pass


CancelCheck = Callable[[], bool]


@dataclass
class _DesktopMutation:
    started: bool = False
    step_started: bool = False
    completed_steps: list[dict[str, Any]] = field(default_factory=list)


_desktop_mutation: ContextVar[_DesktopMutation | None] = ContextVar("desktop_mutation", default=None)


class DesktopController(Protocol):
    def execute(self, action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]: ...


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", _RECT),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("type", wintypes.DWORD), ("payload", _INPUTUNION)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _RGBQUAD(ctypes.Structure):
    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", _RGBQUAD * 1)]


_ENUMWINDOWSPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    wintypes.BOOL,
    wintypes.HWND,
    wintypes.LPARAM,
)


class WindowsDesktopController:
    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    MOUSEEVENTF_HWHEEL = 0x1000
    WHEEL_DELTA = 120
    SW_SHOWNOACTIVATE = 4
    SW_RESTORE = 9
    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79
    SRCCOPY = 0x00CC0020
    CAPTUREBLT = 0x40000000
    DIB_RGB_COLORS = 0
    PW_RENDERFULLCONTENT = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    GA_ROOT = 2
    GA_ROOTOWNER = 3
    GW_OWNER = 4
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    NATIVE_MENU_CLASS = native_menu.POPUP_CLASS
    NATIVE_DROPDOWN_CLASSES = {NATIVE_MENU_CLASS, "ComboLBox"}
    DESKTOP_READOBJECTS = 0x0001
    UOI_NAME = 2

    SECURE_PROMPT_PROCESS_NAMES = {"consent.exe", "credentialuibroker.exe", "lockapp.exe", "logonui.exe", "winlogon.exe"}
    PROTECTED_PROCESS_NAMES = {
        "cmd.exe",
        "conhost.exe",
        "keepass.exe",
        "keepassxc.exe",
        "msmpeng.exe",
        "powershell.exe",
        "pwsh.exe",
        "securityhealthservice.exe",
        "securityhealthsystray.exe",
        "windowsterminal.exe",
        "wt.exe",
        "1password.exe",
        "bitwarden.exe",
        "chatgpt.exe",
        "codex.exe",
        "systemsettings.exe",
        "systemsettingsadminflows.exe",
    } | SECURE_PROMPT_PROCESS_NAMES
    PROTECTED_WINDOW_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "Credential Dialog Xaml Host"}
    SELF_PROCESS_NAMES = {"vrcforge.exe", "vrcforge_backend.exe", "vrcforge-agentic-app.exe"}

    KEY_CODES = {
        "backspace": 0x08,
        "tab": 0x09,
        "enter": 0x0D,
        "return": 0x0D,
        "shift": 0x10,
        "shiftl": 0xA0,
        "shiftr": 0xA1,
        "ctrl": 0x11,
        "control": 0x11,
        "controll": 0xA2,
        "controlr": 0xA3,
        "alt": 0x12,
        "altl": 0xA4,
        "altr": 0xA5,
        "pause": 0x13,
        "capslock": 0x14,
        "escape": 0x1B,
        "esc": 0x1B,
        "space": 0x20,
        "pageup": 0x21,
        "pagedown": 0x22,
        "end": 0x23,
        "home": 0x24,
        "left": 0x25,
        "up": 0x26,
        "right": 0x27,
        "down": 0x28,
        "insert": 0x2D,
        "delete": 0x2E,
        "menu": 0x5D,
        "apps": 0x5D,
        "win": 0x5B,
        "windows": 0x5B,
        "comma": 0xBC,
        "less": 0xBC,
        "period": 0xBE,
        "greater": 0xBE,
        "slash": 0xBF,
        "question": 0xBF,
        "semicolon": 0xBA,
        "apostrophe": 0xDE,
        "quote": 0xDE,
        "bracketleft": 0xDB,
        "bracketright": 0xDD,
        "backslash": 0xDC,
        "minus": 0xBD,
        "equal": 0xBB,
        "grave": 0xC0,
        "numpadadd": 0x6B,
        "kpadd": 0x6B,
        "numpadsubtract": 0x6D,
        "kpsubtract": 0x6D,
        "numpadmultiply": 0x6A,
        "kpmultiply": 0x6A,
        "numpaddivide": 0x6F,
        "kpdivide": 0x6F,
        "numpaddecimal": 0x6E,
        "kpdecimal": 0x6E,
        "numpadenter": 0x0D,
        "kpenter": 0x0D,
    }

    def __init__(self, capture_dir: Path) -> None:
        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
            raise DesktopExecutorError("The native desktop executor is available only on Windows.")
        self.capture_dir = capture_dir
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.apps = WindowsAppCatalog()
        self.capture = WindowsGraphicsCapture()
        self.uia = WindowsUiaAdapter()
        self.ocr = WindowsMediaOcrAdapter()
        self._uia_snapshots: dict[int, dict[str, Any]] = {}
        self._screenshot_snapshots: dict[str, dict[str, Any]] = {}
        self._configure_signatures()
        try:
            if hasattr(self.user32, "SetProcessDpiAwarenessContext"):
                self.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            else:
                self.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass

    def _configure_signatures(self) -> None:
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        self.user32.SendInput.restype = wintypes.UINT
        self.user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user32.SetCursorPos.restype = wintypes.BOOL
        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        self.user32.GetCursorPos.restype = wintypes.BOOL
        self.user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        self.user32.GetWindowRect.restype = wintypes.BOOL
        self.user32.WindowFromPoint.argtypes = [_POINT]
        self.user32.WindowFromPoint.restype = wintypes.HWND
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetAncestor.restype = wintypes.HWND
        self.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetWindow.restype = wintypes.HWND
        self.user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO)]
        self.user32.GetGUIThreadInfo.restype = wintypes.BOOL
        self.user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.user32.OpenInputDesktop.restype = wintypes.HANDLE
        self.user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
        self.user32.GetThreadDesktop.restype = wintypes.HANDLE
        self.user32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ]
        self.user32.GetUserObjectInformationW.restype = wintypes.BOOL
        self.user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        self.user32.CloseDesktop.restype = wintypes.BOOL
        self.dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        self.dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
        self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.IsIconic.argtypes = [wintypes.HWND]
        self.user32.IsIconic.restype = wintypes.BOOL
        self.user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self.user32.GetWindowTextLengthW.restype = ctypes.c_int
        self.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.GetWindowTextW.restype = ctypes.c_int
        self.user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.GetClassNameW.restype = ctypes.c_int
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.EnumWindows.argtypes = [_ENUMWINDOWSPROC, wintypes.LPARAM]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.user32.EnumChildWindows.argtypes = [wintypes.HWND, _ENUMWINDOWSPROC, wintypes.LPARAM]
        self.user32.EnumChildWindows.restype = wintypes.BOOL
        self.user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
        self.user32.GetDlgCtrlID.restype = ctypes.c_int
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user32.BringWindowToTop.restype = wintypes.BOOL
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.ShowWindow.restype = wintypes.BOOL
        self.user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.ShowWindowAsync.restype = wintypes.BOOL
        self.user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        self.user32.AttachThreadInput.restype = wintypes.BOOL
        self.user32.GetDC.argtypes = [wintypes.HWND]
        self.user32.GetDC.restype = wintypes.HDC
        self.user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        self.user32.ReleaseDC.restype = ctypes.c_int
        self.user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        self.user32.PrintWindow.restype = wintypes.BOOL
        self.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self.gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        self.gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        self.gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self.gdi32.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        self.gdi32.BitBlt.restype = wintypes.BOOL
        self.gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.LPVOID,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
        ]
        self.gdi32.GetDIBits.restype = ctypes.c_int
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL
        self.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self.gdi32.DeleteDC.restype = wintypes.BOOL
        self.kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        for read_id in (self.kernel32.GetApplicationUserModelId, self.kernel32.GetPackageFamilyName):
            read_id.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR]
            read_id.restype = wintypes.LONG
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL

    def execute(self, action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        params = canonical_desktop_params(action.get("params"))
        operation = self._normalize_operation(params.get("operation"))
        if not operation and str(action.get("action") or "") == "desktop_rescue":
            operation = "list_windows"
        if operation not in WINDOWS_DESKTOP_OPERATIONS:
            raise DesktopExecutorError(
                "Computer Use requires params.operation: " + ", ".join(sorted(WINDOWS_DESKTOP_OPERATIONS))
            )
        mutation = _DesktopMutation()
        token = _desktop_mutation.set(mutation)
        try:
            result = self._execute_operation(operation, params, action, cancel_check)
        except DesktopExecutorError as exc:
            exc.mutation_started |= mutation.started
            exc.failed_step_mutation_started |= mutation.step_started
            exc.completed_steps = mutation.completed_steps
            raise
        finally:
            _desktop_mutation.reset(token)
            finish = action.pop("_finishInputCheckpoint", None)
            if finish is not None:
                finish()
        if action.get("_inputCheckpoint"):
            result["checkpointId"] = action["_inputCheckpoint"]
        return result

    @staticmethod
    def _mark_mutation_started(*, confirmed: bool = False) -> None:
        mutation = _desktop_mutation.get()
        if mutation is not None:
            mutation.started = True
            mutation.step_started |= not confirmed

    @staticmethod
    def _normalize_operation(value: Any) -> str:
        return canonical_desktop_operation(value)

    def _execute_operation(
        self,
        operation: str,
        params: dict[str, Any],
        action: dict[str, Any],
        cancel_check: CancelCheck,
    ) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        params = self._bind_unity_scope(operation, params, action)
        if operation == "sequence":
            raw_steps = params.get("steps")
            if not isinstance(raw_steps, list) or not raw_steps:
                raise DesktopExecutorError("sequence requires a non-empty params.steps list.")
            if len(raw_steps) > 32:
                raise DesktopExecutorError("sequence supports at most 32 steps.")
            normalized_steps: list[tuple[str, dict[str, Any]]] = []
            target_keys = ("windowHandle", "hwnd", "titleContains", "windowTitle", "processId", "pid", "app", "processPath")
            target_required = {
                "focus_window",
                "ocr_screenshot",
                "click",
                "drag",
                "scroll",
                "type_text",
                "key_press",
                "focus_element",
                "invoke_element",
                "set_value",
                "secondary_action",
            }
            sticky_target: dict[str, Any] = {}
            for index, raw_step in enumerate(raw_steps):
                if not isinstance(raw_step, dict):
                    raise DesktopExecutorError(f"sequence step {index + 1} must be an object.")
                step_operation = self._normalize_operation(raw_step.get("operation"))
                if step_operation not in WINDOWS_DESKTOP_OPERATIONS or step_operation == "sequence":
                    raise DesktopExecutorError(f"Unsupported sequence operation at step {index + 1}: {step_operation or 'missing'}")
                step_params = canonical_desktop_params(raw_step)
                step_params["operation"] = step_operation
                has_target = any(step_params.get(key) not in (None, "") for key in target_keys)
                if step_operation in target_required and not has_target and sticky_target:
                    step_params.update(sticky_target)
                    has_target = True
                if has_target:
                    sticky_target = {
                        key: step_params[key]
                        for key in target_keys
                        if step_params.get(key) not in (None, "")
                    }
                step_params = self._bind_unity_scope(step_operation, step_params, action)
                self._validate_operation(step_operation, step_params)
                normalized_steps.append((step_operation, step_params))
            mutation = _desktop_mutation.get()
            results = mutation.completed_steps if mutation is not None else []
            for index, (step_operation, step_params) in enumerate(normalized_steps):
                if mutation is not None:
                    mutation.step_started = False
                result = self._execute_operation(step_operation, step_params, action, cancel_check)
                results.append({"index": index + 1, "operation": step_operation, "result": result})
            return {"operation": operation, "stepCount": len(results), "steps": results, "summary": "Desktop sequence completed."}
        authorize = action.get("_authorizeApplication")
        progress = action.get("_desktopProgress")
        resolved_window = None
        if callable(authorize) and operation not in {"list_apps", "launch_app", "list_windows", "cursor_position", "wait"}:
            if operation == "read_snapshot":
                snapshot = next((row for row in self._uia_snapshots.values()
                                 if row["snapshotId"] == params.get("snapshotId")), None)
                if snapshot is None:
                    raise DesktopExecutorError("Snapshot unavailable. Inspect the window again.")
                params = {**params, "windowHandle": snapshot["windowHandle"], "processPath": snapshot["processPath"],
                          "processId": snapshot["processId"], "app": snapshot["processPath"], "_applicationId": snapshot.get("applicationId")}
            window = self._resolve_read_window(params)
            resolved_window = window
            path = window["processPath"]
            app_id = window.get("applicationId", path)
            if not path or not app_id:
                raise DesktopExecutorError("Cannot identify the application that owns this window. Hand control to the user.")
            if callable(progress):
                self._report_desktop_step(progress, operation, params, action, window)
            authorize(action, app_id, cancel_check)
            params = {**params, "windowHandle": window["windowHandle"], "processId": window["processId"],
                      "app": path, "_applicationId": app_id}
            self._resolve_read_window(params)
            if operation == "click":
                self._pixel_observation(params)
        self._raise_if_cancelled(cancel_check)
        self._validate_operation(operation, params)
        if resolved_window is None and callable(progress):
            self._report_desktop_step(progress, operation, params, action)
        if (resolved_window is not None and self._is_bound_unity_window(resolved_window, params)
                and operation in DESKTOP_INTERACTIVE_OPERATIONS
                and operation != "focus_window" and not action.get("_inputCheckpoint")):
            action["_inputCheckpoint"] = action["_checkpointInput"](action)
            self._raise_if_cancelled(cancel_check)
        handlers: dict[str, Callable[[dict[str, Any], dict[str, Any], CancelCheck], dict[str, Any]]] = {
            "list_apps": self._list_apps,
            "launch_app": self._launch_app,
            "list_windows": self._list_windows,
            "get_window": self._get_window,
            "window_state": self._window_state,
            "inspect_window": self._inspect_window,
            "read_snapshot": self._read_snapshot,
            "cursor_position": self._cursor_position,
            "screenshot": self._screenshot,
            "ocr_screenshot": self._ocr_screenshot,
            "focus_window": self._focus_window,
            "move_pointer": self._move_pointer,
            "click": self._click,
            "drag": self._drag,
            "scroll": self._scroll,
            "type_text": self._type_text,
            "key_press": self._key_press,
            "focus_element": self._uia_action,
            "invoke_element": self._uia_action,
            "set_value": self._uia_action,
            "secondary_action": self._uia_action,
            "wait": self._wait,
        }
        result = handlers[operation](params, action, cancel_check)
        if resolved_window is None and callable(progress) and isinstance(result.get("window"), dict):
            self._report_desktop_step(progress, operation, params, action, result["window"])
        if callable(authorize) and operation in DESKTOP_INTERACTIVE_OPERATIONS and params.get("windowHandle"):
            hwnd = int(params["windowHandle"])
            result.update(mutationApplied=True, readbackVerified=True, readback={
                "inputDelivered": operation, "targetHandle": hwnd, "targetStillOpen": bool(self.user32.IsWindow(hwnd)),
                "targetInForeground": int(self.user32.GetForegroundWindow() or 0) == hwnd,
            })
            for key in [key for key, frame in self._screenshot_snapshots.items() if frame["windowHandle"] == hwnd]:
                del self._screenshot_snapshots[key]
        return result

    def _validate_operation(self, operation: str, params: dict[str, Any]) -> None:
        try:
            self._validate_operation_params(operation, params)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DesktopExecutorError(f"Invalid {operation} parameters: {exc}") from exc

    @staticmethod
    def _report_desktop_step(
        progress: Callable[..., None],
        operation: str,
        params: dict[str, Any],
        action: dict[str, Any],
        window: dict[str, Any] | None = None,
    ) -> None:
        target = None
        app_name = None
        if window is not None:
            target = int(window["windowHandle"])
            title = str(window.get("title") or "")
            process = window.get("applicationProcessPath") or window.get("processPath")
            _, separator, suffix = title.rpartition(" - ")
            app_name = suffix.strip() if separator else Path(process or "").stem
        elif operation == "launch_app":
            target = 0
            app_name = Path(str(params.get("app") or params.get("name") or "")).stem
        explicit_step = params.get("stepLabel") or params.get("prompt")
        if not explicit_step and canonical_desktop_operation(canonical_desktop_params(action.get("params")).get("operation")) != "sequence":
            explicit_step = action.get("promptSummary")
        label = " ".join(str(explicit_step or operation.replace("_", " ").capitalize()).split())[:128]
        progress(target_hwnd=target, app_name=app_name[:64] if app_name else None, step_label=label)

    @staticmethod
    def _bind_unity_scope(operation: str, params: dict[str, Any], action: dict[str, Any]) -> dict[str, Any]:
        scoped = {key: value for key, value in params.items()
                  if key not in {"_requiredUnityProcessId", "_taskUnityProcessId"}}
        if "requiredUnityProcessId" not in action:
            return scoped
        process_id = action["requiredUnityProcessId"]
        if type(process_id) is not int or process_id <= 0:
            raise DesktopExecutorError("Desktop action has no valid host-bound Unity process.")
        if operation == "screenshot" and not any(
            scoped.get(key) not in (None, "") for key in ("windowHandle", "hwnd", "titleContains", "windowTitle")
        ):
            raise DesktopExecutorError("An explicit Unity window is required for a scoped screenshot.")
        if action.get("unityDesktopWithTaskApps") is True:
            scoped["_taskUnityProcessId"] = process_id
            return scoped
        if operation in {"launch_app", "list_apps", "cursor_position"}:
            raise DesktopExecutorError("This action is outside the authorized Unity window scope.")
        for key in ("processId", "pid"):
            if scoped.get(key) not in (None, "") and str(scoped[key]).strip() != str(process_id):
                raise DesktopExecutorError("The specified process is outside the authorized Unity window scope.")
        scoped["processId"] = process_id
        scoped["_requiredUnityProcessId"] = process_id
        return scoped

    def _validate_operation_params(self, operation: str, params: dict[str, Any]) -> None:
        if operation in {"window_state", "inspect_window"}:
            for key in ("includeScreenshot", "includeText", "includeOcr"):
                if key in params and type(params[key]) is not bool:
                    raise ValueError(f"{key} must be a boolean.")
        has_window_target = (
            params.get("windowHandle") not in (None, "")
            or params.get("hwnd") not in (None, "")
            or bool(str(params.get("titleContains") or params.get("windowTitle") or "").strip())
        )
        if operation == "launch_app":
            selector = str(params.get("app") or params.get("appId") or params.get("name") or "").strip()
            if not selector:
                raise DesktopExecutorError("launch_app requires app, appId, or name from list_apps.")
            if len(selector) > 512 or any(character in selector for character in "\r\n\0"):
                raise DesktopExecutorError("The app selector is invalid.")
            int(params.get("timeoutMs") or 5000)
        elif operation in {"get_window", "window_state", "inspect_window", "focus_window"}:
            self._resolve_window(params)
        elif operation == "read_snapshot":
            if not str(params.get("snapshotId") or "").strip():
                raise DesktopExecutorError("read_snapshot requires a snapshotId from a prior inspect_window result.")
        elif operation == "screenshot":
            if params.get("windowHandle") not in (None, "") or str(params.get("titleContains") or "").strip():
                self._resolve_window(params)
            elif isinstance(params.get("region"), dict):
                region = params["region"]
                if int(region.get("width") or 0) <= 0 or int(region.get("height") or 0) <= 0:
                    raise DesktopExecutorError("Screenshot region width and height must be positive.")
        elif operation == "ocr_screenshot":
            if params.get("screenshotId") not in (None, ""):
                self._pixel_observation(params)
            else:
                self._resolve_window(params)
            if isinstance(params.get("region"), dict):
                region = params["region"]
                if int(region.get("width") or 0) <= 0 or int(region.get("height") or 0) <= 0:
                    raise DesktopExecutorError("OCR region width and height must be positive.")
        elif operation in {"move_pointer", "click"}:
            if operation == "click" and not has_window_target:
                raise DesktopExecutorError("click requires a target window from list_apps or list_windows.")
            element_target = operation == "click" and any(
                params.get(key) not in (None, "") for key in ("elementIndex", "automationId", "name")
            )
            if element_target:
                self._resolve_window(params)
            else:
                _, bounds = self._pixel_observation(params)
                self._point_from_params(params, bounds)
            if operation == "click":
                if str(params.get("button") or "left").strip().lower() not in {"left", "right", "middle"}:
                    raise DesktopExecutorError("click button must be left, right, or middle.")
                int(params.get("clicks") or 1)
                int(params.get("intervalMs") or 80)
        elif operation == "drag":
            _, bounds = self._pixel_observation(params)
            self._drag_points(params, bounds)
            int(params.get("durationMs") or 500)
            int(params.get("steps") or 20)
        elif operation == "scroll":
            _, bounds = self._pixel_observation(params)
            self._point_from_params(params, bounds)
            int(params.get("scrollX") or params.get("scroll_x") or 0)
            int(params.get("scrollY") or params.get("scroll_y") or params.get("delta") or (int(params.get("notches") or -3) * self.WHEEL_DELTA))
        elif operation == "type_text":
            if not has_window_target:
                raise DesktopExecutorError("type_text requires a target window from list_apps or list_windows.")
            text = str(params.get("text") or "")
            if not text or len(text) > 8000:
                raise DesktopExecutorError("type_text requires between 1 and 8000 characters.")
            if params.get("windowHandle") not in (None, "") or str(params.get("titleContains") or "").strip():
                self._resolve_window(params)
            int(params.get("delayMs") or 0)
        elif operation == "key_press":
            if not has_window_target:
                raise DesktopExecutorError("key_press requires a target window from list_apps or list_windows.")
            keys = self._key_names_from_params(params)
            if not keys or len(keys) > 8:
                raise DesktopExecutorError("key_press requires one to eight keys.")
            for key in keys:
                self._virtual_key(key)
            int(params.get("repeat") or 1)
            int(params.get("intervalMs") or 50)
        elif operation == "wait":
            int(params.get("durationMs") or params.get("ms") or 500)
        elif operation in {"focus_element", "invoke_element", "set_value", "secondary_action"}:
            self._resolve_window(params)
            if not any(params.get(key) not in (None, "") for key in ("elementIndex", "automationId", "name")):
                raise DesktopExecutorError("UI Automation actions require elementIndex, automationId, or name.")
            if operation == "set_value":
                if "value" not in params and "text" not in params:
                    raise DesktopExecutorError("set_value requires value.")
                if len(str(params.get("value") if "value" in params else params.get("text") or "")) > 8000:
                    raise DesktopExecutorError("set_value supports at most 8000 characters.")
            if operation == "secondary_action":
                action = re.sub(r"[^a-z0-9]+", "_", str(params.get("action") or "").strip().lower()).strip("_")
                supported = {
                    "raise",
                    "focus",
                    "invoke",
                    "select",
                    "expand",
                    "collapse",
                    "toggle",
                    "scroll_up",
                    "scroll_down",
                    "scroll_left",
                    "scroll_right",
                    "scroll_into_view",
                }
                if action not in supported:
                    raise DesktopExecutorError("secondary_action is not one of the supported UI Automation actions.")

    @staticmethod
    def _raise_if_cancelled(cancel_check: CancelCheck) -> None:
        if cancel_check():
            raise DesktopActionCancelled("Desktop action was cancelled by the user.")

    def _virtual_screen_rect(self) -> dict[str, int]:
        left = int(self.user32.GetSystemMetrics(self.SM_XVIRTUALSCREEN))
        top = int(self.user32.GetSystemMetrics(self.SM_YVIRTUALSCREEN))
        width = int(self.user32.GetSystemMetrics(self.SM_CXVIRTUALSCREEN))
        height = int(self.user32.GetSystemMetrics(self.SM_CYVIRTUALSCREEN))
        return {"left": left, "top": top, "width": width, "height": height, "right": left + width, "bottom": top + height}

    def _window_title(self, hwnd: int) -> str:
        length = int(self.user32.GetWindowTextLengthW(hwnd))
        buffer = ctypes.create_unicode_buffer(max(1, length + 1))
        self.user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return buffer.value

    def _process_path(self, process_id: int) -> str:
        return self._process_application(process_id)[0]

    def _process_application(self, process_id: int) -> tuple[str, str]:
        if process_id <= 0:
            return "", ""
        handle = self.kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if not handle:
            return "", ""
        try:
            capacity = 32768
            size = wintypes.DWORD(capacity)
            buffer = ctypes.create_unicode_buffer(capacity)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return "", ""
            path = buffer.value
            package_ids = []
            for read_id in (self.kernel32.GetPackageFamilyName, self.kernel32.GetApplicationUserModelId):
                length = wintypes.UINT()
                if read_id(handle, ctypes.byref(length), None) != 122:  # ERROR_INSUFFICIENT_BUFFER
                    return path, path
                value = ctypes.create_unicode_buffer(length.value)
                if read_id(handle, ctypes.byref(length), value) != 0:
                    return path, path
                package_ids.append(value.value)
            family, app = package_ids
            return path, app if app.partition("!")[0].casefold() == family.casefold() else path
        finally:
            self.kernel32.CloseHandle(handle)

    def _window_info(self, hwnd: int) -> dict[str, Any]:
        rect = _RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise DesktopExecutorError(f"Unable to read window bounds for handle {hwnd}.")
        class_buffer = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
        process_id = wintypes.DWORD()
        thread_id = int(self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id)))
        owner = int(self.user32.GetWindow(hwnd, self.GW_OWNER) or 0)
        if not owner and thread_id and class_buffer.value == self.NATIVE_MENU_CLASS:
            thread_info = _GUITHREADINFO()
            thread_info.cbSize = ctypes.sizeof(thread_info)
            if self.user32.GetGUIThreadInfo(thread_id, ctypes.byref(thread_info)):
                owner = int(thread_info.hwndMenuOwner or 0)
        root_owner = int(self.user32.GetAncestor(owner or hwnd, self.GA_ROOTOWNER) or owner or hwnd)
        root_pid = wintypes.DWORD(process_id.value)
        if root_owner != hwnd:
            self.user32.GetWindowThreadProcessId(root_owner, ctypes.byref(root_pid))
        process_path, application_id = self._process_application(int(process_id.value))
        content_path = process_path
        if Path(process_path).name.casefold() == "applicationframehost.exe":
            children = set()
            @_ENUMWINDOWSPROC
            def collect_child(child, _data):
                name = ctypes.create_unicode_buffer(256)
                self.user32.GetClassNameW(child, name, len(name))
                if name.value == "Windows.UI.Core.CoreWindow":
                    pid = wintypes.DWORD()
                    self.user32.GetWindowThreadProcessId(child, ctypes.byref(pid))
                    if pid.value != process_id.value:
                        children.add(self._process_application(pid.value))
                return True
            self.user32.EnumChildWindows(hwnd, collect_child, 0)
            content_path, application_id = next(iter(children)) if len(children) == 1 else ("", "")
        return {
            "applicationId": application_id,
            "applicationProcessPath": content_path,
            "windowHandle": int(hwnd),
            "id": int(hwnd),
            "title": self._window_title(hwnd),
            "className": class_buffer.value,
            **({"windowKind": "native_popup_menu", "menuState": "open"}
               if class_buffer.value == self.NATIVE_MENU_CLASS and self.user32.IsWindowVisible(hwnd) else {}),
            "processId": int(process_id.value),
            "threadId": thread_id,
            "ownerWindowHandle": owner or None,
            "rootOwnerWindowHandle": root_owner,
            "rootOwnerProcessId": root_pid.value,
            "processPath": process_path,
            "app": process_path or f"pid:{int(process_id.value)}",
            "rect": {
                "left": int(rect.left),
                "top": int(rect.top),
                "right": int(rect.right),
                "bottom": int(rect.bottom),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
            },
            "minimized": bool(self.user32.IsIconic(hwnd)),
            "foreground": int(self.user32.GetForegroundWindow() or 0) == int(hwnd),
        }

    def _enumerate_windows(self, *, include_untitled: bool = False) -> list[dict[str, Any]]:
        windows: list[dict[str, Any]] = []
        @_ENUMWINDOWSPROC
        def collect(hwnd: int, _lparam: int) -> bool:
            try:
                if not self.user32.IsWindowVisible(hwnd):
                    return True
                title = self._window_title(hwnd)
                if not title and not include_untitled:
                    class_buffer = ctypes.create_unicode_buffer(256)
                    self.user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
                    if class_buffer.value not in self.NATIVE_DROPDOWN_CLASSES and not self.user32.GetWindow(hwnd, self.GW_OWNER):
                        return True
                info = self._window_info(hwnd)
                rect = info["rect"]
                if rect["width"] <= 0 or rect["height"] <= 0:
                    return True
                windows.append(info)
            except Exception:
                return True
            return True

        if not self.user32.EnumWindows(collect, 0):
            raise DesktopExecutorError("EnumWindows failed.")
        return windows

    def _resolve_window(self, params: dict[str, Any]) -> dict[str, Any]:
        handle_value = params.get("windowHandle") or params.get("hwnd")
        if handle_value not in (None, ""):
            try:
                hwnd = int(str(handle_value), 0)
            except ValueError as exc:
                raise DesktopExecutorError("windowHandle must be an integer or 0x-prefixed handle.") from exc
            if not self.user32.IsWindow(hwnd) or not self.user32.IsWindowVisible(hwnd):
                raise DesktopExecutorError(f"Window handle {hwnd} is no longer valid.")
            return self._validate_window_identity(self._window_info(hwnd), params)
        title_contains = str(params.get("titleContains") or params.get("windowTitle") or "").strip().casefold()
        if not title_contains:
            raise DesktopExecutorError("A windowHandle or titleContains value is required.")
        matches = [item for item in self._enumerate_windows()
                   if title_contains in str(item.get("title") or "").casefold() and self._window_allowed_in_scope(item, params)]
        process_id = params.get("processId") or params.get("pid")
        if process_id not in (None, ""):
            try:
                expected_process_id = int(process_id)
            except (TypeError, ValueError) as exc:
                raise DesktopExecutorError("processId must be an integer.") from exc
            matches = [item for item in matches if int(item.get("processId") or 0) == expected_process_id]
        if not matches:
            raise DesktopExecutorError(f"No visible window title contains: {title_contains}")
        exact_matches = [item for item in matches if str(item.get("title") or "").casefold() == title_contains]
        if len(exact_matches) == 1:
            return self._validate_window_identity(exact_matches[0], params)
        if len(matches) > 1:
            candidates = ", ".join(
                f"{item.get('title') or '<untitled>'} (pid {item.get('processId')}, hwnd {item.get('windowHandle')})"
                for item in matches[:5]
            )
            raise DesktopExecutorError(
                "Window title is ambiguous; use an exact title, processId, or windowHandle. Matches: " + candidates
            )
        return self._validate_window_identity(matches[0], params)

    def _validate_window_identity(self, window: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        process_id = params.get("processId") or params.get("pid")
        if process_id not in (None, ""):
            try:
                expected_process_id = int(process_id)
            except (TypeError, ValueError) as exc:
                raise DesktopExecutorError("processId must be an integer.") from exc
            if int(window.get("processId") or 0) != expected_process_id:
                raise DesktopExecutorError("The window handle no longer belongs to the observed process.")
        target_app = str(params.get("app") or params.get("processPath") or "").strip()
        actual_app = str(window.get("processPath") or window.get("app") or "").strip()
        if target_app and target_app.casefold() != actual_app.casefold():
            raise DesktopExecutorError("The window handle no longer belongs to the observed application.")
        if params.get("_applicationId") and window.get("applicationId") != params["_applicationId"]:
            raise DesktopExecutorError("The window now belongs to a different application.")
        if not self._window_allowed_in_scope(window, params):
            if self._is_unity_window(window) or params.get("_requiredUnityProcessId") is not None:
                raise DesktopExecutorError("The window is outside the authorized Unity window scope.")
            raise DesktopExecutorError("The window is outside the authorized desktop applications for this task.")
        return window

    @staticmethod
    def _is_unity_window(window: dict[str, Any]) -> bool:
        return Path(str(window.get("processPath") or "")).name.casefold() == "unity.exe"

    def _is_bound_unity_window(self, window: dict[str, Any], params: dict[str, Any]) -> bool:
        bound_pid = params.get("_requiredUnityProcessId") or params.get("_taskUnityProcessId")
        return bound_pid is not None and window.get("processId") == bound_pid and self._is_unity_window(window)

    def _window_allowed_in_scope(self, window: dict[str, Any], params: dict[str, Any]) -> bool:
        if params.get("_requiredUnityProcessId") is not None:
            return self._is_bound_unity_window(window, params)
        if params.get("_taskUnityProcessId") is not None and self._is_unity_window(window):
            return self._is_bound_unity_window(window, params)
        return True

    def _protected_target_reason(self, window: dict[str, Any]) -> str:
        process_name = Path(str(window.get("processPath") or "")).name.casefold()
        class_name = str(window.get("className") or "")
        content_app = Path(str(window.get("applicationProcessPath") or "")).name.casefold()
        if process_name in self.PROTECTED_PROCESS_NAMES or content_app in self.PROTECTED_PROCESS_NAMES:
            return f"Computer Use is blocked for protected application {content_app or process_name}."
        if class_name in self.PROTECTED_WINDOW_CLASSES:
            return f"Computer Use is blocked for protected window class {class_name}."
        return ""

    def _self_target_reason(self, window: dict[str, Any]) -> str:
        process_name = Path(str(window.get("processPath") or "")).name.casefold()
        own_pids = (os.getpid(), os.getppid())
        if (window.get("processId") in own_pids or window.get("rootOwnerProcessId") in own_pids
                or is_activity_window(window.get("windowHandle")) or is_activity_window(window.get("rootOwnerWindowHandle"))
                or process_name in self.SELF_PROCESS_NAMES
                or Path(str(window.get("applicationProcessPath") or "")).name.casefold() in self.SELF_PROCESS_NAMES):
            return "blocked by policy: Computer Use cannot control or inspect VRCForge's own window."
        return ""

    def _resolve_read_window(self, params: dict[str, Any]) -> dict[str, Any]:
        window = self._resolve_window(params)
        reason = self._protected_target_reason(window) or self._self_target_reason(window)
        if reason:
            raise DesktopExecutorError(reason)
        return window

    def _resolve_input_window(self, params: dict[str, Any]) -> dict[str, Any]:
        window = self._resolve_read_window(params)
        if self._is_unity_window(window) and not self._is_bound_unity_window(window, params):
            raise DesktopExecutorError("Unity input requires an action authorized for this project's Editor.")
        return window

    def _list_windows(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        title_contains = str(params.get("titleContains") or "").strip().casefold()
        limit = max(1, min(int(params.get("limit") or 50), 100))
        unity_scoped = params.get("_requiredUnityProcessId") is not None
        windows = self._enumerate_windows(include_untitled=unity_scoped or bool(params.get("includeUntitled")))
        if title_contains:
            windows = [item for item in windows if title_contains in str(item.get("title") or "").casefold()]
        if params.get("processId") not in (None, ""):
            process_id = int(params["processId"])
            windows = [item for item in windows if int(item.get("processId") or 0) == process_id]
        windows = [item for item in windows if self._window_allowed_in_scope(item, params)]
        if params.get("_taskUnityProcessId") is not None:
            # Keep the selected Editor within both the requested limit and the model's preview.
            windows.sort(key=lambda item: not self._is_bound_unity_window(item, params))
        windows = windows[:limit]
        return {"operation": "list_windows", "count": len(windows), "windows": windows, "summary": f"Found {len(windows)} visible windows."}

    def _list_apps(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        try:
            catalog_apps = self.apps.list_apps(refresh=bool(params.get("refresh")))
        except DesktopAppCatalogError as exc:
            raise DesktopExecutorError(str(exc)) from exc
        apps: list[dict[str, Any]] = [
            {
                "displayName": app["name"],
                "name": app["name"],
                "id": app["appId"],
                "appId": app["appId"],
                "isRunning": False,
                "windows": [],
            }
            for app in catalog_apps
            if self._matches_task_application(params, app.get("appId"), app.get("executablePath"), app.get("name"))
        ]
        running: dict[str, dict[str, Any]] = {}
        for window in self._enumerate_windows():
            if not self._window_allowed_in_scope(window, params):
                continue
            app_id = str(window.get("applicationId") or window.get("processPath") or window.get("app") or f"pid:{window.get('processId')}")
            key = app_id.casefold()
            app = running.get(key)
            if app is None:
                display_name = Path(app_id).stem if window.get("processPath") else str(window.get("title") or app_id)
                app = {
                    "displayName": display_name,
                    "name": display_name,
                    "id": app_id,
                    "appId": app_id,
                    "isRunning": True,
                    "windows": [],
                }
                running[key] = app
            app["windows"].append(window)
        apps.extend(running.values())
        query = str(params.get("query") or params.get("nameContains") or "").strip().casefold()
        if query:
            apps = [
                app
                for app in apps
                if query in str(app["name"]).casefold() or query in str(app["appId"]).casefold()
            ]
        apps.sort(key=lambda item: (not bool(item["isRunning"]), str(item["displayName"]).casefold(), str(item["id"]).casefold()))
        limit = max(1, min(int(params.get("limit") or 200), 500))
        apps = apps[:limit]
        return {
            "operation": "list_apps",
            "count": len(apps),
            "apps": apps,
            "summary": f"Found {len(apps)} registered Windows applications.",
        }

    def _launch_app(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        self._require_interactive_desktop()
        timeout_ms = max(250, min(int(params.get("timeoutMs") or 5000), 15_000))
        selector = str(params.get("app") or params.get("appId") or params.get("name") or "").strip()
        before = {int(item["windowHandle"]) for item in self._enumerate_windows(include_untitled=True)}
        try:
            candidate = self.apps.resolve_app(selector)
            app_id = candidate.get("executablePath") or candidate["appId"]
            process_name = Path(app_id).name.casefold()
            display_name = str(candidate.get("name") or "").strip().casefold()
            if process_name == "unity.exe" or display_name == "unity editor":
                raise DesktopExecutorError("Use the project's Open Unity tool to launch its matching Editor.")
            if process_name in self.PROTECTED_PROCESS_NAMES | self.SELF_PROCESS_NAMES or display_name in {
                "vrcforge",
                "command prompt",
                "powershell",
                "windows powershell",
                "windows terminal",
                "windows security",
                "chatgpt",
                "codex",
                "1password",
                "bitwarden",
                "keepass",
                "keepassxc",
            }:
                raise DesktopExecutorError(f"Computer Use is blocked from launching protected application {candidate['name']}.")
            if callable(_action.get("_authorizeApplication")):
                _action["_authorizeApplication"](_action, app_id, cancel_check)
                self._raise_if_cancelled(cancel_check)
                selector = candidate["appId"]
            app = self.apps.launch_app(selector)
            self._mark_mutation_started()
        except DesktopAppCatalogError as exc:
            raise DesktopExecutorError(str(exc)) from exc
        deadline = time.monotonic() + timeout_ms / 1000
        candidates: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            self._raise_if_cancelled(cancel_check)
            windows = [window for window in self._enumerate_windows() if self._window_allowed_in_scope(window, params)]
            candidates = [item for item in windows if int(item["windowHandle"]) not in before]
            if not candidates:
                app_name = app["name"].casefold()
                candidates = [item for item in windows if app_name in str(item.get("title") or "").casefold()]
            if candidates:
                break
            time.sleep(0.1)
        return {
            "operation": "launch_app",
            "app": app,
            "launched": True,
            "window": candidates[0] if len(candidates) == 1 else None,
            "windows": candidates[:10],
            "windowDetected": bool(candidates),
            "summary": f"Asked Windows to launch {app['name']}.",
        }

    def _get_window(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        window = self._resolve_window(params)
        return {"operation": "get_window", "window": window, "summary": f"Resolved window: {window['title'] or window['windowHandle']}."}

    def read_menu_image(self, hwnd: int, pid: int, action: dict, cancel_check: CancelCheck, *, capture=None) -> dict:
        params = {"windowHandle": hwnd, "processId": pid}
        window = self._resolve_read_window(params)
        if window["className"] != self.NATIVE_MENU_CLASS:
            raise DesktopExecutorError("The observed popup was closed or replaced before capture.")
        if capture is None:
            capture = self._screenshot(params, action, cancel_check)
        facts = {"screenshot": capture}
        try:
            facts["ocr"] = self._run_ocr_on_artifact(
                Path(capture["artifactPath"]), capture_width=capture["width"], capture_height=capture["height"],
                params={}, search_key="ocrSearch", cancel_check=cancel_check)
        except DesktopActionCancelled:
            raise
        except DesktopExecutorError as exc:
            facts["ocrError"] = str(exc)
        return facts

    def _window_state(self, params: dict[str, Any], action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        include_screenshot = params.get("includeScreenshot", params.get("include_screenshot", True)) is not False
        include_text = params.get("includeText", params.get("include_text", False)) is True
        include_ocr = params.get("includeOcr", params.get("include_ocr", False)) is True
        window = self._resolve_read_window(params)
        if include_text:
            reason = self._self_target_reason(window)
            if reason:
                raise DesktopExecutorError(reason)
        resolved = {**params, "windowHandle": int(window["windowHandle"]), "titleContains": ""}
        screenshot = None
        if include_screenshot and window.get("minimized") and self._is_bound_unity_window(window, params):
            screenshot = self._screenshot(resolved, action, cancel_check)
            window = self._resolve_read_window(resolved)
        inspection = self._inspect_window(resolved, action, cancel_check, include_menus=False) if include_text else None
        if include_screenshot and screenshot is None:
            screenshot = self._screenshot(resolved, action, cancel_check)
        screenshots = []
        if screenshot:
            screenshots.append(
                {
                    **screenshot,
                    "id": Path(str(screenshot.get("artifactRelativePath") or screenshot.get("artifactPath") or "capture")).name,
                    "originX": screenshot.get("left"),
                    "originY": screenshot.get("top"),
                    "zIndex": 0,
                }
            )
        accessibility = None
        if inspection:
            accessibility = {
                **inspection,
                "focused_element": inspection.get("focusedElementText") or "",
                "selected_elements": inspection.get("selectedElementTexts") or [],
                "selected_text": inspection.get("selectedText") or "",
                "document_text": inspection.get("documentText") or "",
            }
        ocr_result = None
        if include_ocr and screenshot and screenshot.get("artifactPath"):
            ocr_result = self._run_ocr_on_artifact(
                Path(str(screenshot["artifactPath"])),
                capture_width=int(screenshot.get("width") or 0),
                capture_height=int(screenshot.get("height") or 0),
                params=params,
                search_key="ocrSearch",
                cancel_check=cancel_check,
            )
        if screenshot and accessibility:
            summary = "Read the target window screenshot and accessibility state."
        elif screenshot:
            summary = "Read the target window screenshot."
        elif accessibility:
            summary = "Read the target window accessibility state."
        else:
            summary = "Resolved the target window without requesting screenshot or accessibility data."
        result = {
            "operation": "window_state",
            "window": window,
            "includeScreenshot": include_screenshot,
            "screenshot": screenshot,
            "screenshots": screenshots,
            "accessibility": accessibility,
            "summary": summary,
        }
        if ocr_result is not None:
            result["ocr"] = ocr_result
        elif include_ocr and not include_screenshot:
            result["ocrUnavailableReason"] = "includeScreenshot=false; OCR was not run and no screenshot was captured."
        if include_screenshot or include_text:
            self._observe_owned_menus(result, params, action, cancel_check, capture_allowed=include_screenshot)
        return result

    def _observe_owned_menus(self, result, params, action, cancel_check, *, capture_allowed):
        if not self._is_bound_unity_window(result["window"], params):
            return
        read_image = partial(self.read_menu_image, action=action, cancel_check=cancel_check) if capture_allowed else None
        native_menu.observe_owned(result, self._enumerate_windows, read_image)
        if "menus" in result:
            self._raise_if_cancelled(cancel_check)

    @staticmethod
    def _format_accessibility_element(element: dict[str, Any]) -> str:
        index = int(element.get("index") or 0)
        control_type = str(element.get("controlType") or "ControlType.Custom").removeprefix("ControlType.")
        name = str(element.get("name") or "").replace("\r", " ").replace("\n", " ").strip()
        automation_id = str(element.get("automationId") or "").strip()
        details = [f'[{index}] {control_type} "{name[:160]}"']
        if automation_id:
            details.append(f"automationId={automation_id[:120]}")
        if element.get("focused"):
            details.append("focused")
        if element.get("selected"):
            details.append("selected")
        return " ".join(details)

    @classmethod
    def _format_accessibility_tree(cls, window: dict[str, Any], elements: list[dict[str, Any]]) -> str:
        lines = [f'Window: "{str(window.get("title") or "")[:240]}", App: {str(window.get("app") or "")[:320]}']
        for element in elements:
            depth = max(0, min(int(element.get("depth") or 0), 12))
            lines.append(f"{'  ' * depth}{cls._format_accessibility_element(element)}")
        return "\n".join(lines)[:32_000]

    def _inspect_window(self, params: dict[str, Any], action: dict[str, Any], cancel_check: CancelCheck, *,
                        include_menus: bool = True) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        window = self._resolve_read_window(params)
        reason = self._self_target_reason(window)
        if reason:
            raise DesktopExecutorError(reason)
        limit = max(1, min(int(params.get("limit") or 120), 500))
        controls: list[dict[str, Any]] = []
        @_ENUMWINDOWSPROC
        def collect(hwnd: int, _lparam: int) -> bool:
            if len(controls) >= limit:
                return False
            try:
                info = self._window_info(hwnd)
                info["controlId"] = int(self.user32.GetDlgCtrlID(hwnd))
                info["visible"] = bool(self.user32.IsWindowVisible(hwnd))
                controls.append(info)
            except Exception:
                pass
            return True

        self.user32.EnumChildWindows(int(window["windowHandle"]), collect, 0)
        result = {
            "operation": "inspect_window",
            "window": window,
            "count": len(controls),
            "nativeControls": controls,
            "truncated": len(controls) >= limit,
            "accessibilityTree": False,
            "summary": f"Inspected {len(controls)} native child controls.",
        }
        try:
            text_limit = max(256, min(int(params.get("textLimit") or 16_000), 65_536))
            accessibility = self.uia.inspect(
                int(window["windowHandle"]),
                limit=limit,
                text_limit=text_limit,
                cancel_check=cancel_check,
            )
            elements = accessibility.get("elements") if isinstance(accessibility.get("elements"), list) else []
            result.update(
                {
                    "count": len(elements),
                    "controls": elements,
                    "treeItems": accessibility.get("tree") if isinstance(accessibility.get("tree"), list) else elements,
                    "tree": self._format_accessibility_tree(window, elements),
                    "focusedElement": accessibility.get("focusedElement"),
                    "focusedElementText": self._format_accessibility_element(accessibility["focusedElement"])
                    if isinstance(accessibility.get("focusedElement"), dict)
                    else "",
                    "selectedElements": accessibility.get("selectedElements")
                    if isinstance(accessibility.get("selectedElements"), list)
                    else [],
                    "selectedElementTexts": [
                        self._format_accessibility_element(item)
                        for item in accessibility.get("selectedElements", [])
                        if isinstance(item, dict)
                    ],
                    "documentText": str(accessibility.get("documentText") or ""),
                    # True/False only when the source probe proved it; None means
                    # the body source (element-name fallback) cannot prove the end.
                    "documentTextEndReached": self._map_document_end_flag(
                        accessibility.get("documentTextEndReached")
                    ),
                    "selectedText": str(accessibility.get("selectedText") or ""),
                    "accessibilityTree": True,
                    "truncated": bool(accessibility.get("truncated")),
                    "summary": f"Inspected {len(elements)} UI Automation elements.",
                }
            )
            snapshot_id = self._cache_uia_snapshot(
                window,
                elements,
                document_text=str(result.get("documentText") or ""),
                selected_text=str(result.get("selectedText") or ""),
                document_text_end_reached=result.get("documentTextEndReached"),
            )
            result["snapshotId"] = snapshot_id
            if str(result.get("documentText") or ""):
                result.update(self._write_document_artifact(snapshot_id, str(result["documentText"])))
            snapshot_row = getattr(self, "_uia_snapshots", {}).get(int(window["windowHandle"]))
            if isinstance(snapshot_row, dict):
                result["snapshotObservedWallClock"] = snapshot_row.get("observedWallClock")
        except DesktopUiaCancelled as exc:
            raise DesktopActionCancelled(str(exc)) from exc
        except DesktopUiaError as exc:
            result["controls"] = controls
            result["accessibilityError"] = str(exc)[-500:]
        if include_menus:
            self._observe_owned_menus(result, params, action, cancel_check,
                                      capture_allowed=params.get("includeScreenshot") is True)
        return result

    # Upper bound for the in-memory text capture of one snapshot; the durable
    # full capture always lives in the artifact file next to the screenshots.
    SNAPSHOT_TEXT_MAX_CHARS = 1_000_000
    # Live continuation re-reads this much of the already-captured tail and
    # requires a byte match before appending; a mismatch means the document
    # changed under the snapshot and the append is refused.
    SEAM_OVERLAP_CHARS = 64

    @staticmethod
    def _map_document_end_flag(raw: Any) -> bool | None:
        if raw is True:
            return True
        if raw is False:
            return False
        return None  # 'unknown': the body source cannot prove the document end

    def _document_artifact_path(self, snapshot_id: str) -> Path:
        return self.capture_dir / "documents" / f"{snapshot_id}.txt"

    def _write_document_artifact(self, snapshot_id: str, text: str) -> dict[str, Any]:
        try:
            path = self._document_artifact_path(snapshot_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            # Byte-faithful capture: no newline translation on the durable copy.
            with path.open("w", encoding="utf-8", newline="") as handle:
                handle.write(text)
            return {"documentArtifactPath": str(path), "documentArtifactChars": len(text)}
        except OSError:
            return {}

    def _cache_uia_snapshot(
        self,
        window: dict[str, Any],
        elements: list[dict[str, Any]],
        *,
        document_text: str = "",
        selected_text: str = "",
        document_text_end_reached: bool | None = False,
    ) -> str:
        hwnd = int(window["windowHandle"])
        observed_at = time.monotonic()
        snapshot_id = f"snap-{hwnd}-{int(observed_at * 1000)}"
        snapshots = getattr(self, "_uia_snapshots", None)
        if not isinstance(snapshots, dict):
            snapshots = {}
            self._uia_snapshots = snapshots
        snapshots[hwnd] = {
            "snapshotId": snapshot_id,
            "windowHandle": hwnd,
            "applicationId": window.get("applicationId"),
            "observedAt": observed_at,
            "observedWallClock": datetime.now().astimezone().isoformat(timespec="seconds"),
            "processId": int(window.get("processId") or 0),
            "processPath": str(window.get("processPath") or ""),
            "windowTitle": str(window.get("title") or ""),
            "elements": [dict(item) for item in elements[:500] if isinstance(item, dict)],
            "documentText": str(document_text or ""),
            "documentTextEndReached": document_text_end_reached,
            "selectedText": str(selected_text or ""),
        }
        if len(snapshots) > 20:
            oldest = min(snapshots, key=lambda key: float(snapshots[key].get("observedAt") or 0))
            snapshots.pop(oldest, None)
        return snapshot_id

    def _read_snapshot(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        snapshot_id = str(params.get("snapshotId") or "").strip()
        if not snapshot_id:
            raise DesktopExecutorError("read_snapshot requires a snapshotId from a prior inspect_window result.")
        snapshot = next(
            (
                item
                for item in getattr(self, "_uia_snapshots", {}).values()
                if isinstance(item, dict) and item.get("snapshotId") == snapshot_id
            ),
            None,
        )
        if not isinstance(snapshot, dict):
            raise DesktopExecutorError(
                "snapshot_expired: "
                f"Snapshot {snapshot_id[:120]} is no longer cached (evicted or replaced); "
                "call inspect_window again to capture a fresh snapshot and restart paging from offset 0."
            )
        if params.get("_requiredUnityProcessId") is not None:
            self._validate_window_identity(snapshot, params)
            self._resolve_read_window({**params, "windowHandle": snapshot["windowHandle"]})
        try:
            offset = max(0, int(params.get("offset") or 0))
            limit = max(1, min(int(params.get("limit") or 80), 500))
            text_offset = max(0, int(params.get("textOffset") or 0))
            text_limit = max(1, min(int(params.get("textLimit") or 9000), 16000))
        except (TypeError, ValueError) as exc:
            raise DesktopExecutorError("read_snapshot offset/limit/textOffset/textLimit must be integers.") from exc
        elements = [item for item in snapshot.get("elements") if isinstance(item, dict)]
        document = str(snapshot.get("documentText") or "")
        continuation_note = ""
        # Pages beyond the captured text continue reading the live document and
        # append to this same snapshot. The live read overlaps the captured tail
        # and requires a byte-identical seam before appending, so a document
        # that changed under the snapshot is never spliced. Failures keep
        # serving the captured text and say so instead of pretending completion.
        window_handle = int(snapshot.get("windowHandle") or 0)
        if (
            window_handle
            and snapshot.get("documentTextEndReached") is not True
            and text_offset + text_limit > len(document)
        ):
            overlap = min(self.SEAM_OVERLAP_CHARS, len(document))
            fetch_from = len(document) - overlap
            fetch_limit = max(256, text_offset + text_limit - fetch_from)
            try:
                live = self.uia.read_text(
                    window_handle,
                    text_offset=fetch_from,
                    text_limit=fetch_limit,
                    cancel_check=cancel_check,
                )
                fetched = str(live.get("text") or "")
                if not fetched:
                    continuation_note = "liveTextContinuation=unavailable: the live document had no more readable text"
                elif fetched[:overlap] != document[fetch_from:]:
                    continuation_note = (
                        "liveTextContinuation=stale: the live document changed under this snapshot "
                        "(the paging seam does not match); the snapshot is no longer valid — "
                        "re-run inspect_window for a fresh snapshot"
                    )
                else:
                    appended = fetched[overlap:]
                    if appended and len(document) + len(appended) <= self.SNAPSHOT_TEXT_MAX_CHARS:
                        document = document + appended
                        snapshot["documentText"] = document
                        snapshot["documentTextEndReached"] = self._map_document_end_flag(live.get("endReached"))
                        self._write_document_artifact(snapshot_id, document)
                    elif appended:
                        continuation_note = (
                            "liveTextContinuation=cache_exhausted: the snapshot text cache is full; "
                            "the artifact file holds the durable capture"
                        )
                    if not appended and not continuation_note:
                        continuation_note = "liveTextContinuation=unavailable: the live document had no more readable text"
            except DesktopUiaCancelled as exc:
                raise DesktopActionCancelled(str(exc)) from exc
            except DesktopUiaError as exc:
                continuation_note = (
                    "liveTextContinuation=unavailable: "
                    f"the live document could not be read ({str(exc)[-200:]}); serve captured text only"
                )
        shown_elements = elements[offset : offset + limit]
        shown_text = document[text_offset : text_offset + text_limit]
        snapshot_end = snapshot.get("documentTextEndReached")
        if snapshot_end is True:
            computed_end: bool | None = text_offset + text_limit >= len(document)
        elif snapshot_end is False:
            computed_end = False
        else:
            computed_end = None  # the body source cannot prove the document end
        result = {
            "operation": "read_snapshot",
            "snapshotId": snapshot_id,
            "observedWallClock": snapshot.get("observedWallClock"),
            "windowTitle": snapshot.get("windowTitle"),
            "elementOffset": offset,
            "elementCount": len(elements),
            "elements": shown_elements,
            "nextElementOffset": offset + limit if offset + limit < len(elements) else None,
            "textOffset": text_offset,
            "documentTextLength": len(document),
            "documentText": shown_text,
            "documentTextEndReached": computed_end,
            # When the capture is not provably finished, a page that reaches the
            # capture frontier still points at the frontier so the next page
            # triggers live continuation instead of silently ending the read.
            "nextTextOffset": (
                text_offset + text_limit
                if text_offset + text_limit < len(document)
                else (len(document) if computed_end is not True else None)
            ),
            "summary": (
                f"Snapshot page: elements {offset}–{offset + len(shown_elements)} of {len(elements)}, "
                f"text chars {text_offset}–{text_offset + len(shown_text)} of {len(document)}."
            ),
        }
        if continuation_note:
            result["liveTextContinuation"] = continuation_note.split(": ", 1)[0].split("=", 1)[1]
            result["liveTextContinuationDetail"] = continuation_note
        try:
            artifact_path = self._document_artifact_path(snapshot_id)
            if artifact_path.exists():
                result["documentArtifactPath"] = str(artifact_path)
                result["documentArtifactChars"] = len(document)
        except (AttributeError, OSError):
            # The artifact pointer is optional page metadata; paging itself
            # must never depend on the artifact store.
            pass
        return result

    def _observed_element_expectations(self, window: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        if params.get("elementIndex") in (None, ""):
            return {}
        hwnd = int(window["windowHandle"])
        snapshot = getattr(self, "_uia_snapshots", {}).get(hwnd)
        if not isinstance(snapshot, dict) or time.monotonic() - float(snapshot.get("observedAt") or 0) > 120:
            age = (
                f"the cached observation is {int(time.monotonic() - float(snapshot.get('observedAt') or 0))}s old (max 120)"
                if isinstance(snapshot, dict)
                else "no snapshot is cached for this window"
            )
            raise DesktopExecutorError(
                "The element index has no fresh accessibility observation "
                f"({age}); call window_state or inspect_window with text first, then retry with the new elementIndex."
            )
        if (int(snapshot.get("processId") or 0) != int(window.get("processId") or 0)
                or snapshot.get("applicationId") != window.get("applicationId")):
            raise DesktopExecutorError("The element index belongs to a stale window process or application.")
        try:
            index = int(params["elementIndex"])
        except (TypeError, ValueError) as exc:
            raise DesktopExecutorError("elementIndex must be an integer.") from exc
        elements = snapshot.get("elements") if isinstance(snapshot.get("elements"), list) else []
        observed = next((item for item in elements if int(item.get("index") or 0) == index), None)
        if not isinstance(observed, dict):
            raise DesktopExecutorError("The element index was not present in the latest accessibility observation.")
        return {
            "expectedName": str(observed.get("name") or ""),
            "expectedAutomationId": str(observed.get("automationId") or ""),
            "expectedControlType": str(observed.get("controlType") or ""),
            "expectedClassName": str(observed.get("className") or ""),
        }

    def _uia_action(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        self._focus_window(params, {}, cancel_check)
        window = self._resolve_input_window(params)
        operation = self._normalize_operation(params.get("operation"))
        operation_map = {
            "focus_element": "focus",
            "invoke_element": "invoke",
            "set_value": "set_value",
            "secondary_action": "secondary_action",
        }
        request = {
            "operation": operation_map[operation],
            "windowHandle": int(window["windowHandle"]),
            "limit": max(1, min(int(params.get("limit") or 500), 500)),
        }
        for key in ("elementIndex", "automationId", "name", "controlType", "action"):
            if params.get(key) not in (None, ""):
                request[key] = params[key]
        request.update(self._observed_element_expectations(window, params))
        if operation == "secondary_action":
            request["action"] = re.sub(
                r"[^a-z0-9]+",
                "_",
                str(params.get("action") or "").strip().lower(),
            ).strip("_")
        if operation == "set_value":
            request["value"] = str(params.get("value") or params.get("text") or "")
        try:
            result = self.uia.execute(request, cancel_check)
        except DesktopUiaCancelled as exc:
            raise DesktopActionCancelled(str(exc), mutation_started=exc.mutation_started) from exc
        except DesktopUiaError as exc:
            raise DesktopExecutorError(str(exc), mutation_started=exc.mutation_started) from exc
        if result.get("mutationStarted") is True:
            self._mark_mutation_started()
        self._raise_if_cancelled(cancel_check)
        performed = str(result.get("performed") or "")
        if operation == "set_value" and performed == "keyboard_replace_required":
            value = str(request.get("value") or "")
            element = result.get("element") if isinstance(result.get("element"), dict) else {}
            rect = element.get("rect") if isinstance(element.get("rect"), dict) else {}
            width = int(rect.get("width") or 0)
            height = int(rect.get("height") or 0)
            if width <= 0 or height <= 0:
                raise DesktopExecutorError("The editable UI Automation element has no clickable bounds.")
            if callable(_action.get("_authorizeApplication")):
                self._pixel_observation(params)
            self._send_pointer_click(
                window, int(rect["left"]) + width // 2, int(rect["top"]) + height // 2,
                "left", 1, 0, cancel_check,
            )
            self._key_press({**params, "key": "Control_L+a"}, {}, cancel_check)
            if value:
                self._type_text({**params, "text": value}, {}, cancel_check)
            else:
                self._key_press({**params, "key": "BackSpace"}, {}, cancel_check)
            performed = "keyboard_replace"
        return {
            "operation": operation,
            "performed": performed,
            "element": result.get("element"),
            "characterCount": len(str(request.get("value") or "")) if operation == "set_value" else 0,
            "summary": f"UI Automation {performed or operation} completed.",
        }

    def _cursor_position(self, _params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        point = _POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            raise DesktopExecutorError("GetCursorPos failed.")
        return {"operation": "cursor_position", "x": int(point.x), "y": int(point.y), "summary": "Read the current pointer position."}

    def _point_from_params(self, params: dict[str, Any], bounds: dict[str, int]) -> tuple[int, int]:
        has_ratio = "xRatio" in params or "yRatio" in params
        relative = params.get("relativeToWindow", True) is not False
        if has_ratio and not relative:
            raise DesktopExecutorError("Pointer ratios are always relative to the target window.")
        if has_ratio:
            if "xRatio" not in params or "yRatio" not in params:
                raise DesktopExecutorError("Pointer ratio operations require both xRatio and yRatio.")
            x_ratio = float(params["xRatio"])
            y_ratio = float(params["yRatio"])
            if not 0 <= x_ratio <= 1 or not 0 <= y_ratio <= 1:
                raise DesktopExecutorError("Pointer ratios must be between 0 and 1.")
            x = round(max(0, bounds["width"] - 1) * x_ratio)
            y = round(max(0, bounds["height"] - 1) * y_ratio)
        else:
            if "x" not in params or "y" not in params:
                raise DesktopExecutorError("Pointer operations require x/y or xRatio/yRatio coordinates.")
            x = int(params["x"])
            y = int(params["y"])
            if relative:
                vw, vh = bounds["visionWidth"], bounds["visionHeight"]
                width, height = bounds["width"], bounds["height"]
                image = (params.get("imageWidth"), params.get("imageHeight"))
                space = params.get("coordinateSpace", "native" if image == (width, height) else "vision")
                if space not in ("vision", "native"):
                    raise DesktopExecutorError("coordinateSpace must be 'vision' or 'native' for window pixels.")
                source_w, source_h = (vw, vh) if space == "vision" else (width, height)
                if image != (None, None) and image != (source_w, source_h):
                    raise DesktopExecutorError(
                        f"imageWidth/imageHeight {image} do not match coordinateSpace={space} for this screenshot. "
                        f"vision={vw}x{vh}, native={width}x{height}."
                    )
                if not (0 <= x < source_w and 0 <= y < source_h):
                    raise DesktopExecutorError(
                        f"Pointer ({x}, {y}) is outside the observed screenshot in coordinateSpace={space}. "
                        f"vision={vw}x{vh}, native={width}x{height}, origin top left."
                    )
                x = round(x * width / source_w)
                y = round(y * height / source_h)
        left, top = bounds["left"], bounds["top"]
        if relative:
            x += left
            y += top
        elif not (left <= x < left + bounds["width"] and top <= y < top + bounds["height"]):
            raise DesktopExecutorError("Pointer coordinates are outside the observed screenshot.")
        screen = self._virtual_screen_rect()
        if x < screen["left"] or x >= screen["right"] or y < screen["top"] or y >= screen["bottom"]:
            raise DesktopExecutorError(f"Pointer coordinates ({x}, {y}) are outside the virtual desktop.")
        return x, y

    def _move_pointer(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        window, bounds = self._pixel_observation(params)
        x, y = self._point_from_params(params, bounds)
        self._require_interactive_desktop()
        self._require_pointer_hit(window, x, y)
        self._set_cursor_position(x, y, "SetCursorPos failed.")
        return {"operation": "move_pointer", "x": x, "y": y, "summary": f"Moved the pointer to ({x}, {y})."}

    def _set_cursor_position(self, x: int, y: int, error_message: str) -> None:
        if not self.user32.SetCursorPos(x, y):
            raise DesktopExecutorError(error_message)
        self._mark_mutation_started()

    def _send_mouse(self, flags: int, mouse_data: int = 0) -> None:
        item = _INPUT(type=self.INPUT_MOUSE, mi=_MOUSEINPUT(0, 0, mouse_data, flags, 0, 0))
        sent = int(self.user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_INPUT)))
        if sent != 1:
            raise DesktopExecutorError(f"SendInput mouse event failed with Windows error {ctypes.get_last_error()}.")
        self._mark_mutation_started()

    def _element_click_point(self, params: dict[str, Any], cancel_check: CancelCheck) -> tuple[int, int, dict[str, Any]]:
        window = self._resolve_input_window(params)
        request: dict[str, Any] = {
            "operation": "resolve",
            "windowHandle": int(window["windowHandle"]),
            "limit": max(1, min(int(params.get("limit") or 500), 500)),
            "textLimit": 256,
        }
        for key in ("elementIndex", "automationId", "name", "controlType"):
            if params.get(key) not in (None, ""):
                request[key] = params[key]
        request.update(self._observed_element_expectations(window, params))
        try:
            result = self.uia.execute(request, cancel_check)
        except DesktopUiaCancelled as exc:
            raise DesktopActionCancelled(str(exc)) from exc
        except DesktopUiaError as exc:
            raise DesktopExecutorError(str(exc)) from exc
        element = result.get("element") if isinstance(result.get("element"), dict) else {}
        if element.get("enabled") is False:
            raise DesktopExecutorError("The target UI Automation element is disabled.")
        if element.get("offscreen") is True:
            raise DesktopExecutorError("The target UI Automation element is offscreen; scroll it into view first.")
        rect = element.get("rect") if isinstance(element.get("rect"), dict) else {}
        width = int(rect.get("width") or 0)
        height = int(rect.get("height") or 0)
        if width <= 0 or height <= 0:
            raise DesktopExecutorError("The target UI Automation element has no clickable bounds.")
        x = int(rect.get("left") or 0) + width // 2
        y = int(rect.get("top") or 0) + height // 2
        screen = self._virtual_screen_rect()
        if x < screen["left"] or x >= screen["right"] or y < screen["top"] or y >= screen["bottom"]:
            raise DesktopExecutorError("The target UI Automation element is outside the virtual desktop.")
        return x, y, element

    def _click(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._focus_pointer_window(params, cancel_check)
        element_target = any(params.get(key) not in (None, "") for key in ("elementIndex", "automationId", "name"))
        if element_target:
            window = self._resolve_input_window(params)
            x, y, element = self._element_click_point(params, cancel_check)
        else:
            window, bounds = self._pixel_observation(params)
            x, y = self._point_from_params(params, bounds)
            element = None
        button = str(params.get("button") or "left").strip().lower()
        clicks = max(1, min(int(params.get("clicks") or 1), 3))
        interval = max(0, min(int(params.get("intervalMs") or 80), 1000)) / 1000
        screenshot_id = str(params.get("screenshotId") or "").strip()
        consumed = screenshot_id and self._screenshot_snapshots.pop(screenshot_id, None) is not None
        try:
            self._send_pointer_click(window, x, y, button, clicks, interval, cancel_check)
        except DesktopExecutorError as exc:
            if consumed:
                exc.args = (f"{exc} consumedScreenshotId={screenshot_id}; no longer valid for input.",)
            raise
        return {
            "operation": "click",
            **({"consumedScreenshotId": screenshot_id} if consumed else {}),
            "x": x,
            "y": y,
            "button": button,
            "clicks": clicks,
            "element": element,
            "summary": f"Clicked {button} at ({x}, {y}).",
        }

    def _send_pointer_click(
        self, window: dict[str, Any], x: int, y: int, button: str, clicks: int, interval: float,
        cancel_check: CancelCheck,
    ) -> None:
        flags = {
            "left": (self.MOUSEEVENTF_LEFTDOWN, self.MOUSEEVENTF_LEFTUP),
            "right": (self.MOUSEEVENTF_RIGHTDOWN, self.MOUSEEVENTF_RIGHTUP),
            "middle": (self.MOUSEEVENTF_MIDDLEDOWN, self.MOUSEEVENTF_MIDDLEUP),
        }.get(button)
        if flags is None:
            raise DesktopExecutorError("click button must be left, right, or middle.")
        self._raise_if_cancelled(cancel_check)
        self._require_pointer_hit(window, x, y)
        self._set_cursor_position(x, y, "SetCursorPos failed before click.")
        for index in range(clicks):
            self._raise_if_cancelled(cancel_check)
            self._require_pointer_hit(window, x, y)
            self._send_mouse(flags[0])
            self._send_mouse(flags[1])
            if index + 1 < clicks and interval:
                time.sleep(interval)

    def _drag_points(self, params: dict[str, Any], bounds: dict[str, int]) -> tuple[tuple[int, int], tuple[int, int]]:
        def point(prefix: str) -> tuple[int, int]:
            keys = ("relativeToWindow", "coordinateSpace", "imageWidth", "imageHeight")
            candidate = {key: params[key] for key in keys if key in params}
            ratio_x = params.get(f"{prefix}XRatio")
            ratio_y = params.get(f"{prefix}YRatio")
            if ratio_x is not None or ratio_y is not None:
                candidate["xRatio"] = ratio_x
                candidate["yRatio"] = ratio_y
            else:
                candidate["x"] = params.get(f"{prefix}X")
                candidate["y"] = params.get(f"{prefix}Y")
            return self._point_from_params(candidate, bounds)

        return point("from"), point("to")

    def _drag(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._focus_pointer_window(params, cancel_check)
        window, bounds = self._pixel_observation(params)
        (from_x, from_y), (to_x, to_y) = self._drag_points(params, bounds)
        duration_ms = max(50, min(int(params.get("durationMs") or 500), 5000))
        steps = max(2, min(int(params.get("steps") or max(4, duration_ms // 25)), 120))
        self._raise_if_cancelled(cancel_check)
        self._require_pointer_hit(window, from_x, from_y)
        self._require_pointer_hit(window, to_x, to_y)
        self._set_cursor_position(from_x, from_y, "SetCursorPos failed before drag.")
        self._send_mouse(self.MOUSEEVENTF_LEFTDOWN)
        try:
            for index in range(1, steps + 1):
                self._raise_if_cancelled(cancel_check)
                ratio = index / steps
                x = round(from_x + (to_x - from_x) * ratio)
                y = round(from_y + (to_y - from_y) * ratio)
                self._require_pointer_hit(window, x, y)
                self._set_cursor_position(x, y, "SetCursorPos failed during drag.")
                time.sleep(duration_ms / steps / 1000)
        finally:
            self._send_mouse(self.MOUSEEVENTF_LEFTUP)
        return {
            "operation": "drag",
            "fromX": from_x,
            "fromY": from_y,
            "toX": to_x,
            "toY": to_y,
            "durationMs": duration_ms,
            "summary": f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y}).",
        }

    def _scroll(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        self._focus_pointer_window(params, cancel_check)
        window, bounds = self._pixel_observation(params)
        x, y = self._point_from_params(params, bounds)
        self._require_pointer_hit(window, x, y)
        self._set_cursor_position(x, y, "SetCursorPos failed before scroll.")
        self._require_pointer_hit(window, x, y)
        has_axis_deltas = any(key in params for key in ("scrollX", "scroll_x", "scrollY", "scroll_y"))
        if has_axis_deltas:
            scroll_x = max(-12000, min(int(params.get("scrollX") or params.get("scroll_x") or 0), 12000))
            scroll_y = max(-12000, min(int(params.get("scrollY") or params.get("scroll_y") or 0), 12000))
            if scroll_y:
                self._send_mouse(self.MOUSEEVENTF_WHEEL, (-scroll_y) & 0xFFFFFFFF)
            if scroll_x:
                self._send_mouse(self.MOUSEEVENTF_HWHEEL, scroll_x & 0xFFFFFFFF)
            return {
                "operation": "scroll",
                "scrollX": scroll_x,
                "scrollY": scroll_y,
                "summary": f"Scrolled by ({scroll_x}, {scroll_y}) wheel units.",
            }
        delta = max(-12000, min(int(params.get("delta") or (int(params.get("notches") or -3) * self.WHEEL_DELTA)), 12000))
        self._send_mouse(self.MOUSEEVENTF_WHEEL, delta & 0xFFFFFFFF)
        return {"operation": "scroll", "delta": delta, "scrollX": 0, "scrollY": -delta, "summary": f"Scrolled by {delta} wheel units."}

    def _window_family_is_active(self, window: dict[str, Any]) -> bool:
        foreground = int(self.user32.GetForegroundWindow() or 0)
        if not foreground or window.get("minimized"):
            return False
        if foreground == window["windowHandle"]:
            return True
        foreground_window = self._window_info(foreground)
        same_process = window.get("processId") == foreground_window.get("processId")
        owner = window.get("rootOwnerWindowHandle")
        same_owner = owner and owner == foreground_window.get("rootOwnerWindowHandle")
        thread_id = window.get("threadId")
        active_dropdown = (
            window.get("className") in self.NATIVE_DROPDOWN_CLASSES
            and thread_id and thread_id == foreground_window.get("threadId")
        )
        return bool(same_process and (same_owner or active_dropdown))

    def _focus_pointer_window(self, params: dict[str, Any], cancel_check: CancelCheck) -> None:
        window = self._resolve_input_window(params)
        # Activating a popup, or its owner again, can dismiss the observed menu.
        if self._window_family_is_active(window):
            self._require_interactive_desktop()
        else:
            self._focus_window(params, {}, cancel_check)

    def _require_pointer_hit(self, window: dict[str, Any], x: int, y: int) -> None:
        hit = int(self.user32.WindowFromPoint(_POINT(x, y)) or 0)
        target = int(window["windowHandle"])
        if hit != target and (not hit or int(self.user32.GetAncestor(hit, self.GA_ROOT) or 0) != target):
            raise DesktopExecutorError("A different window is at the observed pointer coordinate; inspect the visible target again.")
        process_id = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hit, ctypes.byref(process_id))
        if int(process_id.value) != window["processId"]:
            raise DesktopExecutorError("A different process is at the observed pointer coordinate.")

    def _focus_window(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        window = self._resolve_input_window(params)
        self._require_interactive_desktop()
        hwnd = int(window["windowHandle"])
        original_foreground = int(self.user32.GetForegroundWindow() or 0)
        if original_foreground == hwnd and not window.get("minimized"):
            return {"operation": "focus_window", "window": window, "summary": f"Window already focused: {window.get('title') or hwnd}"}
        if window.get("minimized"):
            self.user32.ShowWindow(hwnd, self.SW_RESTORE)
            if not self.user32.IsIconic(hwnd):
                self._mark_mutation_started(confirmed=True)
        current_thread = int(self.kernel32.GetCurrentThreadId())
        target_thread = int(self.user32.GetWindowThreadProcessId(hwnd, None))
        foreground = int(self.user32.GetForegroundWindow() or 0)
        foreground_thread = int(self.user32.GetWindowThreadProcessId(foreground, None)) if foreground else 0
        attached_target = bool(target_thread and target_thread != current_thread and self.user32.AttachThreadInput(current_thread, target_thread, True))
        attached_foreground = bool(
            foreground_thread
            and foreground_thread not in {current_thread, target_thread}
            and self.user32.AttachThreadInput(current_thread, foreground_thread, True)
        )
        try:
            self.user32.BringWindowToTop(hwnd)
            self.user32.SetForegroundWindow(hwnd)
        finally:
            if attached_foreground:
                self.user32.AttachThreadInput(current_thread, foreground_thread, False)
            if attached_target:
                self.user32.AttachThreadInput(current_thread, target_thread, False)
        foreground = int(self.user32.GetForegroundWindow() or 0)
        if foreground == hwnd and foreground != original_foreground:
            self._mark_mutation_started(confirmed=True)
        if foreground != hwnd:
            raise DesktopExecutorError("Windows denied foreground focus for the target window.")
        if self.user32.IsIconic(hwnd):
            raise DesktopExecutorError("The target window did not restore.")
        updated = self._window_info(hwnd)
        return {"operation": "focus_window", "window": updated, "summary": f"Focused window: {updated.get('title') or hwnd}"}

    def _desktop_name(self, desktop: int) -> str:
        name = ctypes.create_unicode_buffer(256)
        if desktop and self.user32.GetUserObjectInformationW(
            desktop, self.UOI_NAME, name, ctypes.sizeof(name), None,
        ):
            return name.value.casefold()
        return ""

    def _require_interactive_desktop(self) -> None:
        input_desktop = self.user32.OpenInputDesktop(0, False, self.DESKTOP_READOBJECTS)
        blocked = "Windows is on a locked, secure, or unavailable input desktop. Handle it yourself before resuming."
        if not input_desktop:
            raise DesktopExecutorError(blocked)
        try:
            active_name = self._desktop_name(input_desktop)
            thread_desktop = self.user32.GetThreadDesktop(self.kernel32.GetCurrentThreadId())
            if not active_name or active_name in {"winlogon", "disconnect", "screen-saver"} or active_name != self._desktop_name(thread_desktop):
                raise DesktopExecutorError(blocked)
        finally:
            self.user32.CloseDesktop(input_desktop)
        foreground = int(self.user32.GetForegroundWindow() or 0)
        if foreground:
            process_id = wintypes.DWORD()
            self.user32.GetWindowThreadProcessId(foreground, ctypes.byref(process_id))
            if Path(self._process_path(int(process_id.value))).name.casefold() in self.SECURE_PROMPT_PROCESS_NAMES:
                raise DesktopExecutorError("A Windows security or sign-in prompt is active. Handle it yourself before resuming.")

    def _send_key(self, virtual_key: int, *, key_up: bool = False, scan_code: int = 0, unicode_input: bool = False) -> None:
        flags = self.KEYEVENTF_KEYUP if key_up else 0
        if unicode_input:
            flags |= self.KEYEVENTF_UNICODE
        item = _INPUT(
            type=self.INPUT_KEYBOARD,
            ki=_KEYBDINPUT(0 if unicode_input else virtual_key, scan_code, flags, 0, 0),
        )
        sent = int(self.user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_INPUT)))
        if sent != 1:
            raise DesktopExecutorError(f"SendInput keyboard event failed with Windows error {ctypes.get_last_error()}.")
        self._mark_mutation_started()

    def _virtual_key(self, name: str) -> int:
        normalized = str(name or "").strip().lower().replace("_", "")
        if normalized in self.KEY_CODES:
            return self.KEY_CODES[normalized]
        numpad_match = re.fullmatch(r"(?:kp|numpad)([0-9])", normalized)
        if numpad_match:
            return 0x60 + int(numpad_match.group(1))
        if re.fullmatch(r"f(?:[1-9]|1\d|2[0-4])", normalized):
            return 0x70 + int(normalized[1:]) - 1
        if len(normalized) == 1 and normalized.isascii() and normalized.isalnum():
            return ord(normalized.upper())
        raise DesktopExecutorError(f"Unsupported key name: {name}")

    @staticmethod
    def _key_names_from_params(params: dict[str, Any]) -> list[str]:
        raw_keys = params.get("keys")
        if isinstance(raw_keys, str):
            return [item.strip() for item in raw_keys.split("+") if item.strip()]
        if isinstance(raw_keys, list):
            keys: list[str] = []
            for raw_key in raw_keys:
                keys.extend(item.strip() for item in str(raw_key).split("+") if item.strip())
            return keys
        return [item.strip() for item in str(params.get("key") or "").split("+") if item.strip()]

    def _key_press(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        keys = self._key_names_from_params(params)
        if not keys or len(keys) > 8:
            raise DesktopExecutorError("key_press requires one to eight keys.")
        blocked_keys = {"win", "windows", "meta", "cmd", "command", "super", "os"}
        if any(str(key).strip().lower().replace("_l", "").replace("_r", "") in blocked_keys for key in keys):
            raise DesktopExecutorError("Computer Use does not allow Windows, Meta, Command, Super, or OS key shortcuts.")
        target = int(self._focus_window(params, {}, cancel_check)["window"]["windowHandle"])
        virtual_keys = [self._virtual_key(item) for item in keys]
        repeat = max(1, min(int(params.get("repeat") or 1), 20))
        interval = max(0, min(int(params.get("intervalMs") or 50), 1000)) / 1000
        for index in range(repeat):
            self._raise_if_cancelled(cancel_check)
            pressed = []
            try:
                for virtual_key in virtual_keys:
                    self._require_keyboard_focus(target, index * len(virtual_keys) + len(pressed), "key-down events")
                    self._send_key(virtual_key)
                    pressed.append(virtual_key)
            finally:
                for virtual_key in reversed(pressed):
                    self._send_key(virtual_key, key_up=True)
            if index + 1 < repeat and interval:
                time.sleep(interval)
        return {"operation": "key_press", "keys": keys, "repeat": repeat, "summary": f"Pressed {'+'.join(keys)}."}

    def _type_text(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        text = str(params.get("text") or "")
        if not text:
            raise DesktopExecutorError("type_text requires non-empty text.")
        if len(text) > 8000:
            raise DesktopExecutorError("type_text supports at most 8000 characters.")
        target = int(self._focus_window(params, {}, cancel_check)["window"]["windowHandle"])
        delay = max(0, min(int(params.get("delayMs") or 0), 250)) / 1000
        utf16 = text.encode("utf-16-le")
        units = [int.from_bytes(utf16[index : index + 2], "little") for index in range(0, len(utf16), 2)]
        for sent, unit in enumerate(units):
            self._raise_if_cancelled(cancel_check)
            self._require_keyboard_focus(target, sent, "UTF-16 units")
            self._send_key(0, scan_code=unit, unicode_input=True)
            self._send_key(0, key_up=True, scan_code=unit, unicode_input=True)
            if delay:
                time.sleep(delay)
        return {"operation": "type_text", "characterCount": len(text), "summary": f"Typed {len(text)} characters."}

    def _require_keyboard_focus(self, window_handle: int, sent: int, unit: str) -> None:
        if int(self.user32.GetForegroundWindow() or 0) != window_handle:
            raise DesktopExecutorError(
                f"The keyboard target lost foreground focus. Already sent: {sent} {unit}. Remaining input stopped.",
                mutation_started=sent > 0,
            )

    def _wait(self, params: dict[str, Any], _action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        duration_ms = max(0, min(int(params.get("durationMs") or params.get("ms") or 500), 30_000))
        deadline = time.monotonic() + duration_ms / 1000
        while time.monotonic() < deadline:
            self._raise_if_cancelled(cancel_check)
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return {"operation": "wait", "durationMs": duration_ms, "summary": f"Waited {duration_ms} ms."}

    def _capture_bitmap(self, left: int, top: int, width: int, height: int, hwnd: int = 0) -> bytes:
        if width <= 0 or height <= 0 or width > 16384 or height > 16384 or width * height > 80_000_000:
            raise DesktopExecutorError("Screenshot dimensions are invalid or exceed the capture limit.")
        source_dc = self.user32.GetDC(0)
        if not source_dc:
            raise DesktopExecutorError("GetDC failed for screenshot capture.")
        memory_dc = self.gdi32.CreateCompatibleDC(source_dc)
        bitmap = self.gdi32.CreateCompatibleBitmap(source_dc, width, height)
        previous = self.gdi32.SelectObject(memory_dc, bitmap) if memory_dc and bitmap else 0
        try:
            if not memory_dc or not bitmap or not previous:
                raise DesktopExecutorError("Unable to allocate a Windows screenshot bitmap.")
            if hwnd:
                captured = bool(self.user32.PrintWindow(hwnd, memory_dc, self.PW_RENDERFULLCONTENT))
            else:
                captured = bool(
                    self.gdi32.BitBlt(
                        memory_dc,
                        0,
                        0,
                        width,
                        height,
                        source_dc,
                        left,
                        top,
                        self.SRCCOPY | self.CAPTUREBLT,
                    )
                )
            if not captured:
                method = "PrintWindow" if hwnd else "BitBlt"
                raise DesktopExecutorError(f"Windows {method} screenshot capture failed.")
            image_size = width * height * 4
            info = _BITMAPINFO()
            info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            info.bmiHeader.biWidth = width
            info.bmiHeader.biHeight = -height
            info.bmiHeader.biPlanes = 1
            info.bmiHeader.biBitCount = 32
            info.bmiHeader.biCompression = 0
            info.bmiHeader.biSizeImage = image_size
            buffer = ctypes.create_string_buffer(image_size)
            rows = int(
                self.gdi32.GetDIBits(
                    memory_dc,
                    bitmap,
                    0,
                    height,
                    buffer,
                    ctypes.byref(info),
                    self.DIB_RGB_COLORS,
                )
            )
            if rows != height:
                raise DesktopExecutorError("GetDIBits did not return the full screenshot.")
            dib_header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, image_size, 0, 0, 0, 0)
            file_header = struct.pack("<2sIHHI", b"BM", 14 + len(dib_header) + image_size, 0, 0, 14 + len(dib_header))
            return file_header + dib_header + buffer.raw
        finally:
            if previous and memory_dc:
                self.gdi32.SelectObject(memory_dc, previous)
            if bitmap:
                self.gdi32.DeleteObject(bitmap)
            if memory_dc:
                self.gdi32.DeleteDC(memory_dc)
            self.user32.ReleaseDC(0, source_dc)

    def _prune_capture_dir(self, *, keep_path: Path, max_files: int = 100, max_bytes: int = 512 * 1024 * 1024) -> None:
        try:
            root = self.capture_dir.resolve()
            keep = keep_path.resolve()
            files = [
                path
                for path in root.iterdir()
                if path.is_file() and path.suffix.casefold() in {".bmp", ".png"}
            ]
            files.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
            retained_bytes = 0
            for index, path in enumerate(files):
                size = path.stat().st_size
                should_remove = path != keep and (index >= max_files or retained_bytes + size > max_bytes)
                if should_remove:
                    path.unlink(missing_ok=True)
                else:
                    retained_bytes += size
        except OSError:
            pass

    def _cache_screenshot_state(
        self,
        screenshot_id: str,
        window: dict[str, Any],
        bounds: dict[str, int],
        *,
        artifact_path: Path | str | None = None,
    ) -> dict[str, Any]:
        snapshots = getattr(self, "_screenshot_snapshots", None)
        if not isinstance(snapshots, dict):
            snapshots = {}
            self._screenshot_snapshots = snapshots
        for key in [key for key, row in snapshots.items() if row["windowHandle"] == int(window["windowHandle"])]:
            del snapshots[key]
        coordinates = screenshot_coordinates(bounds["width"], bounds["height"])
        snapshots[screenshot_id] = {
            "capturedAt": time.monotonic(),
            "applicationId": window.get("applicationId"),
            "windowHandle": int(window.get("windowHandle") or 0),
            "processId": int(window.get("processId") or 0),
            "processPath": str(window.get("processPath") or ""),
            "rect": dict(window.get("rect") or {}),
            "captureRect": {**bounds, "visionWidth": coordinates["visionWidth"], "visionHeight": coordinates["visionHeight"]},
            "artifactPath": str(artifact_path) if artifact_path else "",
        }
        if len(snapshots) > 20:
            oldest = min(snapshots, key=lambda key: float(snapshots[key].get("capturedAt") or 0))
            snapshots.pop(oldest, None)
        return coordinates

    def _pixel_observation(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        screenshot_id = str(params.get("screenshotId") or "").strip()
        if not screenshot_id or (not params.get("windowHandle") and not params.get("hwnd")):
            raise DesktopExecutorError("Coordinate input requires windowHandle and screenshotId from the same window_state observation.")
        snapshot = getattr(self, "_screenshot_snapshots", {}).get(screenshot_id)
        if not isinstance(snapshot, dict) or time.monotonic() - float(snapshot.get("capturedAt") or 0) > 120:
            raise DesktopExecutorError("The screenshot id is missing or stale; refresh window_state before using its coordinates.")
        window = self._resolve_input_window(params)
        if (
            snapshot.get("applicationId") != window.get("applicationId")
            or int(snapshot.get("windowHandle") or 0) != int(window.get("windowHandle") or 0)
            or int(snapshot.get("processId") or 0) != int(window.get("processId") or 0)
            or str(snapshot.get("processPath") or "").casefold() != str(window.get("processPath") or "").casefold()
        ):
            raise DesktopExecutorError("The screenshot id belongs to a different window or process.")
        observed_rect = snapshot.get("rect") if isinstance(snapshot.get("rect"), dict) else {}
        current_rect = window.get("rect") if isinstance(window.get("rect"), dict) else {}
        if any(int(observed_rect.get(key) or 0) != int(current_rect.get(key) or 0) for key in ("left", "top", "width", "height")):
            raise DesktopExecutorError("The target window moved or resized after the screenshot; refresh window_state.")
        return window, dict(snapshot["captureRect"])

    def _capture_bounds(self, hwnd: int, bounds: dict[str, int], width: int, height: int) -> dict[str, int] | None:
        visible = _RECT()
        if self.dwmapi.DwmGetWindowAttribute(
            hwnd, self.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(visible), ctypes.sizeof(visible),
        ) == 0 and (visible.right - visible.left, visible.bottom - visible.top) == (width, height):
            return {"left": int(visible.left), "top": int(visible.top), "width": width, "height": height}
        if (bounds["width"], bounds["height"]) == (width, height):
            return {**bounds, "width": width, "height": height}
        return None

    def _screenshot(self, params: dict[str, Any], action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        """Capture only while the broker-owned approval lease is held.

        The lease is intentionally a context manager rather than a boolean
        callback.  The broker can therefore serialize the pending-confirmation
        check with the complete capture, including artifact creation, instead
        of leaving a check-then-capture race between worker threads.
        """
        guard = action.get("_captureGuard")
        if guard is None:
            lease = nullcontext()
        else:
            if not callable(guard):
                raise DesktopExecutorError("Screenshot capture approval guard is invalid.")
            lease = guard()
            if lease is None or lease is False:
                raise DesktopExecutorError("Screenshot capture is blocked while user confirmation is pending.")
            if not hasattr(lease, "__enter__") or not hasattr(lease, "__exit__"):
                raise DesktopExecutorError("Screenshot capture approval guard must return a context manager.")
        with lease:
            try:
                return self._capture_screenshot(params, action, cancel_check)
            except OSError as exc:
                raise DesktopExecutorError(f"Windows screenshot capture could not access its helper or artifact: {exc.strerror or exc}") from exc

    def _capture_screenshot(self, params: dict[str, Any], action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        hwnd = 0
        restored = False
        window: dict[str, Any] | None = None
        if any(params.get(key) not in (None, "") for key in ("windowHandle", "hwnd", "titleContains", "windowTitle")):
            window = self._resolve_read_window(params)
            if window.get("minimized"):
                if not self._is_bound_unity_window(window, params):
                    raise DesktopExecutorError("The target window is minimized; restore it with focus_window before taking a screenshot.")
                window = self._restore_unity_capture_target(window, params, cancel_check)
                restored = True
            hwnd = int(window["windowHandle"])
            rect = window["rect"]
            left, top, width, height = rect["left"], rect["top"], rect["width"], rect["height"]
        elif isinstance(params.get("region"), dict):
            region = params["region"]
            left = int(region.get("left") or region.get("x") or 0)
            top = int(region.get("top") or region.get("y") or 0)
            width = int(region.get("width") or 0)
            height = int(region.get("height") or 0)
        else:
            screen = self._virtual_screen_rect()
            left, top, width, height = screen["left"], screen["top"], screen["width"], screen["height"]
        action_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(action.get("actionId") or "desktop")).strip("_") or "desktop"
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        metadata = None
        click_bounds = None
        if hwnd:
            filename = f"{timestamp}_{action_id}.png"
            path = self.capture_dir / filename
            try:
                metadata = self.capture.capture_window(hwnd, path)
            except DesktopCaptureError as exc:
                if (
                    not params.get("allowLegacyCapture")
                    and not window.get("ownerWindowHandle")
                    and window.get("className") not in self.NATIVE_DROPDOWN_CLASSES
                ):
                    raise DesktopExecutorError(str(exc)) from exc
        if metadata is not None:
            captured_at = metadata["capturedAt"]
            capture_backend = str(metadata.get("captureBackend") or "windows_graphics_capture")
            occlusion_safe = bool(metadata.get("occlusionSafe"))
            width = int(metadata.get("width") or width)
            height = int(metadata.get("height") or height)
            sample_color_count = int(metadata.get("sampleColorCount") or 0)
            frame_warning = str(metadata.get("frameWarning") or "")
            image_format = str(metadata.get("format") or path.suffix.lstrip("."))
            click_bounds = self._capture_bounds(hwnd, rect, width, height)
        else:
            captured_at = datetime.now(timezone.utc).isoformat()
            bitmap = self._capture_bitmap(left, top, width, height, hwnd=hwnd)
            filename = f"{timestamp}_{action_id}.bmp"
            path = self.capture_dir / filename
            path.write_bytes(bitmap)
            pixels = bitmap[54:]
            stride = max(4, (len(pixels) // 4096 // 4) * 4)
            sampled_colors = {
                pixels[index : index + 3]
                for index in range(0, len(pixels) - 3, stride)
            }
            sample_color_count = len(sampled_colors)
            frame_warning = "uniform_frame" if sample_color_count <= 1 else ""
            image_format = "bmp"
            capture_backend = "print_window_compatibility" if hwnd else "gdi_virtual_desktop"
            occlusion_safe = False
            if hwnd:
                click_bounds = rect
                frame_warning = frame_warning or "legacy_capture_requested"
        if hwnd:
            if click_bounds is None:
                frame_warning = "capture_geometry_unverified"
            else:
                left, top = click_bounds["left"], click_bounds["top"]
                if frame_warning == "uniform_frame":
                    click_bounds = None
        try:
            self._raise_if_cancelled(cancel_check)
        except DesktopActionCancelled:
            path.unlink(missing_ok=True)
            raise
        self._prune_capture_dir(keep_path=path)
        screenshot_id = filename
        if window is not None and click_bounds is not None:
            coordinates = self._cache_screenshot_state(screenshot_id, window, click_bounds, artifact_path=path)
        else:
            coordinates = screenshot_coordinates(width, height)
        return {
            "operation": "screenshot",
            "format": image_format,
            "capturedAt": captured_at,
            "artifactPath": str(path),
            "artifactRelativePath": f"desktop-captures/{filename}",
            "id": screenshot_id,
            "left": left,
            "top": top,
            **coordinates,
            "windowHandle": hwnd or None,
            **({"windowRestored": True} if restored else {}),
            "sampleColorCount": sample_color_count,
            "frameWarning": frame_warning,
            "inputReady": click_bounds is not None,
            "captureBackend": capture_backend,
            "occlusionSafe": occlusion_safe,
            "summary": (
                f"vision={coordinates['visionWidth']}x{coordinates['visionHeight']} px (default), "
                f"native={width}x{height} px, origin top left."
            ),
        }

    def _restore_unity_capture_target(
        self, window: dict[str, Any], params: dict[str, Any], cancel_check: CancelCheck,
    ) -> dict[str, Any]:
        self._require_interactive_desktop()
        self._raise_if_cancelled(cancel_check)
        hwnd = window["windowHandle"]
        if not self.user32.ShowWindowAsync(hwnd, self.SW_SHOWNOACTIVATE):
            raise DesktopExecutorError("Windows refused to restore the minimized Unity window.")
        # A successfully queued restore can still complete after cancellation.
        self._mark_mutation_started()
        resolved = {**params, "windowHandle": hwnd, "processId": window["processId"]}
        deadline = time.monotonic() + 2
        ready_bounds = None
        while time.monotonic() < deadline:
            self._raise_if_cancelled(cancel_check)
            updated = self._resolve_read_window(resolved)
            bounds = updated["rect"]
            # IsIconic can clear while the restore is still using the taskbar-sized rectangle.
            if not updated["minimized"] and bounds != window["rect"] and bounds["width"] > 0 and bounds["height"] > 0:
                if ready_bounds == bounds:
                    mutation = _desktop_mutation.get()
                    if mutation is not None:
                        mutation.step_started = False
                    return updated
                ready_bounds = bounds
            else:
                ready_bounds = None
            time.sleep(0.05)
        raise DesktopExecutorError("The Unity window did not become ready for capture after Windows accepted its restore.")

    def _run_ocr_on_artifact(
        self,
        artifact_path: Path,
        *,
        capture_width: int,
        capture_height: int,
        params: dict[str, Any],
        search_key: str,
        cancel_check: CancelCheck,
    ) -> dict[str, Any]:
        region = params.get("region") if isinstance(params.get("region"), dict) else None
        region_space = str(params.get("regionSpace") or params.get("region_space") or "vision")
        search = str(params.get(search_key) or params.get("search") or "")
        language = str(params.get("language") or "")
        upscale_raw = params.get("upscale")
        upscale = int(upscale_raw) if upscale_raw not in (None, "") else None
        offset = max(0, int(params.get("offset") or 0))
        limit = max(1, min(int(params.get("limit") or 120), 500))
        try:
            return self.ocr.recognize(
                artifact_path,
                capture_width=capture_width,
                capture_height=capture_height,
                region=region,
                region_space=region_space,
                search=search,
                language=language,
                upscale=upscale,
                offset=offset,
                limit=limit,
                cancel_check=cancel_check,
            )
        except DesktopOcrCancelled as exc:
            raise DesktopActionCancelled(str(exc)) from exc
        except DesktopOcrError as exc:
            raise DesktopExecutorError(str(exc)) from exc

    def _ocr_screenshot(self, params: dict[str, Any], action: dict[str, Any], cancel_check: CancelCheck) -> dict[str, Any]:
        self._raise_if_cancelled(cancel_check)
        screenshot_id = str(params.get("screenshotId") or "").strip()
        if screenshot_id:
            window, bounds = self._pixel_observation(params)
            snapshot = getattr(self, "_screenshot_snapshots", {}).get(screenshot_id) or {}
            raw_path = str(snapshot.get("artifactPath") or "").strip()
            if not raw_path:
                raise DesktopExecutorError("The observed screenshot has no stored image path for OCR; capture a fresh screenshot.")
            artifact_path = Path(raw_path)
            cap_w = int(bounds["width"])
            cap_h = int(bounds["height"])
        else:
            window = self._resolve_read_window(params)
            resolved = {**params, "windowHandle": int(window["windowHandle"]), "titleContains": ""}
            screenshot = self._screenshot(resolved, action, cancel_check)
            screenshot_id = str(screenshot.get("id") or "")
            raw_path = str(screenshot.get("artifactPath") or "").strip()
            if not raw_path:
                raise DesktopExecutorError("Screenshot capture did not produce an image path for OCR.")
            artifact_path = Path(raw_path)
            cap_w = int(screenshot.get("width") or 0)
            cap_h = int(screenshot.get("height") or 0)

        ocr_result = self._run_ocr_on_artifact(
            artifact_path,
            capture_width=cap_w,
            capture_height=cap_h,
            params=params,
            search_key="ocrSearch",
            cancel_check=cancel_check,
        )
        return {
            "operation": "ocr_screenshot",
            "windowHandle": int(window["windowHandle"]),
            "screenshotId": screenshot_id,
            "width": ocr_result["captureWidth"],
            "height": ocr_result["captureHeight"],
            "visionWidth": ocr_result["visionWidth"],
            "visionHeight": ocr_result["visionHeight"],
            "ocrEngine": ocr_result["ocrEngine"],
            "language": ocr_result["language"],
            "upscale": ocr_result["upscale"],
            "region": ocr_result["region"],
            "total": ocr_result["total"],
            "offset": ocr_result["offset"],
            "limit": ocr_result["limit"],
            "hasMore": ocr_result["hasMore"],
            "truncated": ocr_result["truncated"],
            **({"nextOffset": ocr_result["nextOffset"]} if "nextOffset" in ocr_result else {}),
            "items": ocr_result["items"],
            "summary": f"OCR extracted {len(ocr_result['items'])} of {ocr_result['total']} text anchor(s).",
        }
