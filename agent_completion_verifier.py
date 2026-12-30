from __future__ import annotations

from collections.abc import Callable, Mapping
import time
from typing import Any


CONSOLE_VERIFICATION_PROFILES = frozenset(
    {
        "persisted_scene_write_console",
        "unity_asset_write_console",
        "unity_refresh_console",
    }
)


class AgentCompletionVerificationError(RuntimeError):
    pass


class UnityConsoleCompletionVerifier:
    """Best-effort post-write Console error reader without SHA-256 gates."""

    def __init__(
        self,
        read_diagnostics: Callable[[dict[str, Any]], Mapping[str, Any]],
        *,
        timeout_seconds: float = 20.0,
        poll_seconds: float = 0.25,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._read_diagnostics = read_diagnostics
        self._timeout_seconds = max(0.1, float(timeout_seconds))
        self._poll_seconds = max(0.01, float(poll_seconds))
        self._monotonic = monotonic
        self._sleep = sleep

    def capture_baseline(self, profile: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if profile not in CONSOLE_VERIFICATION_PROFILES:
            raise AgentCompletionVerificationError(
                f"Unsupported completion verification profile: {profile}"
            )
        # Pre-write Console diagnostic pulls and double SHA-256 baselines are
        # removed; target validity comes from execution readback itself.
        return {
            "schema": "vrcforge.unity_console_baseline.v1",
            "profile": profile,
        }

    def finalize(
        self,
        profile: str,
        arguments: Mapping[str, Any],
        baseline: Mapping[str, Any],
        raw_result: Any,
    ) -> dict[str, Any]:
        del baseline
        result = dict(raw_result) if isinstance(raw_result, Mapping) else {"result": raw_result}
        deadline = self._monotonic() + self._timeout_seconds
        while True:
            remaining = max(0.1, deadline - self._monotonic())
            snapshot = self._read_snapshot(arguments, timeout_seconds=remaining)
            if not snapshot["readable"] or not snapshot["isCompiling"]:
                break
            sleep_seconds = min(self._poll_seconds, max(0.0, deadline - self._monotonic()))
            if sleep_seconds <= 0:
                break
            self._sleep(sleep_seconds)

        errors = snapshot["diagnostics"][:20]
        status = "passed"
        if not snapshot["readable"]:
            status, summary = "unreadable", "Unity Console diagnostics could not be read after the write."
        elif snapshot["isCompiling"]:
            status, summary = "compiling", "Unity is still compiling. Final diagnostics are unavailable."
        elif snapshot["incomplete"]:
            status, summary = "incomplete", "Only partial Unity Console diagnostics were available after the write."
        elif errors:
            summary = f"Unity Console reported {len(errors)} error(s) for model reference."
        else:
            summary = "No Console errors reported after write."
        result["consoleErrors"] = errors
        # Reference-only metadata: Console diagnostics do not fail the write.
        result["consoleVerification"] = {
            "schema": "vrcforge.unity_console_verification.v1",
            "profile": profile,
            "status": status,
            "code": "" if status == "passed" else "unity_console_" + status,
            "summary": summary,
            "readable": snapshot["readable"],
            "isCompiling": snapshot["isCompiling"],
            **({"readFailure": snapshot["readFailure"]} if snapshot["readFailure"] else {}),
            "observedErrorCount": len(snapshot["diagnostics"]),
            "observedErrors": errors,
        }
        return result

    def _read_snapshot(
        self,
        arguments: Mapping[str, Any],
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "maxErrors": 200,
            "includeConsoleFallback": True,
            "_completionVerifierTimeoutSeconds": max(1, int(timeout_seconds)),
        }
        project_path = str(
            arguments.get("projectPath")
            or arguments.get("projectRoot")
            or arguments.get("project_path")
            or ""
        ).strip()
        if project_path:
            params["projectPath"] = project_path
        try:
            raw = self._read_diagnostics(params)
        except Exception as exc:
            return _unreadable_snapshot(_bounded_failure("read_exception", exc))
        payload = _find_diagnostics_payload(raw)
        if payload is None:
            return _unreadable_snapshot({
                "kind": "missing_payload",
                "message": "Diagnostics response did not contain a recognizable payload.",
            })
        try:
            diagnostics = _normalize_diagnostics(payload)
        except (TypeError, ValueError, OverflowError) as exc:
            return _unreadable_snapshot(_bounded_failure("normalization_failure", exc))
        return {
            "readable": payload.get("ok") is True and type(payload.get("isCompiling")) is bool,
            "isCompiling": payload.get("isCompiling"),
            "incomplete": (payload.get("captureComplete") is False or payload.get("truncated") is True
                           or not isinstance(payload.get("errors"), list)),
            "source": str(payload.get("source") or "")[:80],
            "diagnostics": diagnostics,
            "readFailure": None,
        }


def _find_diagnostics_payload(value: Any) -> Mapping[str, Any] | None:
    current = value
    for _ in range(6):
        if not isinstance(current, Mapping):
            return None
        if "isCompiling" in current and ("errors" in current or "warnings" in current):
            return current
        next_value = None
        for key in ("result", "data", "payload", "structuredContent"):
            candidate = current.get(key)
            if isinstance(candidate, Mapping):
                next_value = candidate
                break
        if next_value is None:
            return None
        current = next_value
    return None


def _normalize_diagnostics(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    raw_errors = payload.get("errors")
    if not isinstance(raw_errors, list):
        return values
    for item in raw_errors[:200]:
        if not isinstance(item, Mapping):
            continue
        values.append({
            "severity": "error",
            "assembly": str(item.get("assembly") or "")[:240],
            "file": str(item.get("file") or "")[:500],
            "line": int(item.get("line") or 0),
            "column": int(item.get("column") or 0),
            "message": str(item.get("message") or "")[:1000],
        })
    return values


def _bounded_failure(kind: str, error: BaseException) -> dict[str, str]:
    message = str(error).strip().replace("\r", " ").replace("\n", " ")[:240]
    return {
        "kind": kind[:64],
        "exceptionType": type(error).__name__[:80],
        "message": message or "Diagnostics operation failed.",
    }


def _unreadable_snapshot(failure: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "readable": False,
        "isCompiling": None,
        "source": "",
        "diagnostics": [],
        "readFailure": dict(failure) if failure else None,
    }
