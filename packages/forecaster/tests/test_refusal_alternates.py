# packages/forecaster/tests/test_refusal_alternates.py
"""Who may answer for a panel member whose provider refused the call, and how
a refusal is told from every other failure. No model is called."""
import json
import unittest

from fri_forecaster import harness, panel


def _row(name, model):
    return {"key": name.lower().replace(" ", "-"), "family": name, "label": name, "model": model, "epoch_name": name}


TABLE = [_row("Claude Alpha 3", "anthropic/alpha-3"), _row("Claude Beta 2", "anthropic/beta-2"),
         _row("Claude Alpha 2", "anthropic/alpha-2"), _row("Claude Alpha 1", "anthropic/alpha-1"),
         _row("GPT-Z", "openai/responses/gpt-z"), _row("Claude Routed", "openrouter/anthropic/routed")]
RANKED = [{"model": name, "eci": eci, "rank": i, "organization": org} for i, (name, eci, org) in enumerate([
    ("Claude Alpha 3", 175.0, "Anthropic"), ("GPT-Z", 174.0, "OpenAI"), ("Claude Unlisted", 173.0, "Anthropic"),
    ("Claude Routed", 172.5, "Anthropic"), ("Claude Beta 2", 172.0, "Anthropic"), ("Claude Alpha 2", 168.0, "Anthropic"),
    ("Claude Alpha 1", 160.0, "Anthropic")], 1)]


def _member(name, lab, **extra):
    row = next(m for m in TABLE if m["epoch_name"] == name)
    record = next(r for r in RANKED if r["model"] == name)
    return {**row, "lab": lab, "eci": record["eci"], "rank": record["rank"], **extra}


class TestAlternates(unittest.TestCase):
    def setUp(self):
        self.lab = panel._record_lab(RANKED[0], TABLE[0])
        self.members = [_member("Claude Alpha 3", self.lab), _member("GPT-Z", panel._record_lab(RANKED[1], TABLE[4]))]

    def test_the_labs_next_runnable_models_in_eci_order(self):
        out = panel.refusal_alternates(self.members, RANKED, TABLE)
        # Not the other lab's, not the one with no row, not the one OpenRouter serves, and two at most.
        self.assertEqual([m["label"] for m in out["anthropic/alpha-3"]], ["Claude Beta 2", "Claude Alpha 2"])
        self.assertEqual(out["openai/responses/gpt-z"], [])
        first = out["anthropic/alpha-3"][0]
        self.assertEqual((first["eci"], first["rank"], first["lab"], first["pi_model"], first["reasoning"]),
                         (172.0, 5, self.lab, "anthropic/beta-2", "max"))
        self.assertNotIn("weight", first)

    def test_a_substitute_is_weighted_by_its_own_eci(self):
        provenance = {"weighting": {"half_life": 5.0},
                      "members": [{"label": m["label"], "model": m["model"], "eci": m["eci"], "weight": w}
                                  for m, w in zip(self.members, panel.eci_weights([175.0, 174.0]))]}
        self.assertEqual(panel.member_weights(self.members, provenance), panel.eci_weights([175.0, 174.0]))
        alt = panel.refusal_alternates(self.members, RANKED, TABLE)["anthropic/alpha-3"][0]
        self.assertEqual(panel.member_weights([alt, self.members[1]], provenance), panel.eci_weights([172.0, 174.0]))

    def test_the_record_names_both_models_and_the_reason(self):
        alt = panel.refusal_alternates(self.members, RANKED, TABLE)["anthropic/alpha-3"][0]
        refusals = [harness.refusal_entry("anthropic/alpha-3", {"refusals": 3})]
        note = panel.substitution(self.members[0], alt, refusals)
        self.assertEqual((note["reason"], note["refused"]["label"], note["seated"]["label"], note["refusals"]),
                         ("provider_refusal", "Claude Alpha 3", "Claude Beta 2", refusals))
        self.assertEqual(json.loads(json.dumps(note)), note)
        self.assertEqual(panel.substitute_label(alt, self.members[0]), "Claude Beta 2 (for Claude Alpha 3)")


class TestRefusedCall(unittest.TestCase):
    def test_only_a_call_whose_last_reply_was_refused_ended_refused(self):
        self.assertTrue(harness.ended_refused({"usage": {"refusals": 3, "refused": True}}))
        for result in ({"usage": {"refusals": 2, "refused": False, "api_error": "overloaded"}},   # got past them
                       {"usage": {"api_error": "invalid x-api-key"}}, {"usage": {"refused": "yes"}}, {}, None):
            self.assertFalse(harness.ended_refused(result), result)

    def test_an_entry_adds_up_the_refusals_of_a_models_calls(self):
        bio = {"refusals": 3, "refusal_details": [{"stop_reason": "refusal", "stop_details_category": "bio"}] * 3}
        self.assertEqual(harness.refusal_entry("lab/m", bio, {"refused": True}),
                         {"model": "lab/m", "replies": 4, "categories": ["bio"]})

    def test_a_reply_another_model_served_is_counted_under_the_model_that_served_it(self):
        def reply(**kw):
            return json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse", **kw}})
        _, usage = harness.parse_events([reply(), reply(responseModel="lab-older"), reply(responseModel="lab-older")])
        self.assertEqual(usage["served_models"], {"lab-older": 2})
        self.assertNotIn("served_models", harness.parse_events([reply()])[1])


if __name__ == "__main__":
    unittest.main()
