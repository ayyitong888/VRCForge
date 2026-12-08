"""Existing component reads must be discoverable before proportion changes."""
from backend.host import composition as host
from tool_discovery_search import search_tool_leaves


def test_original_transform_queries_discover_existing_property_reader():
    catalog=host.create_runtime_planner_catalog().read('execution',project_context_active=True)
    reader=next(tool for tool in catalog.visible_tools if tool.name=='unity_get_property')
    assert reader.block=='avatar_structure/hierarchy_components'
    for query in ('read inspect Transform localScale localPosition bone proportions',
                  'read Transform localRotation localScale'):
        result=search_tool_leaves(query,catalog.visible_tools,{})
        assert any(reader.name in match['toolNames'] for match in result['matches'][:2]), result


def test_property_reader_stays_readonly_identity_bound_and_project_scoped():
    for layer in ('planning','execution'):
        catalog=host.create_runtime_planner_catalog().read(layer,project_context_active=True)
        reader=next(tool for tool in catalog.visible_tools if tool.name=='unity_get_property')
        assert reader.write is False
        assert reader.runtime_name=='vrcforge_get_property'
        scalar = next(row for row in reader.input_schema["oneOf"] if "propertyPath" in row["required"])
        assert scalar["required"] == ["componentType", "propertyPath"]
        assert scalar["anyOf"] == [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}]
        batch = next(row for row in reader.input_schema["oneOf"] if "queries" in row["required"])
        assert batch["required"] == ["queries", "executionTarget"]
        assert all(name in reader.description for name in ('Transform','localScale','localPosition','localRotation'))
    general=host.create_runtime_planner_catalog().read('execution',project_context_active=False)
    assert 'unity_get_property' not in {tool.name for tool in general.visible_tools}
