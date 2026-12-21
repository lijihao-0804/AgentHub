"""Closed tool arguments shared by approvals and the executable tool catalog."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from packages.core.errors.exceptions import AgentHubError

_DIALECT = Draft202012Validator.META_SCHEMA["$id"]
_UNSUPPORTED = frozenset(
    {
        "$id",
        "$anchor",
        "$dynamicAnchor",
        "$recursiveAnchor",
        "patternProperties",
        "dependentSchemas",
        "prefixItems",
        "contains",
        "if",
        "then",
        "else",
        "not",
        "propertyNames",
        "unevaluatedItems",
    }
)
_ASSERTIONS = frozenset(
    {
        "required",
        "type",
        "const",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "description",
    }
)


def _check_shape(node: dict[str, Any]) -> None:
    if (
        node.get("$schema", _DIALECT).rstrip("#") != _DIALECT
        or node.keys() & _UNSUPPORTED
        or not isinstance(node.get("additionalProperties", False), bool)
        or not isinstance(node.get("unevaluatedProperties", False), bool)
    ):
        raise ValueError
    # Existing tools use alternatives of required fields and nullable scalars.
    # Alternative property sets cannot safely share a static allowlist.
    for keyword in ("anyOf", "oneOf"):
        for option in node.get(keyword, ()):
            if not isinstance(option, dict) or option.keys() - _ASSERTIONS:
                raise ValueError
            kind = option.get("type")
            if {"object", "array"}.intersection(kind if isinstance(kind, list) else [kind]):
                raise ValueError


def effective_input_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Close each instance location once, leaving original assertions in place.

    In particular, two allOf branches may define different fields on the same
    object. Closing either branch in isolation would forbid its sibling's fields.
    Definitions remain reusable across different compositions and array items.
    """
    try:
        if not isinstance(schema, Mapping):
            raise ValueError
        source = dict(schema)
        Draft202012Validator.check_schema(source)
        resolver = Registry().resolver_with_root(DRAFT202012.create_resource(source))
        copies = {}
        result = deepcopy(source, copies)
        references = []
        # Bound work even for acyclic graphs with exponentially many reference paths.
        remaining = 8192

        def parts(node, path):
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or id(node) in path or len(path) >= 64:
                raise ValueError
            if isinstance(node, bool):
                return
            if not isinstance(node, dict):
                raise ValueError
            path = path | {id(node)}
            _check_shape(node)
            yield node, path
            for key in ("$ref", "$dynamicRef", "$recursiveRef"):
                if key in node:
                    ref = node[key]
                    if not isinstance(ref, str) or not ref.startswith("#/"):
                        raise ValueError
                    target = resolver.lookup(ref).contents
                    references.append((node, key, ref, target))
                    yield from parts(target, path)
            for branch in node.get("allOf", ()):
                yield from parts(branch, path)

        def close(out, sources, *, root=False):
            nodes = [pair for source, path in sources for pair in parts(source, path)]
            fields = {}
            items = []
            required = set()
            is_object = root
            for node, path in nodes:
                kind = node.get("type")
                kinds = kind if isinstance(kind, list) else [kind]
                if root and kind is not None and "object" not in kinds:
                    raise ValueError
                if "object" in kinds or node.keys() & {
                    "properties",
                    "required",
                    "additionalProperties",
                    "unevaluatedProperties",
                    "minProperties",
                    "maxProperties",
                    "dependentRequired",
                }:
                    is_object = True
                required.update(node.get("required", ()))
                for name, child in node.get("properties", {}).items():
                    fields.setdefault(name, []).append((child, path))
                if "items" in node:
                    items.append((node["items"], path))
            if root:
                out["type"] = "object"
            if is_object:
                # A required name alone declares a mandatory, untyped value.
                # Do not introduce evaluations into a closed unevaluated set.
                if not any(node.get("unevaluatedProperties") is False for node, _ in nodes):
                    for name in sorted(required - fields.keys()):
                        fields[name] = []
                allowed = set(fields)
                for node, _ in nodes:
                    if node.get("additionalProperties") is False:
                        allowed.intersection_update(node.get("properties", {}))
                if not required <= allowed or any(
                    node.get("minProperties", 0) > len(allowed) for node, _ in nodes
                ):
                    raise ValueError
                # Never expand the whitelist of a previously closed schema.
                closed = out.get("additionalProperties") is False
                out["additionalProperties"] = False
                for name, children in fields.items():
                    if closed and name not in out.get("properties", {}):
                        continue
                    props = out.setdefault("properties", {})
                    if props.get(name) is False:
                        continue
                    if not isinstance(props.get(name), dict):
                        props[name] = {}
                    close(props[name], children)
            if items and out.get("items") is not False:
                child = out.get("items")
                if not isinstance(child, dict):
                    child = {}
                close(child, items)
                if child:
                    out["items"] = child

        close(result, [(source, frozenset())], root=True)
        # A pointer into properties/items can now resolve to a closed object.
        # Reusing it via allOf would silently reject the sibling's fields.
        # Keep one untouched set of assertions for those targets, including
        # transitive references. Never rewrite literal values in enum/const.
        changed = [
            (node, key, ref)
            for node, key, ref, target in references
            if isinstance(target, dict) and copies[id(target)] != target
        ]
        if changed:
            definitions = result.setdefault("$defs", {})
            name = "_original"
            while name in definitions:
                name += "_"
            originals = {}
            definitions[name] = deepcopy(source, originals)
            for node, key, ref in changed:
                pointer = f"#/$defs/{name}{ref[1:]}"
                copies[id(node)][key] = originals[id(node)][key] = pointer
        return result
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        SchemaError,
        Unresolvable,
    ):
        raise AgentHubError(
            "TOOL_REVISION_INVALID", "The tool input schema cannot be safely closed.", 422
        ) from None
