from app.assistant import TOOLS


def _walk(schema, path):
    if isinstance(schema, dict):
        # The API's strict validator rejects `enum` on a property whose `type` is a list
        # (e.g. ["string", "null"]); nullable enums must use anyOf instead.
        if "enum" in schema and isinstance(schema.get("type"), list):
            yield path
        for k, v in schema.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(schema, list):
        for i, v in enumerate(schema):
            yield from _walk(v, f"{path}[{i}]")


def test_no_enum_with_type_list():
    bad = [p for t in TOOLS for p in _walk(t["input_schema"], t["name"])]
    assert bad == []


def test_strict_schemas_require_every_property():
    for t in TOOLS:
        s = t["input_schema"]
        assert s["additionalProperties"] is False
        assert set(s["required"]) == set(s["properties"]), t["name"]
