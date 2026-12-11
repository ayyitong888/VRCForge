from copy import deepcopy
import json
from pathlib import Path

from agent_receipt_facts import extract_receipt_facts


_RECEIPTS = json.loads((Path(__file__).parent / "fixtures" / "verified_receipt_facts.json").read_text(encoding="utf-8"))


def test_extracts_after_and_applied_values_from_original_core_receipt():
    core = _RECEIPTS["blendshape_core"]
    data = core["result"]
    applied_only = {**core, "result": {key: value for key, value in data.items() if key != "after"}}
    [fact] = extract_receipt_facts([core])
    assert fact["value"] == data["after"][0]["weight"] == data["applied"][0]["currentWeight"]
    assert fact["value"] != data["before"][0]["weight"]
    assert extract_receipt_facts([applied_only]) == [fact]

    nested = deepcopy(_RECEIPTS["blendshape_nested"])
    nested["result"].pop("verifiedChanges")
    assert extract_receipt_facts([nested]) == [fact]
    assert extract_receipt_facts([_RECEIPTS["blendshape_legacy"]]) == [fact]
    nested["outcome"]["verification"]["state"] = "skipped"
    assert extract_receipt_facts([nested]) == []


def test_successful_import_requires_verified_import_rows_and_ignores_partial_receipts():
    success = _RECEIPTS["package_import"]
    partial = _RECEIPTS["package_import_partial"]
    missing = _RECEIPTS["package_missing"]
    inspection = _RECEIPTS["package_inspect"]
    [fact] = extract_receipt_facts([success, partial, missing])
    assert fact["value"] == success["result"]["unityImports"][0]["path"]
    assert fact["receiptId"] == success["receiptId"]
    assert fact["installed"] is True
    [folder] = extract_receipt_facts([inspection])
    assert folder["value"] == inspection["result"]["source"]["path"]
    assert "installed" not in folder
    later_scan = deepcopy(inspection)
    later_scan["result"]["source"]["path"] = fact["value"]
    assert extract_receipt_facts([success, later_scan]) == [fact]

    echoed_request = {**success, "result": {"ok": True, "packagePath": fact["value"]}}
    assert extract_receipt_facts([echoed_request, partial, missing]) == []


def test_paged_import_preserves_the_original_archive_only_after_verified_target_commit():
    from agent_receipt_facts import verified_import_sources

    step = deepcopy(_RECEIPTS["package_import"])
    step["_importSource"] = "/packages/wardrobe.zip"
    imported = step["result"]["unityImports"][0]
    imported.update(role="target", path="/outfit-imports/temp/render/package.unitypackage")
    sources = verified_import_sources(step)
    assert sources == [step["_importSource"]]
    paged = {**step, "result": {}, "installedPackageSources": sources}
    [fact] = extract_receipt_facts([paged])
    assert fact["value"] == step["_importSource"] and fact["installed"] is True
    assert not extract_receipt_facts([{**paged, "outcome": {"status": "failed"}}])
    for field in ("committed", "readbackVerified"):
        assert not verified_import_sources({**step, "result": {**step["result"], field: False}})
    imported["role"] = "support"
    assert not verified_import_sources(step)


def test_successful_receipts_replace_only_the_same_path_and_exact_property():
    core = _RECEIPTS["blendshape_core"]
    data = core["result"]
    before, after = data["before"][0], data["after"][0]
    name = after["blendshapeName"]
    alias = after["rendererPath"].replace("/", "\\")

    revised = {**core, "receiptId": "revised", "result": {**data, "after": [
        {**after, "rendererPath": alias, "weight": before["weight"]},
        {**after, "blendshapeName": name.swapcase()},
        {**after, "rendererPath": f"Other/{after['rendererPath']}"},
    ]}}
    failure = {**revised, "receiptId": "pending", "result": {**revised["result"], "status": "pending"}}
    facts = extract_receipt_facts([core, revised, failure])
    assert len(facts) == 3
    assert [row["receiptId"] for row in facts] == ["revised"] * 3
    assert [(row["property"], row["value"]) for row in facts[:2]] == [
        (f"blendshape:{name}", before["weight"]),
        (f"blendshape:{name.swapcase()}", after["weight"]),
    ]

    imported = _RECEIPTS["package_import"]
    original_path = imported["result"]["unityImports"][0]["path"]
    latest = original_path.upper().replace("/", "\\")
    sibling = original_path.replace("/Example/", "/Other/")

    def receipt(receipt_id, path):
        original = imported["result"]["unityImports"][0]
        return {**imported, "receiptId": receipt_id, "result": {
            **imported["result"], "unityImports": [{**original, "path": path}],
        }}

    first, other = extract_receipt_facts([imported, receipt("latest", latest), receipt("other", sibling)])
    assert (first["target"], first["receiptId"], first["value"]) == (original_path.casefold(), "latest", latest)
    assert other["target"] == sibling.casefold()
