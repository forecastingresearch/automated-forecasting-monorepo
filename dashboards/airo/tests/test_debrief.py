"""Historical debrief export (redlines/export.py): question- and group-level entries."""
import json
import unittest

from redlines import export


class DebriefExport(unittest.TestCase):
    def _row(self, debrief, **over):
        r = {"elicited_at": "2026-09-16T17:00:00", "run_id": "r", "protocol": "p", "label": "M",
             "model": "m/x", "run_date": "2026-09-16", "call_id": "c1", "debrief": debrief,
             "debrief_status": {"complete": True, "problems": []}}
        r.update(over)
        return r

    def test_question_and_group_entries_both_export(self):
        per_q = self._row({"ladder:cyber:1B:deaths": {"rationale": "why", "key_sources": [{"url": "u", "contribution": "c"}],
                                               "weakest_link": "w"},
                           "extinction:ai": {"rationale": "why2", "key_sources": [], "weakest_link": "w2"},
                           "disempowerment": {"rationale": "why3", "key_sources": [], "weakest_link": "w3"}})
        per_g = self._row({"cyber": {"pathway": "path", "base_rate": "b", "key_sources": [],
                                     "compelling_arguments": [{"claim": "x"}]}}, call_id="c0")
        lines = {(l["call_id"], l["key"]): l for l in export._debrief_lines([per_q, per_g, per_q])}
        self.assertEqual(len(lines), 4)
        q = lines[("c1", "ladder:cyber:1B:deaths")]
        self.assertEqual((q["group"], q["question_id"], q["rationale"], q["weakest_link"]),
                         ("cyber", "ladder:cyber:1B:deaths", "why", "w"))
        self.assertEqual(lines[("c1", "extinction:ai")]["group"], "crosscutting")
        self.assertEqual(lines[("c1", "disempowerment")]["group"], "crosscutting")
        g = lines[("c0", "cyber")]
        self.assertEqual((g["group"], g["question_id"], g["pathway"], g["rationale"]), ("cyber", "", "path", ""))
        self.assertEqual(json.loads(g["compelling_arguments"]), [{"claim": "x"}])
        for l in lines.values():
            self.assertEqual(sorted(l), sorted(export.DEBRIEF_COLUMNS))


if __name__ == "__main__":
    unittest.main()
