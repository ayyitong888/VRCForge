"""Correlate typed readbacks by project, operation, identity and property, never by prose."""
from __future__ import annotations

import json
import math
import sqlite3
import unicodedata


def _operations(arguments, target):
    steps = arguments.get("steps")
    for step in steps if isinstance(steps, list) else ():
        if not isinstance(step, dict) or not isinstance(step.get("args"), dict):
            continue
        args = step["args"]
        edits = args.get("edits")
        for row in [args, *edits] if isinstance(edits, list) else [args]:
            if not isinstance(row, dict):
                continue
            ref = row.get("target")
            if isinstance(ref, dict):
                ref = ref.get("globalObjectId")
            if ref != target:
                continue
            if step.get("op") == "blend" and isinstance(row.get("name"), str) and "weight" in row:
                yield "blend", {row["name"]: row["weight"]}, None
            elif isinstance(row.get("values"), dict):
                yield step.get("op"), row["values"], args.get("type")


def _safe_value(value):
    if type(value) in (bool, int, float):
        return math.isfinite(value)
    return isinstance(value, list) and 1 <= len(value) <= 4 and all(
        type(v) in (float, int) and math.isfinite(v) for v in value)


class CausalCache:
    def __init__(self):
        self.rows = {}

    def load(self, db: sqlite3.Connection):
        db.execute("""CREATE TABLE IF NOT EXISTS corrections (
            project TEXT, tool TEXT, signature TEXT, code TEXT, fix TEXT,
            PRIMARY KEY(project,tool,signature,code))""")
        for project, tool, signature, code, fix in db.execute("SELECT * FROM corrections"):
            self._put(project, tool, signature, code, fix)

    def _put(self, project, tool, signature, code, fix):
        target, *_ = json.loads(signature)
        self.rows.setdefault((project, tool, target), {}).setdefault(signature, {})[code] = fix

    def record(self, db, project, tool, arguments, receipt, field, version):
        target, prop = field.get("objectId"), field.get("property")
        if not (isinstance(target, str) and target.startswith("GlobalObjectId_V1-")
                and isinstance(prop, str) and 0 < len(prop) <= 128
                and not any(unicodedata.category(char) == "Cc" for char in prop)):
            return
        # Approval only disambiguates the operation. Values must come from its Core readback.
        matches = [(op, typ) for op, values, typ in _operations(arguments, target) if prop in values]
        if len(matches) != 1:
            return
        op, typ = matches[0]
        if not isinstance(op, str) or not op.isidentifier() or field.get("operation", op) != op:
            return
        owner = field.get("type") or typ or ""
        if not isinstance(owner, str) or (typ and typ not in (owner, owner.rsplit(".", 1)[-1])):
            return
        signature = json.dumps([target, op, owner, prop, version], separators=(",", ":"))
        code = receipt.get("errorCode")
        if receipt.get("ok") is False and isinstance(code, str) and code.isidentifier() and len(code) <= 96:
            fix = None
        elif (receipt.get("ok") is True and receipt.get("verified") is True
              and receipt.get("readbackVerified") is True and receipt.get("committed") is True):
            readback = field.get("readback")
            if not isinstance(readback, dict) or not _safe_value(readback.get(prop)):
                return
            codes = self.rows.get((project, tool, target), {}).get(signature, {})
            pending = [k for k, v in codes.items() if not v]
            if len(pending) != 1:
                return
            code = pending[0]
            fix = json.dumps({"operation": op, "type": owner, "property": prop, "value": readback[prop]},
                             separators=(",", ":"))
        else:
            return
        with db:
            db.execute("INSERT OR REPLACE INTO corrections VALUES (?,?,?,?,?)",
                       (project, tool, signature, code, fix))
        self._put(project, tool, signature, code, fix)

    def lookup(self, project, tool, target, version, arguments):
        rows = self.rows.get((project, tool, target))
        if not rows:
            return []
        result = []
        options = list(_operations(arguments, target))
        for signature, codes in rows.items():
            _, op, typ, prop, saved_version = json.loads(signature)
            if saved_version != version:
                continue
            if "steps" in arguments and not any(
                    name == op and prop in values and (not t or t in (typ, typ.rsplit(".", 1)[-1]))
                    for name, values, t in options):
                continue
            for code, fix in codes.items():
                fact = {"errorCode": code, "property": prop}
                if not fix:
                    fact["unresolved"] = True
                elif op == "blend":
                    # A verified write establishes a past readback, not a fit target.
                    fact.update(operation=op, historicalReadbackVerified=True)
                else:
                    fact["verifiedFix"] = json.loads(fix)
                result.append(fact)
        return result

    def clear(self, db, project):
        db.execute("DELETE FROM corrections WHERE project=?", (project,))
        for key in list(self.rows):
            if key[0] == project:
                del self.rows[key]
