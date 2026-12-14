import json

from llm.schema import gemini_schema
from screening.schemas import BareScore, InterviewQuestions, ParsedResume, Rubric, Transcription

CONSTRAINTS = ("maxLength", "minLength", "maxItems", "minItems", "minimum", "maximum", "$ref", "$defs")


def test_schemas_sent_to_gemini_have_shape_but_no_limits() -> None:
    for model in (ParsedResume, Rubric, InterviewQuestions, Transcription, BareScore):
        text = json.dumps(gemini_schema(model))
        for key in CONSTRAINTS:
            assert f'"{key}"' not in text, (model.__name__, key)


def test_nested_shape_and_enums_survive() -> None:
    rubric = gemini_schema(Rubric)
    item = rubric["properties"]["must_have"]["items"]
    assert item["properties"]["status"]["enum"] == ["EVIDENCED", "CLAIMED_ONLY", "MISSING"]
    assert set(rubric["required"]) >= {"must_have", "nice_to_have", "experience_relevance"}
    assert rubric["properties"]["experience_relevance"]["properties"]["rating"]["type"] == "integer"


def test_every_required_field_is_still_a_property() -> None:
    """Regression: a field literally named `title` (Experience.title) was once dropped as if it
    were the JSON-schema `title` keyword, leaving `required` pointing at a missing property."""

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "required" in node:
                assert set(node["required"]) <= set(node.get("properties", {})), node["required"]
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for model in (ParsedResume, Rubric, InterviewQuestions, Transcription, BareScore):
        walk(gemini_schema(model))
    experience = gemini_schema(ParsedResume)["properties"]["experience"]["items"]
    assert "title" in experience["properties"]
