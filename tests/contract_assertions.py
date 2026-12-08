def assert_contract_fields(actual, expected, path):
    """Report the first changed JSON field, including its enclosing route or schema."""
    assert type(actual) is type(expected), f"{path}: expected {type(expected).__name__}, got {type(actual).__name__}"
    if isinstance(expected, dict):
        missing = expected.keys() - actual.keys()
        added = actual.keys() - expected.keys()
        assert not (missing or added), f"{path}: missing {sorted(missing)}, added {sorted(added)}"
        for key, value in expected.items():
            assert_contract_fields(actual[key], value, f"{path}[{key!r}]")
    elif isinstance(expected, list):
        assert len(actual) == len(expected), f"{path}: expected {len(expected)} items, got {len(actual)}"
        for index, value in enumerate(expected):
            assert_contract_fields(actual[index], value, f"{path}[{index}]")
    else:
        assert actual == expected, f"{path}: expected {expected!r}, got {actual!r}"
