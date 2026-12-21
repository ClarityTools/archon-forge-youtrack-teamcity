"""The JSON Schema subset validator and the transcribed Archon 0.20.2 contract file."""

from __future__ import annotations

from archon_forge import protocol, schema

CONTRACT = schema.load_contract()


def check(s, value):
    return schema.validate(s, value, CONTRACT)


def test_validator_types_and_required():
    s = {
        "type": "object",
        "required": ["a"],
        "properties": {"a": {"type": "integer", "minimum": 1}},
    }
    assert check(s, {"a": 1}) == []
    assert (
        check(s, {})
        and check(s, {"a": 0})
        and check(s, {"a": True})
        and check(s, {"a": "1"})
    )
    assert check(s, [])


def test_validator_nullable_enum_const_pattern_items_unique():
    assert check({"type": ["string", "null"]}, None) == []
    assert check({"enum": ["x", None]}, None) == []
    assert check({"const": True}, False)
    assert check({"type": "string", "pattern": "^a+$"}, "b")
    assert check({"type": "string", "minLength": 2}, "a")
    assert check({"type": "array", "items": {"type": "string"}}, ["a", 1])
    assert check({"type": "array", "uniqueItems": True}, ["a", "a"])


def test_validator_anyof_allof_ref():
    assert check({"anyOf": [{"type": "string"}, {"type": "null"}]}, None) == []
    assert check({"anyOf": [{"type": "string"}, {"type": "null"}]}, 3)
    assert check({"allOf": [{"required": ["a"]}, {"required": ["b"]}]}, {"a": 1})
    assert (
        check(
            {"$ref": "#/$defs/ref"}, {"repo": {"host": "h", "path": "p"}, "number": 1}
        )
        == []
    )
    assert check(
        {"$ref": "#/$defs/ref"}, {"repo": {"host": "h", "path": "p"}, "number": 0}
    )


def test_contract_names_42_operations_and_22_mutations_of_archon_0_20_2():
    assert len(CONTRACT["operations"]) == 42 and len(set(CONTRACT["operations"])) == 42
    assert len(CONTRACT["mutations"]) == 22
    assert set(CONTRACT["mutations"]) <= set(CONTRACT["operations"])
    assert CONTRACT["source"]["tag"] == "v0.20.2"
    assert CONTRACT["source"]["commit"] == "ab9e3062a45bc5dc77533fbad55538b1cc0ed251"
    assert schema.CONTRACT_PATH.name == "contract_020.json"


def test_every_receipt_digest_is_a_sha256_hex_digest():
    """0.20 `contentDigestSchema`: the host refuses a receipt whose digest is not 64 lowercase hex characters."""
    good, bad = "a" * 64, "not-a-digest"
    assert check({"$ref": "#/$defs/digest"}, good) == []
    assert check({"$ref": "#/$defs/digest"}, bad) and check(
        {"$ref": "#/$defs/digest"}, "A" * 64
    )
    for op, field in (
        ("workitem.create", "bodyDigest"),
        ("workitem.create", "markerDigest"),
        ("workitem.edit-body", "bodyDigest"),
        ("workitem.comment.upsert", "markerDigest"),
    ):
        part = CONTRACT["results"][op]["allOf"][1]["properties"][field]
        assert part == {"$ref": "#/$defs/digest"}, (op, field)
    assert CONTRACT["$defs"]["commentRecord"]["properties"]["bodyDigest"] == {
        "$ref": "#/$defs/digest"
    }
    assert CONTRACT["$defs"]["labelRecord"]["properties"]["descriptionDigest"] == {
        "$ref": "#/$defs/digest"
    }


def test_runtime_operation_list_equals_the_contract_list():
    assert list(protocol.OPERATIONS) == CONTRACT["operations"]
    assert protocol.MUTATIONS == frozenset(CONTRACT["mutations"])


def test_every_request_and_result_schema_names_a_real_operation():
    for table in ("requests", "results"):
        assert set(CONTRACT[table]) <= set(CONTRACT["operations"])
    assert set(CONTRACT["requests"]) == set(CONTRACT["results"])


def test_every_operation_this_plugin_answers_itself_has_a_request_and_a_result_schema():
    """The class rule: a tracker operation is checked against the contract on the way in and on the way out. The
    code host and CI operations are answered by the stock plugin and the TeamCity backend, which carry their own
    checks, so only the tracker routes need a transcribed schema."""
    from archon_forge import router

    tracker_ops = {
        op for op, backend in router.ROUTES.items() if backend == router.TRACKER
    }
    assert tracker_ops <= set(CONTRACT["requests"]), sorted(
        tracker_ops - set(CONTRACT["requests"])
    )
    assert tracker_ops <= set(CONTRACT["results"]), sorted(
        tracker_ops - set(CONTRACT["results"])
    )
