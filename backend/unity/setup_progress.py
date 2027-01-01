"""Preserve committed setup steps across synchronous and deferred job reads."""

from typing import Any


def _carry_setup_progress(result: dict[str, Any], progress: dict[str, Any]) -> None:
    steps = progress.get("steps") or []
    written = any(isinstance(step, dict) and isinstance(step.get("result"), dict)
                  and (step["result"].get("committed") is True or step["result"].get("changed") is True)
                  for step in steps)
    for field in ("steps", "mutationStarted", "committed"):
        if field in progress:
            result.setdefault(field, progress[field])
    if written or progress.get("committed") is True:
        result.update(committed=True, commitState="partial", checkpointRecoveryRequired=True)
    elif progress.get("mutationStarted") is True:
        result.setdefault("committed", None)
        result.update(commitState="unknown", checkpointRecoveryRequired=True)


def normalize_setup_outfit_terminal_payload(payload: dict[str, Any]) -> dict[str, Any]:
    status = str(payload.get("status") or "").lower()
    if status in {"error", "timeout", "unavailable"}:
        payload["ok"] = False
        _carry_setup_progress(payload, payload)
    elif status in {"completed", ""}:
        payload.setdefault("ok", True)
    return payload


def preserve_setup_outfit_terminal_authority(
    previous: dict[str, Any], terminal: dict[str, Any]
) -> dict[str, Any]:
    result = dict(terminal)
    status = str(result.get("status") or "").lower()
    if status == "completed":
        complete_receipt = (
            result.get("committed") is True
            and result.get("commitState") == "complete"
            and result.get("checkpointRecoveryRequired") is False
            and bool(str(result.get("outfitGlobalObjectId") or "").strip())
        )
        if complete_receipt:
            return result
        result["ok"] = False
        result["status"] = "error"
        result["error"] = (
            "Setup Outfit completed without its exact committed readback receipt."
        )
        status = "error"
    if status not in {"error", "timeout", "unavailable"}:
        return result
    for field in ("avatarPath", "outfitPath", "outfitGlobalObjectId"):
        if not result.get(field) and previous.get(field):
            result[field] = previous[field]
    _carry_setup_progress(result, previous)
    return result


def is_setup_outfit_job_pending(payload: dict[str, Any]) -> bool:
    status = str(payload.get("status") or "").lower()
    return bool(payload.get("jobId") or payload.get("job_id")) and (
        payload.get("pending") is True or status in {"pending", "running"}
    )


def setup_outfit_timeout_payload(
    job_id: str,
    last_payload: dict[str, Any],
    last_error: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "pending": is_setup_outfit_job_pending(last_payload),
        "status": "timeout",
        "jobId": job_id,
        "lastStatus": last_payload.get("status"),
        "error": f"Setup Outfit job {job_id} did not finish before the poll timeout.",
        "lastPayload": last_payload,
    }
    if last_error:
        result["lastPollError"] = last_error
    for field in (
        "avatarPath",
        "outfitPath",
        "outfitGlobalObjectId",
        "mutationStarted",
    ):
        if field in last_payload:
            result[field] = last_payload[field]
    _carry_setup_progress(result, last_payload)
    return result
