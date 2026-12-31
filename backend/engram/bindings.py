"""Link authored clip bindings to unambiguous live components of the same animator."""
from collections import defaultdict

from .causal_cache import _owner
from .index import key

SKIN = "UnityEngine.SkinnedMeshRenderer"


class Bindings:
    def __init__(self):
        self.targets = {}
        self.by_property = defaultdict(lambda: defaultdict(dict))
        self.members = defaultdict(set)
        self.inputs = set()
        self.conflicts = 0

    def build(self, nodes, scene):
        components = defaultdict(list)
        paths = defaultdict(list)
        roots = defaultdict(set)
        for obj in scene:
            path = obj.get("gameObjectPath")
            if not path or obj.get("partial"):
                continue
            location = obj.get("scenePath"), path
            identity = key(obj)
            components[location + (obj["type"],)].append(identity)
            if obj.get("avatarPath"):
                roots[location[0]].add(obj["avatarPath"])
            if obj["type"] == SKIN:
                paths[path].append(identity)
            if obj["type"] == "UnityEngine.GameObject":
                skins = [e[1] for e in obj["edges"] if e[0] == "component" and e[2] == SKIN]
                if len(skins) == 1 and skins[0] in nodes:
                    self.targets[identity] = skins[0]
                    self.inputs.update((identity, skins[0]))
        for path, ids in paths.items():
            if len(ids) == 1:
                self.targets[path] = ids[0]
        for obj in scene:
            path, level = obj.get("gameObjectPath"), obj.get("scenePath")
            if not path or obj.get("partial"):
                continue
            owner = next((prefix for prefix in _ancestors(path) if prefix in roots[level]), None)
            if owner:
                self.members[owner].add(key(obj))
                self.inputs.add(key(obj))
                self.members[owner].update(e[1] for e in obj["edges"] if e[1] in nodes and not nodes[e[1]]["scene"])
            for kind, target, field, *_ in obj["edges"]:
                if kind != "fx" and not (kind == "reference" and field == "m_Controller"
                                         and obj["type"] == "UnityEngine.Animator"):
                    continue
                ctrl = nodes.get(target)
                if not ctrl or ctrl.get("partial"):
                    continue
                self.inputs.update((key(obj), target))
                for edge in ctrl["edges"]:
                    if edge[0] != "clip" or edge[1] not in nodes:
                        continue
                    clip = nodes[edge[1]]
                    if clip.get("partial"):
                        continue
                    self.inputs.add(edge[1])
                    if owner:
                        self.members[owner].add(edge[1])
                    for binding in clip["edges"]:
                        if binding[0] != "drives":
                            continue
                        relative, typ, prop = binding[2].rsplit("|", 2)
                        absolute = path + "/" + relative if relative else path
                        matches = components.get((level, absolute, typ), ())
                        if len(matches) == 1:
                            live = matches[0]
                            self.inputs.add(live)
                            self.by_property[live][prop][edge[1]] = [binding[0], live, binding[2], None, edge[1]]
        self.conflicts = sum(len(sources) > 1 for fields in self.by_property.values() for sources in fields.values())

    def drivers(self, target, prop=None):
        fields = self.by_property.get(self.targets.get(target, target))
        if fields:
            if prop:
                yield from fields.get(prop, {}).values()
            else:
                for sources in fields.values():
                    yield from sources.values()

    def warnings(self, nodes, target, op, values, typ):
        if op == "blend":
            target = self.targets.get(target, target)
            fields = {"blendShape." + prop for prop in values}
        elif op == "properties":
            # A GameObject selector binds the requested component and index.
            # Other components on that object may expose the same field name.
            obj = nodes[target]
            if obj["type"] == "UnityEngine.GameObject":
                counts = defaultdict(int)
                matches = []
                for kind, identity, name, *_ in obj["edges"]:
                    if kind != "component":
                        continue
                    owner = _owner(name, counts[name])
                    counts[name] += 1
                    if typ in (owner, owner.rsplit(".", 1)[-1]):
                        matches.append(identity)
                if len(matches) != 1:
                    return
                target = matches[0]
            elif typ and typ not in (obj["type"], obj["type"].rsplit(".", 1)[-1]):
                return
            fields = values
        else:
            return
        node = nodes.get(target)
        if not node or node.get("partial"):
            return
        for prop in fields:
            sources = self.by_property.get(target, {}).get(prop)
            if sources and len(sources) > 1:
                yield ["multiple_drivers", target, next(iter(sources.values()))[2], sorted(sources)]
        for issue in node["_issues"]:
            if issue[0] == "multiple_drivers" and issue[1] == target and issue[2].rsplit("|", 1)[-1] in fields:
                yield issue
            elif issue[0] == "mixed_write_defaults" and "writeDefaultValues" in fields:
                yield issue
            elif issue[0] == "empty_material_slot":
                renderer, _, index = issue[1].rpartition(":")
                if renderer == target and ("m_Materials" in fields or f"m_Materials.Array.data[{index}]" in fields):
                    yield issue

    def normalize(self, arguments, targets=None):
        # Batch previews hold GameObject ids, explicit transaction readbacks hold renderer ids.
        group = arguments.get("_authoring")
        if not group or not group.get("members"):
            return arguments
        targets = self.targets if targets is None else targets
        members = []
        for item in group["members"]:
            preview = item.get("preview") or {}
            if preview.get("adjustments") and preview.get("identities"):
                ids = {p: targets.get(i, i) for p, i in preview["identities"].items()}
                item = {**item, "preview": {**preview, "identities": ids}}
            members.append(item)
        return {**arguments, "_authoring": {**group, "members": members}}


def _ancestors(path):
    while path:
        yield path
        path = path.rpartition("/")[0]
