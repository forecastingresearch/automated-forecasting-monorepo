"""fri_forecaster.refusals: a refused lab is averaged over what it finished, or dropped and the rest reweighted."""
import json

import pytest

from fri_forecaster import harness, panel, refusals

ECI = {"Opus 9": 175.0, "GPT-9": 174.0, "Gemini 9": 170.0, "Muse 9": 160.0}
LAB = {"Opus 9": "Anthropic", "GPT-9": "OpenAI", "Gemini 9": "Google", "Muse 9": "Meta"}


def provenance(labels=tuple(ECI), k=4, **extra):
    weights = panel.eci_weights([ECI[x] for x in labels], half_life=5.0)
    return {"set": "eci_top4_1perlab", "rule": panel.RULE_LAB, "k": k, "snapshot": "2026-12-20",
            "weighting": {"method": "eci_gap_exp", "half_life": 5.0},
            "members": [{"label": x, "model": f"lab/{x}", "epoch_name": f"Full {x}", "lab": LAB[x], "eci": ECI[x],
                         "rank": i + 1, "weight": round(w, 6)} for i, (x, w) in enumerate(zip(labels, weights))], **extra}


def result(*, refused=True, refusals=3, category="bio", answer=None, rc=0, fatal="3 replies in a row failed"):
    return {"rc": rc, "answer": answer or {}, "fatal": fatal, "usage": {
        "refused": refused, "refusals": refusals,
        "refusal_details": [{"stop_reason": "refusal", "stop_details_category": category}] * refusals}}


def refusal(label="Opus 9", **kw):
    return refusals.call_failure(result(**kw), model=f"lab/{label}", reason="no forecast")


OTHERS = ["GPT-9", "Gemini 9", "Muse 9"]


def test_one_refused_lab_is_dropped_and_the_rest_renormalized():
    before = provenance()
    after = refusals.settle(before, [("Opus 9", refusal())], OTHERS)
    assert [m["label"] for m in after["members"]] == OTHERS
    weights = {m["label"]: m["weight"] for m in after["members"]}
    assert sum(weights.values()) == pytest.approx(1, abs=2e-6)
    # Renormalizing the original weights, and the ECI rule over the three, are the same thing.
    original = {m["label"]: m["weight"] for m in before["members"]}
    left = sum(original[x] for x in OTHERS)
    assert weights == pytest.approx({x: original[x] / left for x in OTHERS}, abs=3e-6)
    assert list(weights.values()) == pytest.approx(panel.eci_weights([ECI[x] for x in OTHERS], half_life=5.0), abs=1e-6)
    assert after["dropped"] == {
        "label": "Opus 9", "name": "Full Opus 9", "model": "lab/Opus 9", "lab": "Anthropic", "eci": 175.0,
        "reason": "provider_refusal", "refusals": 3, "category": "bio",
        "original_weights": original, "final_weights": weights}
    assert after["k"] == 4 and "dropped" not in before and len(before["members"]) == 4   # the input is left alone
    refusals.verify(after)
    assert refusals.is_dropped(after, "Opus 9") and not refusals.is_dropped(after, "GPT-9")
    rows = [{"label": x} for x in ECI]
    assert [r["label"] for r in refusals.remaining(after, rows)] == OTHERS
    assert refusals.remaining(before, rows) == rows


def test_every_refused_call_of_the_lab_is_counted():
    failed = [("Opus 9", refusal(refusals=3)), ("Opus 9", refusal(refusals=2, category="cyber"))]
    dropped = refusals.settle(provenance(), failed, OTHERS)["dropped"]
    assert (dropped["refusals"], dropped["category"]) == (5, "bio, cyber")


def test_nothing_failed_changes_nothing():
    before = provenance()
    assert refusals.settle(before, [], list(ECI)) is before


@pytest.mark.parametrize("last", [
    result(refused=False),                       # refused along the way, then failed some other way
    result(rc="timeout"),
    result(refused=False, refusals=0),           # an API error, or invalid output
])
def test_a_call_that_did_not_end_refused_fails_as_before(last):
    exc = refusals.call_failure(last, model="lab/Opus 9", reason="no forecast", prefix="opus: ", error=ValueError)
    assert type(exc) is ValueError
    assert str(exc) == "opus: " + harness.format_call_failure(last, model="lab/Opus 9", reason="no forecast")
    with pytest.raises(ValueError) as raised:
        refusals.settle(provenance(), [("Opus 9", exc)], OTHERS)
    assert raised.value is exc


def test_a_model_that_recovered_and_submitted_was_not_stopped():
    assert not refusals.ended_refused(result(answer={"rationale": "done"}))
    assert not refusals.ended_refused(result(refused=False, refusals=2, answer={"rationale": "done"}))


def test_the_last_attempt_decides_and_every_attempt_is_counted():
    first, last = result(refusals=1), result(refusals=3)
    exc = refusals.call_failure(last, model="m", reason="r", usages=[first["usage"], last["usage"]])
    assert (exc.refusals, exc.category) == (4, "bio")


def test_a_refusal_beside_another_failure_fails_with_the_other():
    boom = TimeoutError("gone")
    with pytest.raises(TimeoutError):
        refusals.settle(provenance(), [("Opus 9", refusal()), ("GPT-9", boom)], ["Gemini 9", "Muse 9"])


def test_two_refused_labs_fail():
    with pytest.raises(panel.PanelError, match="refused 2 panel members"):
        refusals.settle(provenance(), [("Opus 9", refusal()), ("GPT-9", refusal("GPT-9"))], ["Gemini 9", "Muse 9"])


@pytest.mark.parametrize("prov", [
    provenance(tuple(ECI)[:3], missing_keys=[{"model": "x"}]),       # already short
    dict(provenance(), rule="one_per_family"),
    {},
    None,
])
def test_a_panel_that_is_not_full_and_eci_weighted_cannot_lose_a_member(prov):
    with pytest.raises(panel.PanelError, match="only a full, ECI-weighted panel"):
        refusals.settle(prov, [("Opus 9", refusal())], OTHERS)


def test_the_others_must_have_answered():
    with pytest.raises(panel.PanelError, match="Muse 9 did not answer in full"):
        refusals.settle(provenance(), [("Opus 9", refusal())], OTHERS[:2])


# Three calls; `long` alone asks the ladder, as AIRO's baseline prompt does.
ASKED = {"long": {("q", "2030"), ("q", "2100"), ("ladder", "2030")},
         "short": {("q", "2030"), ("q", "2100")}, "other": {("q", "2030"), ("q", "2100")}}


def finished(*calls, label="Opus 9", **changed):
    return {label: {c: changed.get(c, ASKED[c]) for c in calls}}


def settle(done, failed=None, answered=OTHERS):
    return refusals.settle(provenance(), failed or [("Opus 9", refusal())], answered, asked=ASKED, finished=done)


def test_a_refused_lab_that_finished_every_cell_is_kept_at_its_weight():
    before = provenance()
    after = settle(finished("long", "other"))
    assert after["members"] == before["members"] and not after.get("dropped")
    assert after["partial"] == {
        "label": "Opus 9", "name": "Full Opus 9", "model": "lab/Opus 9", "lab": "Anthropic", "eci": 175.0,
        "reason": "provider_refusal", "refusals": 3, "category": "bio",
        "refused_calls": ["short"], "averaged_calls": ["long", "other"]}
    refusals.verify(after)
    assert refusals.refused_calls(after) == ["short"] and refusals.refused_calls(before) == []
    assert not refusals.is_dropped(after, "Opus 9")
    assert refusals.warning(after) == {
        "model": "Full Opus 9",
        "refused_prompts": 1,
        "total_prompts": 3,
        "reasons": ["bio"],
        "provider": "Anthropic",
        "refused_calls": ["short"],
        "refusal_count": 3,
    }
    assert refusals.format_warning(refusals.warning(after)) == (
        "One model (Full Opus 9) refused 1 of its 3 prompts in the most recent run.")
    both = settle(finished("long"), [("Opus 9", refusal()), ("Opus 9", refusal(category="cyber"))])
    assert refusals.warning(both) == {
        "model": "Full Opus 9",
        "refused_prompts": 2,
        "total_prompts": 3,
        "reasons": ["bio", "cyber"],
        "provider": "Anthropic",
        "refused_calls": ["short", "other"],
        "refusal_count": 6,
    }
    assert refusals.format_warning(refusals.warning(both)) == (
        "One model (Full Opus 9) refused 2 of its 3 prompts in the most recent run.")


@pytest.mark.parametrize("done", [
    finished("short", "other"),                               # two of three calls, and no ladder
    finished("long", "other", long={("q", "2030"), ("ladder", "2030")}, other={("q", "2030")}),   # one horizon short
    finished(),
    {},
    None,
])
def test_one_cell_without_a_finished_forecast_drops_the_lab(done):
    after = settle(done)
    assert after["dropped"]["label"] == "Opus 9" and not after.get("partial")
    assert [m["label"] for m in after["members"]] == OTHERS


def test_cells_may_be_covered_by_different_calls():
    split = {"a": {("q", "2030"), ("ladder", "2030")}, "b": {("q", "2030"), ("q", "2100")}, "c": {("q", "2030")}}
    done = {"Opus 9": {"a": split["a"], "b": split["b"]}}
    after = refusals.settle(provenance(), [("Opus 9", refusal())], OTHERS, asked=split, finished=done)
    assert after["partial"]["averaged_calls"] == ["a", "b"] and after["partial"]["refused_calls"] == ["c"]


def test_a_partial_or_truncated_call_cannot_count_as_finished():
    # `long` missed ("q", "2100") even though `other` has it: truncated `long` is not finished, so the ladder is uncovered.
    truncated_long = finished("long", "other", long={("q", "2030"), ("ladder", "2030")})
    after = settle(truncated_long)
    assert after["dropped"]["label"] == "Opus 9" and not after.get("partial")
    # A refused call that saved partial cells before stopping is ignored, not averaged.
    partial_refused = finished("long", "other", "short", short={("q", "2030")})
    kept = settle(partial_refused)
    assert kept["partial"]["averaged_calls"] == ["long", "other"] and kept["partial"]["refused_calls"] == ["short"]
    # A non-refused truncated call alongside a refused one fails the run instead of being marked refused.
    truncated_other = finished("long", "other", other={("q", "2030")})
    with pytest.raises(panel.PanelError, match="2 call\\(s\\) unfinished .* but 1 refused"):
        settle(truncated_other)


def test_two_refused_labs_fail_even_when_both_could_be_kept():
    done = {**finished("long", "other"), **finished("long", "short", label="GPT-9")}
    with pytest.raises(panel.PanelError, match=r"refused 2 panel members .*\(Opus 9, GPT-9 did finish"):
        settle(done, [("Opus 9", refusal()), ("GPT-9", refusal("GPT-9"))], OTHERS[1:])
    with pytest.raises(panel.PanelError, match=r"\(Opus 9 did finish"):
        settle(finished("long", "other"), [("Opus 9", refusal()), ("GPT-9", refusal("GPT-9"))], OTHERS[1:])


def test_keeping_a_lab_forgives_nothing_else():
    with pytest.raises(panel.PanelError, match="Muse 9 did not answer in full"):
        settle(finished("long", "other"), answered=OTHERS[:2])
    with pytest.raises(TimeoutError):
        settle(finished("long", "other"), [("Opus 9", refusal()), ("Opus 9", TimeoutError("gone"))])
    with pytest.raises(panel.PanelError, match="only a full, ECI-weighted panel"):
        refusals.settle(provenance(tuple(ECI)[:3]), [("Opus 9", refusal())], OTHERS[:2], asked=ASKED, finished=finished("long"))


@pytest.mark.parametrize("change", [
    {"averaged_calls": []}, {"refused_calls": []}, {"averaged_calls": ["long", "short"]}, {"averaged_calls": ["long", "long"]},
    {"label": "Nobody"}, {"name": "Other Name"}, {"model": "lab/Other"}, {"eci": 170.0}, {"reason": "timeout"},
    {"refusals": 0}, {"refusals": -1}, {"refusals": True}, {"extra": 1},
])
def test_verify_rejects_a_partial_record_that_does_not_follow(change):
    after = settle(finished("long", "other"))
    with pytest.raises(ValueError):
        refusals.verify(dict(after, partial={**after["partial"], **change}))


def test_verify_rejects_a_kept_lab_at_another_weight_or_beside_a_drop():
    after = settle(finished("long", "other"))
    lighter = json.loads(json.dumps(after))
    lighter["members"][0]["weight"] = 0.2
    with pytest.raises(ValueError, match="do not follow"):
        refusals.verify(lighter)
    with pytest.raises(ValueError):
        refusals.verify(dict(refusals.drop(provenance(), "GPT-9"), partial=after["partial"]))
    with pytest.raises(panel.PanelError, match="already refused in"):
        refusals.drop(after, "GPT-9")


def test_a_second_drop_is_refused():
    once = refusals.drop(provenance(), "Opus 9")
    with pytest.raises(panel.PanelError, match="already dropped"):
        refusals.drop(once, "GPT-9")


def test_verify_rejects_a_record_that_does_not_follow():
    refusals.verify(provenance())
    after = refusals.drop(provenance(), "Opus 9", refusals=3, category="bio")
    bad_weight = json.loads(json.dumps(after))
    bad_weight["members"][0]["weight"] = 0.4
    with pytest.raises(ValueError, match="do not follow"):
        refusals.verify(bad_weight)
    with pytest.raises(ValueError, match="invalid record"):
        refusals.verify(dict(after, dropped={"label": "Opus 9"}))


def test_the_page_warning():
    assert not hasattr(refusals, "notice")
    assert refusals.warning(provenance()) is None
    assert refusals.warning(None) is None
    assert refusals.warnings([provenance(), None]) == []

    # Dropped single-prompt model with unknown category -> honest empty reasons list.
    dropped_unknown = refusals.drop(provenance(), "Opus 9")
    assert refusals.warning(dropped_unknown) == {
        "model": "Full Opus 9",
        "refused_prompts": 1,
        "total_prompts": 1,
        "reasons": [],
        "provider": "Anthropic",
        "refusal_count": 1,
    }
    assert refusals.format_warning(refusals.warning(dropped_unknown)) == (
        "One model (Full Opus 9) refused 1 of its 1 prompts in the most recent run.")

    # Dropped multi-prompt model tracks exact refused vs asked calls and scopes by view calls.
    dropped_multi = settle(finished("short", "other"))
    assert dropped_multi["dropped"]["refused_calls"] == ["long"]
    assert dropped_multi["dropped"]["asked_calls"] == ["long", "short", "other"]
    refusals.verify(dropped_multi)
    assert refusals.warning(dropped_multi, calls={"long", "short", "other"}) == {
        "model": "Full Opus 9",
        "refused_prompts": 1,
        "total_prompts": 3,
        "reasons": ["bio"],
        "provider": "Anthropic",
        "refused_calls": ["long"],
        "refusal_count": 3,
    }
    assert refusals.warning(dropped_multi, calls={"long"}) == {
        "model": "Full Opus 9",
        "refused_prompts": 1,
        "total_prompts": 1,
        "reasons": ["bio"],
        "provider": "Anthropic",
        "refusal_count": 3,
    }

    # Merging across multiple panels: distinct models stay separate; same model combines without duplicate.
    opus_drop = refusals.drop(provenance(), "Opus 9", refusals=3, category="bio")
    gpt_drop = refusals.drop(provenance(), "GPT-9", refusals=2, category="content_filter")
    opus_drop_2 = refusals.drop(provenance(), "Opus 9", refusals=1, category="cyber, unknown")
    assert refusals.warnings([opus_drop, gpt_drop]) == [
        {"model": "Full Opus 9", "refused_prompts": 1, "total_prompts": 1,
         "reasons": ["bio"], "provider": "Anthropic", "refusal_count": 3},
        {"model": "Full GPT-9", "refused_prompts": 1, "total_prompts": 1,
         "reasons": ["content_filter"], "provider": "OpenAI", "refusal_count": 2},
    ]
    assert refusals.warnings([opus_drop, opus_drop_2]) == [
        {"model": "Full Opus 9", "refused_prompts": 2, "total_prompts": 2,
         "reasons": ["bio", "cyber"], "provider": "Anthropic", "refusal_count": 4},
    ]

    # Provider stop_details_explanation flows through safely and verifies cleanly.
    res = result(refusals=1, category="bio")
    res["usage"]["refusal_details"][0]["stop_details_explanation"] = "Blocked by\tbio safety policy\n"
    exc = refusals.call_failure(res, model="lab/Opus 9", reason="no forecast")
    after = refusals.settle(provenance(), [("Opus 9", exc)], OTHERS)
    refusals.verify(after)
    assert refusals.warning(after)["reasons"] == ["bio", "Blocked by bio safety policy"]

    # Tampered drop call lists fail verify().
    with pytest.raises(ValueError):
        refusals.verify(dict(dropped_multi, dropped={**dropped_multi["dropped"], "refused_calls": ["missing"]}))


def message(reason="stop", **extra):
    return json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": reason, **extra}})


def test_a_saved_call_is_judged_on_its_newest_attempt(tmp_path):
    with pytest.raises(FileNotFoundError):
        refusals.saved_result(tmp_path)
    refused = message("error", rawStopReason="refusal", errorMessage="refused")
    for n, lines in ((2, [message(), refused]), (10, [refused, refused])):
        d = tmp_path / f"attempt-{n}"
        d.mkdir()
        (d / "events.jsonl").write_text("\n".join(lines) + "\n")
        (d / "fatal.json").write_text(json.dumps({"error": f"attempt {n} stopped"}))
    saved = refusals.saved_result(tmp_path)
    assert (saved["fatal"], saved["usage"]["refusals"]) == ("attempt 10 stopped", 2)
    assert refusals.ended_refused(saved)
    (tmp_path / "attempt-10" / "fatal.json").unlink()      # it may have timed out: nothing says the refusal stopped it
    assert not refusals.ended_refused(refusals.saved_result(tmp_path))
    (tmp_path / "attempt-10" / "final.json").write_text(json.dumps({"answer": {"rationale": "done"}}))
    assert not refusals.ended_refused(refusals.saved_result(tmp_path))
