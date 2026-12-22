import json
from pathlib import Path

from pushikoo_pusher_dingtalk.main import DingTalkPusher

BASELINE = Path(__file__).parent / "i18n_baseline.json"
LANGUAGES = {"zh", "en", "ja"}
TEXT_KEYS = {"title", "description"}


def _schemas():
    manifest = DingTalkPusher().manifest().model_dump(mode="json")
    return {
        "plugin": manifest["config_schema"],
        "instance": manifest["instance_config_schema"],
    }


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k != "x-i18n"}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def test_i18n_does_not_change_base_schema():
    expected = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert _strip(_schemas()) == expected


def _check_i18n(node, where):
    assert isinstance(node, dict), where
    data = node.get("x-i18n")
    assert isinstance(data, dict) and set(data) == LANGUAGES, where
    for language in LANGUAGES:
        entry = data[language]
        assert isinstance(entry, dict) and set(entry) == TEXT_KEYS, (where, language)
        assert isinstance(entry["title"], str) and entry["title"].strip(), (
            where,
            language,
            "title",
        )
        assert isinstance(entry["description"], str) and entry["description"].strip(), (
            where,
            language,
            "description",
        )


def _walk_properties(node, where, defs):
    for name, prop in (node.get("properties") or {}).items():
        path = f"{where}.{name}"
        _check_i18n(prop, path)
        _walk_property(prop, path, defs)


def _walk_property(prop, where, defs):
    if not isinstance(prop, dict):
        return
    ref = prop.get("$ref")
    if ref:
        definition = defs.get(ref.rsplit("/", 1)[-1])
        if isinstance(definition, dict) and "properties" in definition:
            _walk_properties(definition, where, defs)
    if "properties" in prop:
        _walk_properties(prop, where, defs)
    additional = prop.get("additionalProperties")
    if isinstance(additional, dict):
        _walk_property(additional, where + ".*", defs)
    items = prop.get("items")
    if isinstance(items, dict):
        _walk_property(items, where + "[]", defs)
    for branch in prop.get("anyOf") or []:
        _walk_property(branch, where, defs)


def test_all_fields_and_models_have_complete_i18n():
    schemas = _schemas()
    for scope in ("plugin", "instance"):
        schema = schemas[scope]
        defs = schema.get("$defs") or {}
        _walk_properties(schema, scope, defs)
        for name, definition in defs.items():
            if isinstance(definition, dict) and "properties" in definition:
                where = f"{scope}.$defs.{name}"
                _check_i18n(definition, where)
                _walk_properties(definition, where, defs)
