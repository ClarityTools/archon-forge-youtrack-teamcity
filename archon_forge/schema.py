"""A small JSON Schema subset validator and the loader of the transcribed Archon 0.20.2 contract.

Only the keywords contract_020.json uses: $ref, allOf, anyOf, type, enum, const, required, properties,
items, minItems, uniqueItems, minLength, pattern, minimum, maximum. Unknown keys in a value are allowed,
as zod objects allow them. Standard library only.
"""

from __future__ import annotations

import json
import pathlib
import re
from functools import lru_cache
from typing import Any

CONTRACT_PATH = pathlib.Path(__file__).with_name("contract_020.json")


@lru_cache(maxsize=1)
def load_contract() -> dict[str, Any]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _type_ok(name: str, value: Any) -> bool:
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "string":
        return isinstance(value, str)
    if name == "array":
        return isinstance(value, list)
    return isinstance(value, dict) if name == "object" else False


def _resolve(ref: str, root: dict) -> Any:
    node: Any = root
    for part in ref.removeprefix("#/").split("/"):
        node = node[part]
    return node


def validate(schema: dict, value: Any, root: dict, path: str = "$") -> list[str]:
    """Problems found, each prefixed by the path of the offending value. An empty list means valid."""
    if "$ref" in schema:
        return validate(_resolve(schema["$ref"], root), value, root, path)
    problems: list[str] = []
    for sub in schema.get("allOf", []):
        problems += validate(sub, value, root, path)
    if "anyOf" in schema and not any(
        not validate(sub, value, root, path) for sub in schema["anyOf"]
    ):
        problems.append(f"{path}: matches none of the allowed shapes")
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(n, value) for n in names):
            return problems + [f"{path}: expected {'/'.join(names)}"]
    if "const" in schema and (
        value != schema["const"] or type(value) is not type(schema["const"])
    ):
        problems.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: not one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            problems.append(f"{path}: too short")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            problems.append(f"{path}: does not match {schema['pattern']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path}: above {schema['maximum']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                problems.append(f"{path}: missing {key}")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                problems += validate(sub, value[key], root, f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            problems.append(f"{path}: too few items")
        if schema.get("uniqueItems") and len(
            {json.dumps(v, sort_keys=True) for v in value}
        ) != len(value):
            problems.append(f"{path}: items must be unique")
        for index, item in enumerate(value):
            if "items" in schema:
                problems += validate(schema["items"], item, root, f"{path}[{index}]")
    return problems
