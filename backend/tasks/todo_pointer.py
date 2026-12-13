"""Derive wardrobe re-checks from the active TODO's current Avatar."""

from collections.abc import Mapping
from typing import Any

from backend.common.values import ensure_dict
from backend.tools.avatar_arguments import AVATAR_PATH, avatar_path_argument


WARDROBE_POINTER_ID = "wardrobe:scan"
WARDROBE_SCAN_TOOL = "vrcforge_scan_wardrobe"


def todo_refers_to_avatar(item: Mapping[str, Any], avatar: str) -> bool:
    if not avatar:
        return False
    refs = ensure_dict(item.get("investigation")).get("targetRefs") or ()
    return any(ref == avatar or ref.startswith(avatar + "/") for ref in refs if isinstance(ref, str))


def todo_avatar_path(item: Mapping[str, Any]) -> str:
    investigation = ensure_dict(item.get("investigation"))
    if selected := avatar_path_argument(investigation):
        return selected
    call = ensure_dict(item.get("pointerReadCall"))
    if call.get("tool") == WARDROBE_SCAN_TOOL and (target := avatar_path_argument(ensure_dict(call.get("arguments")))):
        return target
    checks = [check for check in item.get("harnessChecks") or () if check.get("origin") == "harness"]
    candidates = {check["avatarPath"] for check in checks if check.get("avatarPath")}
    matched = {avatar for avatar in candidates if todo_refers_to_avatar(item, avatar)}
    if matched:
        # A renderer reference can sit below more than one known Avatar root.
        leaves = {path for path in matched if not any(other.startswith(path + "/") for other in matched)}
        return next(iter(leaves)) if len(leaves) == 1 else ""
    return next((check["avatarPath"] for check in reversed(checks)
                 if check["requiredEvidenceKind"] == "wardrobe_roundtrip_readback" and check.get("avatarPath")), "")


def todo_pointer_read_call(item: Mapping[str, Any]) -> dict[str, Any] | None:
    if item.get("pointerId") == WARDROBE_POINTER_ID:
        avatar = todo_avatar_path(item)
        return {"tool": WARDROBE_SCAN_TOOL, "arguments": {AVATAR_PATH: avatar}} if avatar else None
    return item.get("pointerReadCall")


def pointer_stale(item: Mapping[str, Any], compaction_epoch: int) -> bool:
    read_epoch = item.get("readEpoch", -1)
    return bool(item.get("pointerId")) and (type(read_epoch) is not int or read_epoch < compaction_epoch)


def invalidate_changed_wardrobe_read(entry: dict[str, Any], previous: Mapping[str, Any]) -> None:
    if entry.get("pointerId") == WARDROBE_POINTER_ID:
        call = todo_pointer_read_call({**previous, **entry})
        if call != todo_pointer_read_call(previous):
            entry.update(pointerReadCall=call, readEpoch=-1)


def discard_legacy_wardrobe_pointer(item: dict[str, Any]) -> None:
    if item.get("pointerId") == WARDROBE_POINTER_ID:
        call = item.get("pointerReadCall")
        if call and call != todo_pointer_read_call(item):
            item.pop("pointerReadCall")
            item["readEpoch"] = -1


def retain_wardrobe_avatar(investigation: dict[str, Any] | None, previous: Mapping[str, Any]):
    target = avatar_path_argument(ensure_dict(previous.get("investigation")))
    if investigation and target and not avatar_path_argument(investigation) and (
        "targetRefs" not in investigation or todo_refers_to_avatar({"investigation": investigation}, target)
    ):
        investigation[AVATAR_PATH] = target
    return investigation


def read_pointer_update(item: Mapping[str, Any], epoch, consumed, observed_avatar: str) -> dict[str, Any]:
    update = {}
    wardrobe = item["pointerId"] == WARDROBE_POINTER_ID
    target = todo_avatar_path(item) if wardrobe else ""
    if (target and observed_avatar != target and not avatar_path_argument(ensure_dict(item.get("investigation")))
            and not todo_refers_to_avatar(item, target) and todo_refers_to_avatar(item, observed_avatar)):
        update["investigation"] = {**item["investigation"], AVATAR_PATH: observed_avatar}
    if not (call := todo_pointer_read_call({**item, **update})) or not consumed(call):
        return {}
    current = epoch()
    if not update and not pointer_stale(item, current):
        return {}
    if wardrobe and update:
        update["pointerReadCall"] = call
    return {**update, "readEpoch": current}
