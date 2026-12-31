"""Only typed, attributed readbacks can resolve a previous property failure."""
from __future__ import annotations

from contextlib import nullcontext
import json
import math
import unicodedata


def _owner(name, index):
    # The single-property writer selects the nth matching component on a GameObject.
    return f"{name}[{index}]" if name and index else name


def _index(arguments):
    return arguments.get("componentIndex", arguments.get("component_index", 0))


def _bound(arguments, data, target):
    return (data.get("componentIndex", _index(arguments)) == _index(arguments)
            and data.get("globalObjectId", target) == target and data.get("objectId", target) == target)


def _direct(arguments):
    target = arguments.get("globalObjectId") or arguments.get("global_object_id") or arguments.get("objectId")
    if not isinstance(target, str):
        return
    prop = (arguments.get("serializedPropertyPath") or arguments.get("serialized_property_path")
            or arguments.get("propertyPath") or arguments.get("property_path") or arguments.get("property"))
    if isinstance(prop, str):
        values = {prop: arguments.get("value")}
    else:
        values = {row["propertyPath"]: row.get("value") for row in arguments.get("changes") or ()
                  if isinstance(row, dict) and isinstance(row.get("propertyPath"), str)}
    if values:
        typ = arguments.get("componentType") or arguments.get("component_type")
        yield target, arguments.get("operation", "properties"), values, _owner(typ, _index(arguments))


def operations(arguments):
    for step in arguments.get("steps") or ():
        if not isinstance(step, dict) or not isinstance(step.get("args"), dict):
            continue
        args, op = step["args"], step.get("op")
        for row in [args, *(args.get("edits") or ())]:
            if not isinstance(row, dict):
                continue
            target = row.get("target")
            if isinstance(target, dict):
                target = target.get("globalObjectId")
            if not isinstance(target, str):
                continue
            if op == "blend" and isinstance(row.get("name"), str) and "weight" in row:
                yield target, op, {row["name"]: row["weight"]}, None
            elif isinstance(row.get("values"), dict):
                yield target, op, row["values"], args.get("type")
    for member in arguments.get("_authoring", {}).get("members", ()):
        preview = member["preview"]
        for row in preview.get("adjustments", ()):
            target = preview.get("identities", {}).get(row.get("rendererPath"))
            if target and row.get("blendshapeName"):
                yield target, "blend", {row["blendshapeName"]: row.get("targetWeight")}, None
    yield from _direct(arguments)


def observations(arguments, receipt):
    if "fieldObservations" in receipt:
        yield from receipt["fieldObservations"] or ()
        return
    if receipt.get("objectId") and receipt.get("property"):
        yield receipt
        return
    direct = next(_direct(arguments), None)
    if receipt.get("ok") is False:
        # A failed group can contain *successful* earlier members. Never assign
        # the group's error code to those readbacks or guess which field failed.
        details = receipt.get("details") or receipt
        if direct and isinstance(details, dict) and details.get("action") == "set_property":
            target, op, values, _ = direct
            prop = details.get("serializedPropertyPath") or details.get("propertyPath")
            if not prop and len(values) == 1:
                prop = next(iter(values))
            if prop in values and _bound(arguments, details, target):
                yield {"objectId": target, "property": prop, "operation": op, "type": details.get("componentType")}
        return
    data = receipt.get("readback")
    if not isinstance(data, dict):
        return
    members = {m["id"]: m for m in arguments.get("_authoring", {}).get("members", ())}
    for row in data.get("members", ()):
        member = members.get(row.get("id"))
        if not member or row.get("tool") != member.get("tool"):
            continue
        ids = member["preview"].get("identities", {})
        for item in row.get("readback", {}).get("verifiedChanges", ()):
            name = item.get("blendshapeName")
            if item.get("verified") is True and name and item.get("rendererPath") in ids:
                yield {"objectId": ids[item["rendererPath"]], "property": name, "operation": "blend",
                       "readback": {name: item.get("actualWeight")}}
    if not direct:
        return
    target, op, _, _ = direct
    if not _bound(arguments, data, target):
        return
    base = {"objectId": target, "operation": op, "type": data.get("componentType")}
    prop = data.get("serializedPropertyPath") or data.get("propertyPath")
    if prop and "value" in data:
        yield {**base, "property": prop, "readback": {prop: data["value"]}}
    for change in data.get("changes") or ():
        prop = change.get("propertyPath")
        if prop and "after" in change:
            yield {**base, "property": prop, "readback": {prop: change["after"]}}


def _safe_value(value):
    if type(value) in (bool, int, float):
        return math.isfinite(value)
    return isinstance(value, list) and 1 <= len(value) <= 4 and all(
        type(v) in (float, int) and math.isfinite(v) for v in value)


class CausalCache:
    def __init__(self):
        self.rows = {}

    def load(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS corrections (
            project TEXT, target TEXT, op TEXT, prop TEXT, owner TEXT, version TEXT, code TEXT, fix TEXT,
            PRIMARY KEY(project,target,op,prop,owner,code))""")
        self.db = db
        self.rows.clear()
        for project, target, op, prop in db.execute("SELECT DISTINCT project,target,op,prop FROM corrections"):
            self.rows.setdefault((project, target), {})[op, prop] = None

    def _codes(self, project, target, op, prop):
        fields = self.rows.get((project, target))
        key = op, prop
        if fields is None or key not in fields:
            return {}
        if fields[key] is not None:
            return fields[key]
        rows = self.db.execute("""SELECT owner,code,version,fix FROM corrections
            WHERE project=? AND target=? AND op=? AND prop=?""", (project, target, op, prop))
        codes = {(owner, code): (json.loads(version), fix) for owner, code, version, fix in rows}
        # A graph refresh may still roll back. Do not publish its tentative rows.
        if not self.db.in_transaction:
            if codes:
                fields[key] = codes
            else:
                del fields[key]
        return codes

    def expire(self, db, project, target, dependency):
        fields = self.rows.get((project, target))
        if fields is None:
            return
        with nullcontext() if db.in_transaction else db:
            changed = db.execute("""DELETE FROM corrections WHERE project=? AND target=?
                AND json_extract(version, '$[1]') IS NOT ?""", (project, target, dependency)).rowcount
        if changed:
            self.rows[project, target] = dict.fromkeys(fields)

    def record(self, db, project, tool, arguments, receipt, field, version):
        target, prop = field.get("objectId"), field.get("property")
        if not (isinstance(target, str) and target.startswith("GlobalObjectId_V1-")
                and isinstance(prop, str) and 0 < len(prop) <= 128
                and not any(unicodedata.category(char) == "Cc" for char in prop)):
            return
        matches = {(op, typ) for ref, op, values, typ in operations(arguments)
                   if ref == target and prop in values and field.get("operation", op) == op}
        if len(matches) != 1:
            return
        op, typ = matches.pop()
        if not isinstance(op, str) or not op.isidentifier():
            return
        owner = _owner(field.get("type"), _index(arguments)) or typ or version[0]
        if not isinstance(owner, str) or (typ and typ not in (owner, owner.rsplit(".", 1)[-1])):
            return
        key = project, target, op, prop
        code = receipt.get("errorCode") or receipt.get("code")
        if receipt.get("ok") is False and isinstance(code, str) and code.isidentifier() and len(code) <= 96:
            with nullcontext() if db.in_transaction else db:
                db.execute("INSERT OR REPLACE INTO corrections VALUES (?,?,?,?,?,?,?,NULL)",
                           (*key, owner, json.dumps(version), code))
        elif (receipt.get("ok") is True and receipt.get("verified") is True
              and receipt.get("readbackVerified") is True and receipt.get("committed") is True):
            if (op, prop) not in self.rows.get((project, target), {}):
                return
            readback = field.get("readback")
            if not isinstance(readback, dict) or readback.get(prop) is None:
                return
            match = " WHERE project=? AND target=? AND op=? AND prop=? AND owner IN (?,?) AND version=?"
            params = (*key, owner, typ, json.dumps(version))
            with nullcontext() if db.in_transaction else db:
                if _safe_value(readback[prop]):
                    fix = json.dumps({"operation": op, "type": field.get("type") or owner, "property": prop,
                                      "value": readback[prop]}, separators=(",", ":"))
                    db.execute("UPDATE corrections SET fix=?" + match, (fix, *params))
                else:
                    # Verified text and object payloads settle failures without archiving their contents.
                    db.execute("DELETE FROM corrections" + match, params)
        else:
            return
        self.rows.setdefault((project, target), {})[op, prop] = None

    def lookup(self, project, tool, target, version, op, typ, values):
        result = []
        for prop in values:
            for (owner, code), (saved, fix) in self._codes(project, target, op, prop).items():
                if saved != version or typ and typ not in (owner, owner.rsplit(".", 1)[-1]):
                    continue
                fact = {"errorCode": code, "property": prop}
                if not fix:
                    fact["unresolved"] = True
                elif op == "blend":
                    fact.update(operation=op, historicalReadbackVerified=True)
                else:
                    fact["verifiedFix"] = json.loads(fix)
                result.append(fact)
        return result

    def clear(self, db, project):
        db.execute("DELETE FROM corrections WHERE project=?", (project,))
        for key, fields in self.rows.items():
            if key[0] == project:
                self.rows[key] = dict.fromkeys(fields)
