"""Read a supervised observation after its writer has released the project lock."""
from time import monotonic

from backend.common.values import ensure_dict


def await_results(initial, read, wait, *, timeout, poll, follow_details=False):
    """Wait for every sampling task. Clip metadata pages are opt-in."""
    start = ensure_dict(initial)
    if start.get("status") != "pending" or not start.get("nextAction"):
        return
    deadline = monotonic() + timeout
    first = start["nextAction"]
    origin = first["arguments"]
    jobs = [task.get("jobId") for task in start.get("taskReceipts") or [start]]
    if (jobs[0] != start["jobId"] or origin.get("jobId") != start["jobId"]
            or origin.get("avatarPath") != start["avatarPath"]):
        return
    identity = {key: start[key] for key in ("schema", "avatarPath", "coreIdentity", "avatarInstanceId",
                "animatorInstanceId", "managerPath", "scenePath", "observationRunId") if key in start}
    pending = [(first, 0, 0)]
    complete = True
    while pending:
        route, index, page = pending.pop(0)
        if not wait(0):
            return
        remaining = deadline - monotonic()
        if remaining <= 0:
            return

        def matches(payload):
            result = ensure_dict(payload.get("result"))
            return result.get("jobId") == jobs[index] and all(result.get(k) == v for k, v in identity.items())

        payload, expired = poll(
            lambda: read(route), wait, timeout=remaining, interval=.25,
            is_pending=lambda item: matches(item) and item["result"].get("status") == "pending"
            and (item.get("outcome") or {}).get("status") not in {"needs_user_action", "awaiting_approval"},
        )
        result = ensure_dict(payload.get("result"))
        outcome = (payload.get("outcome") or {}).get("status")
        if outcome in {"needs_user_action", "awaiting_approval"}:
            state = outcome
        elif (pending and result.get("ok") is False and not result.get("jobId")
              and not result.get("status") and payload.get("status") != "blocked"):
            # This reader has no job to return. Only other, already supplied cursors remain usable.
            complete = False
            state = "reading"
        elif not matches(payload):
            # Never associate an unrelated job (or its images) with this start.
            if result.get("schema") == start.get("schema") and result.get("jobId"):
                payload = {"status": "failed", "result": {"ok": False, "jobId": jobs[index],
                           "error": "Observation target or job changed during readback."},
                           "outcome": {"status": "failed", "summary": "Observation identity changed."}}
            state = "unavailable"
        elif result.get("status") == "pending":
            state = "pending" if expired else "cancelled"
        elif result.get("ok") is False or result.get("status") in {"partial", "failed", "interrupted", "cancelled"}:
            state = "failed"
        elif (result.get("status") != "completed" or result.get("verified") is not True
              or ensure_dict(result.get("readback")).get("jobId") != jobs[index]
              or result.get("taskIndex", index) != index or result.get("taskCount", len(jobs)) != len(jobs)
              or start.get("taskCount", len(jobs)) != len(jobs) or len(set(jobs)) != len(jobs)):
            state = "incomplete"
        else:
            # A verified but undersampled job can still point to other requested evidence.
            complete &= result.get("coverageComplete") is not False and not result.get("undersampled")
            if not page and index + 1 < len(jobs):
                pending.insert(0, (result.get("nextTaskRequest"), index + 1, 0))
            if follow_details and (result.get("hasMore") or result.get("detailTruncated") or result.get("truncated")):
                pending.append((result.get("nextRequest"), index, page + 1))
            state = "reading"
        if state == "reading":
            while pending:
                following, next_index, next_page = pending[0]
                following = ensure_dict(following)
                cursor = ensure_dict(following.get("arguments"))
                if (not following or following.get("tool") != first["tool"]
                        or cursor.get("jobId") != jobs[next_index] or cursor.get("detailPage", 0) != next_page
                        or any(cursor.get(k) != origin.get(k) for k in ("projectPath", "avatarPath", "executionTarget"))):
                    complete = False
                    pending.pop(0)
                    continue
                if not wait(0):
                    state = "cancelled"
                elif monotonic() >= deadline:
                    state = "pending"
                break
            else:
                state = "completed" if complete else "incomplete"
        yield route, payload, state
        if state != "reading":
            return
