"""Bounded Unity package state shared by write receipts and model pages."""
from collections.abc import Mapping


def _select(view, *fields):
    return {key: view[key] for key in fields if key in view
            and (view[key] is None or isinstance(view[key], (int, bool))
                 or isinstance(view[key], str) and len(view[key]) <= 256)}


def readiness_facts(source):
    """Keep file, Editor, instance and Play observations independent. Missing means unobserved."""
    keys = ("unityRefreshRequired", "packageDetected", "managerCount", "isPlayMode")
    facts = dict.fromkeys(keys)
    for key in (*keys, "sceneManagerCount", "targetSatisfied"):
        if type(source.get(key)) in (int, bool):
            facts[key] = source[key]
    return facts


def package_state(sources):
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        if source.get("schema") == "vrcforge.vpm_package_install.v1":
            # A sealed manifest readback cannot attest to the live Editor's registry.
            return {**readiness_facts(source),
                    "packageRegistered": None, "isCompiling": None, "domainReloadObserved": None,
                    **_select(source, "packageId", "packageVersion", "committed", "commitState")}
        refresh = source.get("assetDatabaseRefresh") or source
        if not isinstance(refresh, Mapping) or refresh.get("tool") != "vrc_refresh_asset_database":
            continue
        after = refresh.get("after")
        after = after if isinstance(after, Mapping) else {}
        compile_state = after.get("compile")
        compile_state = compile_state if isinstance(compile_state, Mapping) else {}
        resolution = refresh.get("packageResolve") or after.get("packageResolve")
        state = {"refreshJobId": refresh.get("job_id"), "refreshStatus": refresh.get("status"),
                 "isCompiling": compile_state.get("isCompiling", after.get("is_compiling")),
                 "isUpdating": compile_state.get("isUpdating", after.get("is_updating")),
                 "domainReloadObserved": refresh.get("domainReloadObserved"),
                 **_select(refresh, "completionKnown", "readbackState")}
        if isinstance(resolution, Mapping):
            state["packageResolve"] = _select(resolution, "requested", "completed", "status",
                "expectedCount", "registeredCount", "nativeRequestCompletionKnown", "verificationBasis")
        jobs = source.get("completedImportJobIds")
        if isinstance(jobs, list) and len(jobs) == 1 and isinstance(jobs[0], str):
            state["completedImportJobIds"] = jobs
        return state


def pending_refresh(last, label, job_id, observation_error, stopped, next_action):
    """The observer can stop independently of the submitted Editor job."""
    if stopped:
        observation_error = {"code": "wait_cancelled", "message": "The user stopped waiting.", "retryable": False}
    observation_error = observation_error or {
        "code": "async_job_poll_timeout",
        "message": "The bounded status wait expired before a terminal reply was observed.",
        "retryable": True,
    }
    return {
        **last,
        "ok": False,
        "status": "pending",
        "pending": True,
        **({"waitStatus": "cancelled"} if stopped else {}),
        "lastKnownStatus": str(last.get("status") or ""),
        "operationStatus": "pending",
        "completionKnown": False,
        "readbackState": "unknown",
        "mutationStarted": True if last.get("mutationStarted") is True else None,
        "committed": True if last.get("committed") is True else None,
        "commitState": str(last.get("commitState") or "full") if last.get("committed") is True else "unknown",
        "commitStateKnown": last.get("committed") is True,
        "safeToRetry": False,
        "retryable": False,
        "error": {
            **observation_error,
            "message": f"The {label} job {job_id} was already submitted; its final result is not known. "
                + observation_error["message"],
        },
        "nextAction": next_action,
    }
