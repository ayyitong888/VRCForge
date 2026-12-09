from backend.tasks.wardrobe_author_defaults import read_author_chest_defaults


AVATAR = "Avatar"
RENDERER = "Avatar/Mesh/Body"
RELATIVE = "Mesh/Body"
CONTROLLER = "Assets/Avatar/FX.controller"
CLIP = "Assets/Avatar/Default.anim"
NAMES = ["Chest A", "Chest B"]


def _fx(avatar=AVATAR):
    return {
        "ok": True, "avatar_path": avatar, "controller_path": CONTROLLER,
        "layers": [{
            "state_machines": [{"state_machine_path": "", "default_state_path": "Root Default"}],
            "states": [
                {"state_path": "Root Default", "motion_type": "AnimationClip",
                 "motion_name": "Default", "clip_paths": [CLIP]},
                {"state_path": "Other", "motion_type": "AnimationClip", "motion_name": "Other",
                 "clip_paths": ["Assets/Avatar/Other.anim"]},
            ],
        }],
    }


def _binding(name, *values, offset=0, total=None):
    return {
        "clip_path": CLIP, "clip_local_id": 7, "path": RELATIVE,
        "type_name": "SkinnedMeshRenderer", "property_name": f"blendShape.{name}",
        "binding_kind": "float_curve", "keyframe_count": total if total is not None else len(values),
        "keyOffset": offset, "keys": [{"time": time, "value": value} for time, value in values],
    }


def _page(args, bindings, *, next_offsets=None):
    offset = args.get("bindingOffset", 0)
    return {
        "ok": True, "type": "animation_bindings_selection",
        "selection": {"explicit": True, "view": "details", "selectors": args["bindingSelectors"],
                      "matchStatus": "matched" if bindings else "no_matches"},
        "summary": {"totalDiscoveredClips": 1},
        "clips": [{"asset_path": CLIP, "local_id": 7, "name": "Default"}] if bindings else [],
        "bindings": bindings,
        "paging": {"clipOffset": 0, "bindingOffset": offset,
                   "allSelectedDetailsReturned": next_offsets is None and offset == 0 and not args.get("keyOffset")},
        **({"hasMore": True, "nextRequest": {
            "tool": "vrcforge_scan_animation_bindings",
            "arguments": {"projectPath": "other-project", "clipPaths": ["other-clip"], **next_offsets},
        }} if next_offsets is not None else {}),
    }


def test_default_clip_read_preserves_author_keys_and_never_imputes_missing_weight():
    calls = []

    def read(tool, args):
        calls.append((tool, args))
        if len(calls) == 1:
            return _fx()
        return _page(args, [_binding(NAMES[1], (0.0, 0.0), (0.0166666675, 83.0))])

    result = read_author_chest_defaults(read, "project", AVATAR, RENDERER, NAMES)
    assert [tool for tool, _ in calls] == ["vrcforge_scan_fx_animator", "vrcforge_scan_animation_bindings"]
    assert calls[0][1] == {"projectPath": "project", "avatarPath": AVATAR,
                            "authorDefaultsRendererPath": RENDERER, "authorDefaultsBlendshapeNames": NAMES}
    assert calls[1][1]["clipPaths"] == [CLIP]
    assert calls[1][1]["bindingSelectors"] == [
        {"path": RELATIVE, "componentType": "UnityEngine.SkinnedMeshRenderer", "propertyName": f"blendShape.{name}"}
        for name in NAMES
    ]
    assert result["status"] == "observed"
    assert result["controllerPath"] == CONTROLLER
    assert result["defaultClipPaths"] == [CLIP]
    assert result["explicitlyDrivenBlendshapeNames"] == NAMES[1:]
    absent, cow = result["blendshapes"]
    assert absent["status"] == "not_found" and "没找到" in absent["note"]
    assert not absent["curves"]
    assert cow["status"] == "observed"
    assert cow["curves"] == [{
        "clipPath": CLIP, "clipName": "Default", "clipLocalId": 7,
        "keys": [{"time": 0.0, "value": 0.0}, {"time": 0.0166666675, "value": 83.0}],
    }]
    assert result["defaultAssignments"][0]["explicitTimeZeroWeights"] == {NAMES[1]: 0.0}
    assert result["defaultAssignments"][0]["explicitLastKeyWeights"] == {NAMES[1]: 83.0}
    assert result["comparison"] == {"coactiveAtTimeZero": [], "oneActiveOtherExplicitlyZero": []}


def test_follows_key_and_binding_pages_without_widening_the_read():
    calls = []

    def read(tool, args):
        calls.append((tool, args))
        if len(calls) == 1:
            return _fx()
        if len(calls) == 2:
            return _page(args, [_binding(NAMES[0], (0, -12), total=2),
                                _binding(NAMES[1], (0, 0))],
                         next_offsets={"bindingOffset": 0, "keyOffset": 1})
        if len(calls) == 3:
            return _page(args, [_binding(NAMES[0], (1, 40), total=2, offset=1)],
                         next_offsets={"bindingOffset": 1, "keyOffset": 0})
        return _page(args, [_binding(NAMES[1], (0, 0))])

    result = read_author_chest_defaults(read, "project", AVATAR, RENDERER, NAMES)
    assert result["status"] == "observed"
    assert result["blendshapes"][0]["curves"][0]["keys"] == [{"time": 0, "value": -12}, {"time": 1, "value": 40}]
    assert result["comparison"]["oneActiveOtherExplicitlyZero"][0]["explicitTimeZeroWeights"] == {
        NAMES[0]: -12, NAMES[1]: 0,
    }
    assert not result["comparison"]["coactiveAtTimeZero"]
    assert all(args["projectPath"] == "project" and args["clipPaths"] == [CLIP] for _, args in calls[1:])
    assert calls[2][1]["bindingLimit"] == 1


def test_incomplete_curve_or_other_avatar_does_not_report_absence():
    def read(tool, args):
        if tool == "vrcforge_scan_fx_animator":
            return _fx()
        return _page(args, [_binding(NAMES[0], (0, 4), total=2)])

    result = read_author_chest_defaults(read, "project", AVATAR, RENDERER, NAMES)
    assert result["status"] == "incomplete"
    assert result["defaultClipPaths"] == [CLIP]
    assert all(row["status"] == "incomplete" and "note" not in row for row in result["blendshapes"])
    assert not result["defaultAssignments"]

    calls = []

    def read_other(tool, args):
        calls.append(tool)
        return _fx(avatar="Other Avatar")

    result = read_author_chest_defaults(read_other, "project", AVATAR, RENDERER, NAMES)
    assert calls == ["vrcforge_scan_fx_animator"]
    assert result["status"] == "incomplete" and result["controllerPath"] is None


def test_foreign_clip_identity_cannot_supply_author_defaults():
    def read(tool, args):
        if tool == "vrcforge_scan_fx_animator":
            return _fx()
        page = _page(args, [_binding(NAMES[0], (0, 100))])
        page["clips"][0]["name"] = "Wrong Sub-Clip"
        return page

    result = read_author_chest_defaults(read, "project", AVATAR, RENDERER, NAMES)
    assert result["status"] == "incomplete"
    assert not result["defaultAssignments"]
