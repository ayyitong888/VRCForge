import json
from types import SimpleNamespace

from knowledge_context import KnowledgeContext, missing_delivery_span
from provider_configuration_service import ProviderApiConfig
from tests.test_bundled_avatar_package_delivery import ROOT, deliver, profile, publish
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import run, setup_gateway


def test_selected_support_section_comes_from_installed_version_and_actual_renderer(profile, tmp_path, monkeypatch):
    app, gateway, packages, resources = profile
    name = "vrcforge-avatar-wardrobe"
    root = ROOT / "artifacts" / "skills" / name
    row, = publish(packages, resources, [root])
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
    assert missing_delivery_span(source, seen, 0, 60) == (20, 40)
    assert missing_delivery_span(source, [*seen, {**source, "start": 20, "end": 40}], 0, 60) is None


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
