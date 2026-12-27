from backend.unity.parameters import build_parameter_optimization_suggestions


def _row(**overrides):
    row = {
        "name": "ArbitraryParameterName",
        "valueType": "Int",
        "defaultValue": 0,
        "menuValues": [0, 1],
        "animatorValues": [0, 1],
        "animatorConditionModes": ["Equals"],
        "menuReferences": [{"parameterName": "ArbitraryParameterName", "referenceKind": "parameter"}],
    }
    row.update(overrides)
    return row


def test_optimize_derives_binary_candidate_from_observed_facts_only():
    suggestions = build_parameter_optimization_suggestions({"referenceValueDomains": [_row()]})

    assert len(suggestions) == 1
    assert suggestions[0]["name"] == "ArbitraryParameterName"
    assert suggestions[0]["observedValueDomain"] == [0.0, 1.0]
    assert suggestions[0]["animatorConditionModes"] == ["Equals"]


def test_optimize_rejects_non_binary_or_non_discrete_facts():
    rows = [
        _row(animatorConditionModes=["Equals", "Greater"], animatorValues=[1]),
        _row(defaultValue=2),
        _row(menuReferences=[{"parameterName": "ArbitraryParameterName", "referenceKind": "subParameter"}]),
        _row(menuValues=[0, 2]),
        _row(menuValues=[0, "unknown"]),
    ]

    assert build_parameter_optimization_suggestions({"referenceValueDomains": rows}) == []
