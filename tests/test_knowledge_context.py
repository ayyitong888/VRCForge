import json
import shutil
from types import SimpleNamespace

from knowledge_context import KnowledgeContext, missing_delivery_spans
from provider_configuration_service import ProviderApiConfig
from tests.test_bundled_avatar_package_delivery import ROOT, deliver, profile, publish
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import run, setup_gateway


def test_selected_support_section_comes_from_installed_version_and_actual_renderer(profile, tmp_path, monkeypatch):
    app, gateway, packages, resources = profile
    name = "vrcforge-avatar-wardrobe"
    root = ROOT / "artifacts" / "skills" / name
    bundled = ROOT / "resources" / "skill-packages"
    row = next(item for item in json.loads((bundled / "index.json").read_text(encoding="utf-8"))["packages"]
               if item["id"] == "com.vrcforge.skills.avatar_wardrobe")
    shutil.copyfile(bundled / row["file"], resources / row["file"])
    (resources / "index.json").write_text(json.dumps({"packages": [row]}), encoding="utf-8")
    deliver(app, gateway, packages)
    assert name not in [source["name"] for source in gateway.knowledge_context().catalog()]
    app.SKILL_PACKAGE_CONTROLLER.set_enabled({"id": row["id"], "enabled": True})
    knowledge = gateway.knowledge_context()
    file = "references/workflow.md"
    objects = knowledge.entity_refs({"avatarPath": "Avatar", "rows": [
        {"rendererPath": "Avatar/Coat/Mesh", "blendshapeName": "SleeveFit"},
        {"rendererPath": "Avatar/Other/Mesh", "blendshapeName": "SleeveFit"},
    ]})
    assert [ref["owner"]["rendererPath"] for ref in objects if ref["kind"] == "blendshapeName"] == [
        "Avatar/Coat/Mesh", "Avatar/Other/Mesh",
    ]
    context = knowledge.resolve(user_intent="换一次又坏了", selection={"name": name, "file": file})
    assert context["sources"][0]["version"] == row["version"] and "deliveries" not in context
    query = "从试调到逐套配置"
    result = knowledge.resolve(prior=context, entities=objects, selection={"query": query}, expand=True)
    page, = result["deliveries"]
    assert (page["name"], page["file"], page["version"]) == (name, file, row["version"])
    full = (root / file).read_text(encoding="utf-8")
    assert page["text"] == full[page["start"]:page["end"]] and query in page["text"]
    assert 0 < page["start"] < page["end"] <= page["totalChars"] == len(full)
    workflow = "workflows/wardrobe-authoring.json"
    text = (root / workflow).read_text(encoding="utf-8")
    offset = text.index("expectedComponentGlobalObjectId", text.index("Synthetic offline example"))
    excerpt, = knowledge.resolve(selection={"name": name, "file": workflow, "offset": offset}, expand=True)["deliveries"]
    assert excerpt["text"] == text[offset:excerpt["end"]]
    assert "示例，替换现场值" in excerpt["examplePolicy"]

    # Exercise discovery in the same exposure layer as a real native provider request.
    runtime, model, _ = setup_gateway(tmp_path / "runtime", [{"role": "assistant", "content": "Received."}])
    monkeypatch.setattr(runtime, "knowledge_context", gateway.knowledge_context)
    runtime.register_tool("vrcforge_load_internal_tool_block", "Search available tools.", "read/debug",
                          app.load_internal_tool_block, write=False)
    intent = "这件刚调好，换一次又坏了。"
    config = ProviderApiConfig("openai", "fixture", "https://example.invalid", "fixture-main-model", "responses")
    def probe(current, prompt, *, structured, instructions, **options):
        assert current is config and structured and "no tools" in instructions
        assert intent in prompt and file in prompt
        return json.dumps({"name": name, "file": file, "query": "vrcforge_scan_blendshapes"})
    monkeypatch.setattr(app, "PROVIDER_TEXT_PROBE", SimpleNamespace(probe_settings=lambda _: SimpleNamespace(), probe=probe))
    provider = app._RuntimePlannerModel(SimpleNamespace(current_config=lambda: config))
    monkeypatch.setattr(model, "select_knowledge", provider.select_knowledge, raising=False)
    run(runtime, tmp_path, message=intent)
    actual = runtime_contexts(model.requests[0], "relatedContext")[-1]
    delivered, = actual["deliveries"]
    assert delivered["version"] == row["version"] and "rendererPaths" in delivered["text"]
    assert delivered["text"] == full[delivered["start"]:delivered["end"]]
    assert any("unity_scan_blendshapes" in hint["loadCall"]["tools"]
               for hint in actual["toolHints"] if hint.get("loadCall")), actual["toolHints"]
    monkeypatch.setattr(model, "select_knowledge", lambda _: SimpleNamespace(text='{"name":[],"query":"scan clips"}'))
    assert runtime.runtime_planner.select_knowledge(intent, {}, knowledge.catalog()) == {"query": "scan clips"}


def test_only_same_version_file_ranges_cover_a_selected_page():
    source = {"name": "manual", "file": "guide.md", "version": "2"}
    def visible(kind, lo, hi):
        return {**source, "visiblePages": [{"source": kind, "textOffset": lo, "textEnd": hi,
                                           **({"coordinates": "file"} if kind == "related_context" else {})}]}

    seen = [visible("related_context", 0, 20), visible("related_context", 40, 60),
            visible("owner_model", 0, 60), {**source, "version": "1", "bodyVisible": True}]
    assert missing_delivery_spans(source, seen, 0, 60) == [(20, 40)]
    assert missing_delivery_spans(source, [*seen, {**source, "start": 20, "end": 40}], 0, 60) == []


def test_catalog_search_does_not_report_unresolved_sources_as_delivered():
    directory = [{"name": name, "file": "SKILL.md", "scope": scope, "allowedTools": [tool]}
                 for name, scope, tool in (("motion", "inspect animation", "scan_clips"),
                                           ("shading", "inspect shaders", "scan_materials"))]
    def unavailable(_):
        raise FileNotFoundError("package changed")

    knowledge = KnowledgeContext(lambda: directory, unavailable)
    ambiguous = knowledge.resolve(user_intent="刚才看着不对", expand=True)
    assert {s["name"] for s in ambiguous["catalog"]} == {"shading", "motion"}
    assert not ambiguous["sources"] and "deliveries" not in ambiguous
    objects = knowledge.entity_refs({"layers": [{"name": "FX", "states": [{"name": "Original", "motion_path": "Assets/Arm.anim"}]}],
                                     "parameters": [{"name": "Outfit"}]})
    assert {ref["kind"]: ref["value"] for ref in objects} == {
        "layerName": "FX", "stateName": "Original", "clipPath": "Assets/Arm.anim", "parameterName": "Outfit",
    }
    narrowed = knowledge.resolve(entities=objects, tool_name="scan_clips", expand=True)
    assert [source["name"] for source in narrowed["sources"]] == ["motion"]
    assert "deliveries" not in narrowed
    assert narrowed["diagnostics"][0]["stage"] == "read" and narrowed["diagnostics"][0]["status"] == "failed"


def test_core_receipt_entities_can_correct_a_previous_method():
    refs = KnowledgeContext.entity_refs({"executionTarget": {
        "avatar": {"exactHierarchyPath": "Avatar", "globalObjectId": "avatar-id"},
        "object": {"exactHierarchyPath": "Avatar/Coat", "globalObjectId": "coat-id"},
        "component": {"exactHierarchyPath": "Avatar/Coat", "globalObjectId": "mesh-id",
                      "type": "UnityEngine.SkinnedMeshRenderer"},
    }, "bindings": [{"clip_path": "Assets/Coat.anim", "path": "Coat", "type_name": "MeshRenderer",
                     "property_name": "material._Shader"}]})
    assert {ref["value"] for ref in refs} >= {"Avatar", "Avatar/Coat", "avatar-id", "coat-id", "mesh-id",
                                              "UnityEngine.SkinnedMeshRenderer", "MeshRenderer"}
    rows = [{"name": name, "scope": scope, "file": "SKILL.md", "allowedTools": tools} for name, scope, tools in
            (("wardrobe", "outfit fit", ["scan_outfit"]), ("materials", "material shader", []))]
    service = KnowledgeContext(lambda: rows, lambda _: {"ok": True, "instructions": "method"})
    first = service.resolve(selection={"name": "wardrobe"})
    corrected = service.resolve(entities=refs, tool_name="scan_outfit", prior=first, expand=True)
    assert [row["name"] for row in corrected["deliveries"]] == ["materials"]
    inspected = service.entity_refs({"materialAssetPath": "Assets/Coat.mat",
                                     "shader": {"name": "lilToon", "assetPath": "Packages/lil/Main.shader"}})
    assert any(ref["kind"] == "shaderName" and ref["value"] == "lilToon" for ref in inspected)
    assert service.resolve(entities=inspected, prior=first)["sources"][0]["name"] == "materials"


def test_upgrade_and_disjoint_holes_in_one_resolution():
    source = {"name": "manual", "file": "SKILL.md", "version": "1"}
    body = "01234567890123456789"
    service = KnowledgeContext(lambda: [dict(source)], lambda _: {"ok": True, "version": source["version"], "instructions": body})
    first = service.resolve(selection={"name": "manual"}, expand=True)
    seen = [{**source, "start": a, "end": b, "totalChars": 20} for a,b in ((0,3), (6,9), (14,20))]
    repaired = service.resolve(prior=first, visible=seen, expand=True)
    assert [(p["start"], p["end"], p["text"]) for p in repaired["deliveries"]] == [(3,6,body[3:6]), (9,14,body[9:14])]
    seen.append({**source, "bodyVisible": True})
    source["version"] = "2"
    page, = service.resolve(prior=first, visible=seen, expand=True)["deliveries"]
    assert (page["version"], page["text"]) == ("2", body)


def test_prompt_sent_during_install_keeps_version_of_its_actual_body(profile, tmp_path, monkeypatch):
    app, gateway, packages, resources = profile
    name = "vrcforge-avatar-audit"
    source = tmp_path / "audit-source"
    shutil.copytree(ROOT / "artifacts/skills" / name, source)
    key = packages.generate_signing_keypair()
    packages.trust_signer(key.fingerprint, reason="isolated upgrade")
    row, = publish(packages, resources, [source], key)
    assert deliver(app, gateway, packages)[0]["status"] == "imported"
    app.SKILL_PACKAGE_CONTROLLER.set_enabled({"id": row["id"], "enabled": True})
    manifest = source / "manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text(encoding="utf-8")), "version": "9.0.0"}), encoding="utf-8")
    guide = source / "SKILL.md"
    guide.write_text(guide.read_text(encoding="utf-8") + "\nNew audit method.\n", encoding="utf-8")
    publish(packages, resources, [source], key)
    query = gateway._mcp_prompts._knowledge_query
    def upgrade(*args, **kwargs):
        assert deliver(app, gateway, packages)[0]["status"] == "updated"
        return query(*args, **kwargs)
    monkeypatch.setattr(gateway._mcp_prompts, "_knowledge_query", upgrade)
    with gateway.resource_context("external:upgrade"):
        prompt = gateway.get_mcp_prompt(name, {"userIntent": "Audit the outfit"})["structuredContent"]
    assert "New audit method." not in prompt["skill"]["instructions"]
    related = prompt["context"]["relatedContext"]
    assert related["promptSource"] == {"name": name, "version": row["version"]}
    assert related["sources"][0]["version"] == row["version"]
    updated = gateway.knowledge_context().resolve(selection={"name": name}, expand=True)
    assert updated["sources"][0]["version"] == "9.0.0"
