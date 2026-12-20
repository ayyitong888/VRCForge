"""Account for confirmed Play entries and outstanding requests across a delegated session."""
import re
from dataclasses import dataclass

from backend.common.values import ensure_dict


def play_limit(text):
    play = r"(?:播放模式|播放测试|本地播放|\bplay\b(?:\s*mode)?|gesture manager)"
    count = r"(?:最多|至多|不超过|上限为?|限|at most)\s*(\d{1,6})\s*(?:次|轮|rounds?|times?)"
    match = re.search(play + r"[ \t，,]*(?:做|进行|测试|允许|可进入|进入)?\s*" + count
                      + r"(?=\s*(?:[，,。！？、；;.]|$|测试|本地测试|播放))", text, re.I)
    if not match:
        match = re.search(count + r"\s*(?:进入|本地)?\s*" + play, text, re.I)
    return int(match[1]) if match else None


def entering(tool, args):
    return tool == "vrcforge_gesture_manager_enter_play_mode" or (
        tool == "vrcforge_set_play_mode" and args.get("isPlaying", args.get("is_playing")) is True)


def confirmed_entry(payload):
    result = ensure_dict(payload.get("result"))
    state = ensure_dict(result.get("readback")).get("isPlayMode", result.get("isPlayMode"))
    return state is True and result.get("ok") is not False and result.get("readbackVerified") is True


@dataclass
class PlayRounds:
    sessions: object
    owner: str
    project: str

    def decision(self, text, source, question=""):
        if re.search(r"不允许|不同意|不要|禁止|拒绝|不可以|不进入|不批准|\b(?:no|deny|do not)\b", text, re.I):
            return
        limit = play_limit(text)
        if limit is None and question and re.match(r"^(允许|同意|可以|确认|是$|yes\b|approve\b)", text.strip(), re.I):
            limit = play_limit(question)
        if limit is not None:
            self.sessions.play_rounds(self.owner, self.project, source=source, limit=limit)

    def reserve(self, token):
        facts = self.sessions.play_rounds(self.owner, self.project, reserve=token)
        if not facts.get("blocked"):
            return None
        summary = f"Shared Play limit reached: {facts['used']} confirmed, {facts['pending']} outstanding, limit {facts['limit']}."
        result = dict(ok=False, code="play_limit_reached", summary=summary, mutationStarted=False,
                      toolRoutingStarted=False, playRounds=facts)
        return dict(status="not_executed", result=result, outcome=dict(result, status="not_executed"))

    def finish(self, token, payload):
        outcome = ensure_dict(payload.get("outcome"))
        status = outcome.get("status") or payload.get("status")
        success = confirmed_entry(payload)
        released = status in {"not_executed", "denied", "rejected"} or (
            status in {"failed", "cancelled"} and (outcome.get("mutationStarted") is False
            or ensure_dict(payload.get("result")).get("mutationStarted") is False))
        facts = self.sessions.play_rounds(self.owner, self.project, finish=token,
                                         success=success, release=released)
        if facts["limit"] is not None and isinstance(payload.get("result"), dict):
            payload["result"]["playRounds"] = facts


def update(state, *, source="", limit=None, reserve="", finish="", success=False, release=False):
    if source and state.get("source") != source:
        state.update(source=source, limit=limit, used=0, pending=[])
    pending = state.setdefault("pending", [])
    used = state.get("used", 0)
    maximum = state.get("limit")
    blocked = False
    if reserve and maximum is not None:
        if used + len(pending) >= maximum:
            blocked = True
        else:
            pending.append(reserve)
    if finish and finish in pending and (success or release):
        pending.remove(finish)
        if success:
            used += 1
            state["used"] = used
    return dict(used=used, pending=len(pending), limit=maximum, blocked=blocked)


def owner_session(session, child, task_id, get_task):
    if child and get_task and task_id:
        task = ensure_dict(get_task(task_id).get("task"))
        if task.get("childSessionId") == session and task.get("parentSessionId"):
            return task["parentSessionId"]
    return session
