"""The Python builders against the blob schemas the frontends read.

packages/dashboard-ui/src/schemas/*.ts is the contract; `npm run build` prints
it as JSON Schema into packages/dashboard-ui/schemas/. Here each dashboard's
real build is checked against those files, so a builder that drops or retypes
a field the page reads fails in Python CI, with no Node involved. The
TypeScript tests check the same schemas against the tracked fixtures.

If a builder changed on purpose: edit the schema in src/schemas/, run
`npm run build`, and (to refresh what the TypeScript tests read) run
`python packages/dashboard-ui/tests/blob_fixtures.py`.
"""
import copy
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blob_fixtures  # noqa: E402

UI = Path(__file__).resolve().parents[1]
SCHEMAS = UI / "schemas"
TYPES = {"string": str, "boolean": bool, "object": dict, "array": list, "null": type(None)}


def problems(schema, value, path):
    """The ways `value` breaks `schema`, in the subset of JSON Schema that
    src/schema.ts prints: type, properties/required, additionalProperties,
    items, enum, anyOf. An unknown keyword is an error, not a pass."""
    known = {"$schema", "title", "type", "properties", "required", "additionalProperties", "items", "enum", "anyOf"}
    if set(schema) - known:
        raise ValueError(f"{path}: schema keyword(s) this checker does not know: {sorted(set(schema) - known)}")
    if "anyOf" in schema:
        found = [problems(option, value, path) for option in schema["anyOf"]]
        return [] if any(not f for f in found) else [f"{path}: matches none of {len(found)} shapes ({'; '.join(f[0] for f in found)})"]
    if "enum" in schema:
        ok = any(value == option and type(value) is type(option) for option in schema["enum"])
        return [] if ok else [f"{path}: expected one of {schema['enum']}, got {value!r}"]
    kind = schema.get("type")
    if kind is None:
        return []
    if kind == "number":
        ok = type(value) in (int, float) and value == value and abs(value) != float("inf")
    else:
        ok = type(value) is TYPES[kind]
    if not ok:
        return [f"{path}: expected {kind}, got {type(value).__name__}"]
    found = []
    if kind == "array" and "items" in schema:
        for index, item in enumerate(value):
            found += problems(schema["items"], item, f"{path}[{index}]")
    if kind == "object":
        for key in schema.get("required", []):
            if key not in value:
                found.append(f"{path}.{key}: missing")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                found += problems(sub, value[key], f"{path}.{key}")
        if isinstance(schema.get("additionalProperties"), dict):
            for key, item in value.items():
                if key not in schema.get("properties", {}):
                    found += problems(schema["additionalProperties"], item, f"{path}.{key}")
    return found


def schema(name):
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def check(blob_name, blob):
    name = blob_name.split(".")[0]
    found = problems(schema(name), blob, name)
    assert not found, f"{blob_name} no longer matches packages/dashboard-ui/src/schemas: " + "; ".join(found[:8])


@pytest.fixture(scope="module")
def built():
    return blob_fixtures.fixtures()


def test_every_published_blob_has_a_schema():
    from dashboard import page
    names = {"airo": json.loads((blob_fixtures.REPO / "dashboards/airo/web/demo/manifest.json").read_text())["blobs"],
             "eeai": page.manifest(blob_fixtures.REPO / "dashboards/eeai/eeai/web")["blobs"],
             "rsi": page.manifest(blob_fixtures.REPO / "dashboards/rsi/rsi_dashboard/web")["blobs"]}
    assert names["rsi"] == ["SURVEY"] and names["eeai"] == ["EEAI"] and len(names["airo"]) == 13
    published = sorted(name for blobs in names.values() for name in blobs)
    assert sorted(p.name.removesuffix(".schema.json") for p in SCHEMAS.glob("*.schema.json")) == published


def test_rsi_builds_match_the_survey_schema(built):
    """The empty page, the synthetic preview, and real run folders (a legacy
    run, paired runs, the October delivery) through `python -m rsi_dashboard`."""
    blobs = {name: blob for name, blob in built.items() if name.startswith("SURVEY.")}
    assert set(blobs) == {"SURVEY.empty", "SURVEY.synthetic", "SURVEY.history"}
    for name, blob in blobs.items():
        check(name, blob)
    history = blobs["SURVEY.history"]
    assert [run["web_access"] for run in history["runs"]] == ["full-web", "legacy", "full-web", "fri-blocked", "full-web", "fri-blocked"]
    assert history["runs"][0]["method"] and "question_rationales" in history["runs"][0]["models"][0]
    assert blobs["SURVEY.empty"]["runs"] == [] and blobs["SURVEY.synthetic"]["synthetic"] is True


def test_eeai_builds_match_the_eeai_schema(built):
    """`python -m eeai build` over synthetic runs, and the build with no runs."""
    check("EEAI.synthetic", built["EEAI.synthetic"])
    check("EEAI.empty", built["EEAI.empty"])
    assert built["EEAI.synthetic"]["latest"]["models"] == ["Model A", "Model B"]
    assert built["EEAI.empty"]["latest"] is None


def test_airo_page_blobs_match_their_schemas():
    """The thirteen blobs of AIRO's tracked page, which CI's reproduce job
    proves is what `redlines build` + `assemble` write."""
    blobs = blob_fixtures.airo_blobs()
    assert len(blobs) == 13
    for name, blob in blobs.items():
        check(name, blob)


@pytest.mark.parametrize("name", blob_fixtures.TRACKED)
def test_tracked_fixture_matches_its_schema(name):
    """What the TypeScript tests read is still a blob the schema accepts."""
    check(name, json.loads((blob_fixtures.FIXTURES / f"{name}.json").read_text(encoding="utf-8")))


def test_tracked_fixtures_are_the_listed_ones():
    assert sorted(p.stem for p in blob_fixtures.FIXTURES.glob("*.json")) == sorted(blob_fixtures.TRACKED)


def test_a_drifted_builder_fails_with_the_field_named(built):
    """The check has teeth: each kind of drift is caught and located."""
    survey = copy.deepcopy(built["SURVEY.history"])
    survey["runs"][2]["models"][0]["answers"]["Q3.2"]["probability"] = "40"
    del survey["sections"][0]["questions"][0]["prompt"]
    survey["synthetic"] = 0
    assert problems(schema("SURVEY"), survey, "SURVEY") == [
        "SURVEY.sections[0].questions[0].prompt: missing",
        "SURVEY.runs[2].models[0].answers.Q3.2.probability: expected number, got str",
        "SURVEY.synthetic: expected boolean, got int",
    ]
    eeai = copy.deepcopy(built["EEAI.synthetic"])
    eeai["questions"] = {"gdp": eeai["questions"][0]}
    assert problems(schema("EEAI"), eeai, "EEAI") == ["EEAI.questions: expected array, got dict"]
    assert problems({"type": "number"}, float("nan"), "x") == ["x: expected number, got float"]
    assert problems({"type": "number"}, True, "x") == ["x: expected number, got bool"]
    assert problems({"anyOf": [{"type": "string"}, {"type": "null"}]}, 3, "x")[0].startswith("x: matches none of 2 shapes")
    assert problems({"enum": ["a", 1]}, True, "x") == ["x: expected one of ['a', 1], got True"]
    with pytest.raises(ValueError, match="does not know"):
        problems({"type": "string", "pattern": "^a"}, "a", "x")


def test_october_rationales_are_keyed_by_prompt_as_the_real_delivery_is(built):
    """The published October run carries question -> prompt -> text. A list
    per question, which the schema once described, is drift."""
    survey = copy.deepcopy(built["SURVEY.history"])
    for model in survey["runs"][0]["models"]:
        assert "rationales" not in model
        for by_prompt in model["question_rationales"].values():
            assert sorted(by_prompt) == ["critical", "independent", "none", "recent", "two-step"]
            assert all(type(text) is str for text in by_prompt.values())
    assert all("question_rationales" not in model for run in survey["runs"][1:] for model in run["models"])
    survey["runs"][0]["models"][0]["question_rationales"]["Q1.1"] = ["one", "two"]
    survey["runs"][0]["models"][1]["question_rationales"]["Q1.2"]["none"] = ["one"]
    assert problems(schema("SURVEY"), survey, "SURVEY") == [
        "SURVEY.runs[0].models[0].question_rationales.Q1.1: expected object, got list",
        "SURVEY.runs[0].models[1].question_rationales.Q1.2.none: expected string, got list",
    ]


def test_a_new_field_is_not_drift(built):
    """Objects are open: a builder may add a key without breaking the page."""
    survey = copy.deepcopy(built["SURVEY.history"])
    survey["added_later"] = {"anything": 1}
    survey["runs"][0]["panel_snapshot"] = "2026-11-20"
    check("SURVEY.extended", survey)
