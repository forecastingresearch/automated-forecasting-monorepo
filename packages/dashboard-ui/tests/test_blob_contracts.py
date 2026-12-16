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
    run, historical paired runs, a sees-last-forecast run with summary, and the
    October delivery) through `python -m rsi_dashboard`."""
    blobs = {name: blob for name, blob in built.items() if name.startswith("SURVEY.")}
    assert set(blobs) == {"SURVEY.empty", "SURVEY.synthetic", "SURVEY.history"}
    for name, blob in blobs.items():
        check(name, blob)
    history = blobs["SURVEY.history"]
    assert [run["web_access"] for run in history["runs"]] == [
        "full-web", "legacy", "full-web", "fri-blocked", "full-web", "fri-blocked", "sees-last-forecast",
    ]
    assert history["runs"][0]["method"] and "question_rationales" in history["runs"][0]["models"][0]
    assert history["runs"][-1]["weekly_summary"]["headline"]
    assert blobs["SURVEY.synthetic"]["runs"][0]["weekly_summary"]["headline"]
    assert blobs["SURVEY.empty"]["runs"] == [] and blobs["SURVEY.synthetic"]["synthetic"] is True


def test_eeai_builds_match_the_eeai_schema(built):
    """`python -m eeai build` over synthetic runs, and the build with no runs."""
    check("EEAI.synthetic", built["EEAI.synthetic"])
    check("EEAI.empty", built["EEAI.empty"])
    assert built["EEAI.synthetic"]["latest"]["models"] == ["Model A", "Model B"]
    assert built["EEAI.empty"]["latest"] is None


def test_eeai_detailed_forecast_matches_the_eeai_schema(built):
    """The same build with a composed run, whose simulation fills GDP growth's `detailed` field."""
    pytest.importorskip("numpy")
    check("EEAI.composed", built["EEAI.composed"])
    gdp = next(q for q in built["EEAI.composed"]["questions"] if q["id"] == "gdp_growth")
    assert gdp["detailed"]["ensemble"]["2030"]["unconditional"]["p50"]
    broken = copy.deepcopy(built["EEAI.composed"])
    next(q for q in broken["questions"] if q["id"] == "gdp_growth")["detailed"]["years"] = None
    assert problems(schema("EEAI"), broken, "EEAI")


def test_airo_page_blobs_match_their_schemas():
    """The thirteen blobs of AIRO's tracked page, which CI's reproduce job
    proves is what `redlines build` + `assemble` write."""
    blobs = blob_fixtures.airo_blobs()
    assert len(blobs) == 13
    for name, blob in blobs.items():
        check(name, blob)


def test_airo_builds_over_a_complete_run_match_their_schemas(built):
    """The eight blobs a run changes, from the real builders over tracked rows
    re-stamped as one complete reading of the current instrument: the lists
    the tracked page leaves empty (models, series, rows, calls) are filled."""
    blobs = {name: blob for name, blob in built.items() if name.endswith(".current")}
    assert set(blobs) == {f"{name}.current" for name in blob_fixtures.AIRO_LIVE} and len(blobs) == 8
    for name, blob in blobs.items():
        check(name, blob)
    assert [s["date"] for s in blobs["TIMELINE.current"]["snapshots"]] == [blob_fixtures.AIRO_DAY]
    assert len(blobs["GRAPH1.current"]["models"]) == 4 and blobs["GRAPH1.current"]["instrumentInfo"]["available"] is True
    assert blobs["DATABANK.current"]["rows"] and blobs["CONDITIONAL.current"]["questions"] and blobs["RATIONALES.current"]["calls"]
    assert all(s["causes"] for h in blobs["GRAPH2.current"]["byHorizon"].values() for s in h["legs"].values())
    assert blobs["METHOD.current"]["today"] == blob_fixtures.AIRO_DAY


def differences(a, b, path):
    """Where two JSON values differ, numbers compared to four significant figures."""
    if isinstance(a, bool) or isinstance(b, bool) or not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        if type(a) is not type(b):
            return [f"{path}: {type(a).__name__} vs {type(b).__name__}"]
    if isinstance(a, dict):
        return ([f"{path}.{key}: on one side only" for key in sorted(set(a) ^ set(b))]
                + [d for key in a if key in b for d in differences(a[key], b[key], f"{path}.{key}")])
    if isinstance(a, list):
        if len(a) != len(b):
            return [f"{path}: {len(a)} vs {len(b)} items"]
        return [d for index, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{path}[{index}]")]
    if isinstance(a, (int, float)) and not isinstance(a, bool):
        return [] if abs(a - b) <= 1e-4 * max(abs(a), abs(b)) else [f"{path}: {a} vs {b}"]
    return [] if a == b else [f"{path}: {a!r} vs {b!r}"]


def test_airo_fixtures_are_what_the_builders_make(built):
    """The tracked AIRO fixtures are the builders' output, so the page tests
    cannot drift from the pipeline. Byte for byte on Python 3.12 and later,
    where `redlines build` is pinned (CI's reproduce job); 3.11 sums floats
    differently and rounds one expected-deaths figure a digit apart, so there
    the values are compared to four significant figures."""
    for name in blob_fixtures.AIRO_LIVE:
        tracked = (blob_fixtures.FIXTURES / f"{name}.current.json").read_text(encoding="utf-8")
        made = built[f"{name}.current"]
        hint = f"rerun packages/dashboard-ui/tests/blob_fixtures.py ({name})"
        assert differences(json.loads(tracked), made, name) == [], hint
        if sys.version_info >= (3, 12):
            assert tracked == blob_fixtures.text(made), hint


def test_the_fixture_comparison_has_teeth():
    assert differences({"a": [1.0, {"b": "x"}]}, {"a": [1.00001, {"b": "x"}]}, "v") == []
    assert differences({"a": [1.0, 2]}, {"a": [1.1, 2]}, "v") == ["v.a[0]: 1.0 vs 1.1"]
    assert differences({"a": 1, "b": None}, {"a": True, "c": None}, "v") == ["v.b: on one side only", "v.c: on one side only", "v.a: int vs bool"]
    assert differences([1], [1, 2], "v") == ["v: 1 vs 2 items"]
    assert differences({"a": "x"}, {"a": "y"}, "v") == ["v.a: 'x' vs 'y'"]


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
    timeline = copy.deepcopy(built["TIMELINE.current"])
    timeline["questions"][0]["series"][0]["ps"]["2030"] = ["1.5"]
    del timeline["snapshots"][0]["date"]
    assert problems(schema("TIMELINE"), timeline, "TIMELINE") == [
        "TIMELINE.snapshots[0].date: missing",
        "TIMELINE.questions[0].series[0].ps.2030[0]: matches none of 2 shapes (TIMELINE.questions[0].series[0].ps.2030[0]: expected number, got str; TIMELINE.questions[0].series[0].ps.2030[0]: expected null, got str)",
    ]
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
