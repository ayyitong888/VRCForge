from unity_execution_plans_scene import build_scene_execution_plan, build_unpack_prefab_request


def test_approved_object_receipt_identity_transition_and_guards():
    for target in ("GlobalObjectId_V1-2-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-123-0",
                   "GlobalObjectId_V1-2-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-456-0"):
        arguments = {"gameObjectPath": "Avatar/Outfit", "targetGlobalObjectId": target, "mode": "outermost"}
        preview = build_unpack_prefab_request(arguments, preview=True)
        ((tool, apply),) = build_scene_execution_plan("vrcforge_unpack_prefab", arguments)
        assert tool == "vrc_unpack_prefab"
        assert preview == {**arguments, "preview": True}
        assert apply == {**arguments, "preview": False}
