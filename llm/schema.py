"""Turn a Pydantic model into the small JSON schema we send to Gemini.

Gemini compiles response schemas into a decoding constraint, and length limits, numeric
bounds and similar matchers can make that constraint too large to serve (HTTP 400 "too many
states"). So Gemini only gets the shape (types, required fields, enums, nesting) and every
limit is still enforced afterwards by Pydantic in llm.structured.
"""

from typing import Any

from pydantic import BaseModel

_DROP = {
    "maxLength", "minLength", "maxItems", "minItems", "minimum", "maximum",
    "exclusiveMinimum", "exclusiveMaximum", "pattern", "format", "title", "default",
}


def _inline(node: Any, defs: dict[str, Any]) -> Any:
    """Inline $refs and drop limit keywords. Keys of a `properties` map are field names, not
    keywords, so a field that happens to be called `title` or `format` is kept."""
    if isinstance(node, list):
        return [_inline(v, defs) for v in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        return _inline(defs[node["$ref"].rsplit("/", 1)[1]], defs)
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROP or key == "$defs":
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _inline(sub, defs) for name, sub in value.items()}
        else:
            out[key] = _inline(value, defs)
    return out


def gemini_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    return _inline(schema, schema.get("$defs", {}))
