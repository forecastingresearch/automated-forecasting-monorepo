#!/usr/bin/env python3
"""Audit a complete, dated launch snapshot without changing it.

By default the airo experiment alone (the headline series and the policy and
capability panels: redlines/experiments.py, experiments/airo.toml), which is
what the scheduled run elicits since the axes instruments left the schedule
on 2026-09-14. --experiments audits others, e.g. --experiments
airo,axes,paperaxes for a date on which all three were run. Each experiment's
published conditions are audited in its scenario set's log: the pooled ones
make the grid, the rest are warnings when missing or defective.

Since the split schedule of 2026-12 (redlines/experiments.py) a condition may
ask a SCOPE -- some of the questions, with no scenario -- in place of the
whole survey. Each condition is audited against what its rows say its calls
asked (`scope`; no stamp is the whole survey, which is every earlier date):
its own questions, its own prompt, its own hash. The date is complete when
every pooled condition is complete for what it asked, so a front-page date
passes without the questions it did not ask and a full-survey date without
scenarios from the prompts that asked the headline alone.

A call is also held to the schedule (`scheduled_scope`): it must have asked
at least what redlines.experiments.scope_on says its date owes. The whole
survey covers every scope, and a scope covers another when it asks all of its
questions. So a full-survey day whose baseline asked only the front page
fails, rather than passing as a complete front-page day while the panels
below wait four more weeks; a call that asked more than its date owes (a run
by hand with --scope full, and every run from before the split, which all
asked the whole survey) passes.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date
import hashlib
import importlib.util
import json
import math
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from redlines import eci, experiments, registry, workspace_mode
from redlines.conditional import HORIZON_2035_SINCE, PROTOCOL_LINEAGE, SELF_LOOKUP_GUARD_SINCE
from redlines.instrument import CURRENT_INSTRUMENT, counting_windows
from redlines.logs import iter_rows, log_files
from redlines.registry import LEGACY_PANEL_RULE, LEGACY_PANEL_SET, PANEL_RULE, PANEL_SET, panel as select_panel
from redlines.superseded import is_superseded
from fri_forecaster import panel as forecaster_panel, refusals  # noqa: E402  (on sys.path via redlines.eci)


def recorded_scopes(rows, exp, conditions, run_day):
    """{condition id: the scope its rows that day say its calls asked}. A
    condition with no row is taken at what the schedule asks of it that day
    (its missing calls fail the grid either way). Mixed or unknown stamps
    raise ValueError."""
    out = {}
    for cid, c in conditions.items():
        scopes = {r.get('scope') or experiments.FULL for r in rows if (r.get('condition') or 'none') == cid}
        if len(scopes) > 1:
            raise ValueError(f'Mixed scopes for {cid}: {sorted(scopes)}')
        scope = scopes.pop() if scopes else experiments.scope_on(exp, c, run_day)
        if scope != experiments.FULL and scope not in exp['scopes']:
            raise ValueError(f'Unknown scope {scope!r} for {cid}')
        out[cid] = scope
    return out


def historical_inputs(rows, policies, conditions, run_day, exp=None, scopes=None):
    """Reconstruct dated inputs; saved hashes remain checks, never substitutes.

    The current instrument is still rendered and compared byte-for-byte with
    retained prompts. Unsupported historical changes fail closed. Search is
    the only condition setting recovered by enumeration, using its exact hash.
    """
    stamps = {(r.get('panel', {}) or {}).get('snapshot') for r in rows}
    sizes = {(r.get('panel', {}) or {}).get('k') for r in rows}
    sets = {(r.get('panel', {}) or {}).get('set') for r in rows}
    if len(stamps) != 1 or None in stamps or len(sizes) != 1 or len(sets) != 1 or not (sets <= {LEGACY_PANEL_SET, PANEL_SET}):
        raise ValueError('Missing, mixed or unsupported recorded panel provenance')
    panel_set = sets.pop()
    day = date.fromisoformat(stamps.pop())
    k = sizes.pop()
    if type(k) is not int or not 1 <= k <= 100 or day > run_day:
        raise ValueError('Invalid recorded panel size or snapshot date')
    snapshot = eci.snapshot_path(day)
    if not snapshot.is_file():
        raise ValueError(f'Missing recorded Epoch snapshot: {snapshot.name}')
    if panel_set == PANEL_SET:
        ranked = eci.ranked(snapshot)
        ideal = forecaster_panel.rule_b_roster(ranked, k, table=registry._panel_rows())
        by_epoch = {m['epoch_name']: m for m in registry.MODELS}
        ideal_eci_by_label = {
            by_epoch[r['model']]['label']: float(r['eci'])
            for r, _ in ideal if r['model'] in by_epoch
        }
        recorded_members_sets = {
            tuple((m.get('label'), m.get('eci'), m.get('weight')) for m in ((r.get('panel') or {}).get('members') or ()))
            for r in rows
        }
        if len(recorded_members_sets) != 1 or len({json.dumps([r['panel'].get(k) for k in ('dropped', 'partial')], sort_keys=True) for r in rows}) != 1:
            raise ValueError('Mixed recorded Rule B panel members')
        # A member its provider refused, dropped or kept on its finished
        # prompts: the record must follow from the full panel, and the full
        # panel from the snapshot.
        dropped = rows[0]['panel'].get('dropped')
        refusals.verify(rows[0]['panel'])
        if dropped and (dropped['label'] not in ideal_eci_by_label
                        or abs(float(dropped['eci']) - ideal_eci_by_label[dropped['label']]) > 1e-6):
            raise ValueError('The dropped panel member disagrees with snapshot top-k roster')
        recorded_members = recorded_members_sets.pop()
        if recorded_members:
            labels = {lbl for lbl, _, _ in recorded_members}
            if (len(labels) != len(recorded_members)
                    or not (1 <= len(labels) <= k)
                    or not (labels <= set(ideal_eci_by_label))):
                raise ValueError('Recorded Rule B panel members disagree with snapshot top-k roster')
            snapshot_ecis = []
            for lbl, recorded_eci, _ in recorded_members:
                expected_eci = ideal_eci_by_label[lbl]
                if (recorded_eci is None
                        or isinstance(recorded_eci, bool)
                        or not isinstance(recorded_eci, (int, float))
                        or not math.isfinite(recorded_eci)
                        or abs(float(recorded_eci) - expected_eci) > 1e-6):
                    raise ValueError(f'Recorded Rule B ECI score disagrees with snapshot for {lbl}')
                snapshot_ecis.append(expected_eci)
            expected_ws = forecaster_panel.eci_weights(snapshot_ecis, half_life=registry.ECI_WEIGHT_HALF_LIFE)
            for (_, _, recorded_w), expected_w in zip(recorded_members, expected_ws):
                if (recorded_w is None
                        or isinstance(recorded_w, bool)
                        or not isinstance(recorded_w, (int, float))
                        or not math.isfinite(recorded_w)
                        or abs(float(recorded_w) - expected_w) > 1e-4):
                    raise ValueError('Recorded Rule B weights disagree with H=5 ECI weights')
        else:
            members = select_panel(k, (day, snapshot), rule=PANEL_RULE)
            if len(members) != k:
                raise ValueError('Recorded panel cannot be reconstructed completely')
            labels = {m['label'] for m, _ in members}
    else:
        members = select_panel(k, (day, snapshot), rule=LEGACY_PANEL_RULE)
        if len(members) != k:
            raise ValueError('Recorded panel cannot be reconstructed completely')
        labels = {m['label'] for m, _ in members}

    # Regenerate the moving ECI input in memory, without overwriting today's
    # scenario files or changing any recorded forecast/prompt.
    if policies.get('slug') in ('combined', 'eciself', 'eciself6mo'):
        import make_eci_self_conditions as ecs
        months = None if policies['slug'] == 'eciself' else 6
        # The panel index and prompt history can have different vintages in
        # older runs. Read the explicitly dated Epoch source in each retained
        # prompt, then independently rebuild it from the archived CSV.
        prompt_days = set()
        # A scoped call asked no scenario, so its prompt quotes no Epoch
        # history; the whole-survey calls' prompts name the vintage.
        whole = [r for r in rows if not r.get('scope')]
        for row in whole:
            text = row.get('survey_md') if row.get('execution_mode') == 'workspace' else row.get('prompt')
            if text:
                found = re.findall(r'All scores here are on the scale as published by Epoch on (\d{4}-\d{2}-\d{2})\.', text)
                if len(found) != 1:
                    raise ValueError('Missing or ambiguous Epoch date in retained prompt')
                prompt_days.add(found[0])
        if whole and len(prompt_days) != 1:
            raise ValueError('Missing or mixed Epoch prompt snapshots')
        # A date on which no call asked the whole survey has no scenario to
        # rebuild: the set stands as it is, and a whole-survey call the
        # schedule owed that day still fails the grid.
        prompt_snapshot = None
        if whole:
            prompt_day = date.fromisoformat(prompt_days.pop())
            prompt_snapshot = eci.snapshot_path(prompt_day)
            if prompt_day > run_day or not prompt_snapshot.is_file():
                raise ValueError('Missing or future recorded Epoch prompt snapshot')
            cap = ecs.build(months=months, snapshot=(prompt_day, prompt_snapshot))
            if policies['slug'] == 'combined':
                import make_combined_conditions as combined
                historical = combined.build(capability=cap)
            else:
                historical = cap
            if historical['protocol'] != policies['protocol']:
                raise ValueError('Unsupported historical scenario protocol')
            policies = historical

    def asking(condition):
        """The condition as its calls asked it that day (its scope in its hash)."""
        scope = (scopes or {}).get(condition['id'], experiments.FULL)
        return experiments.asking(exp, condition, scope) if exp else dict(condition, asks=scope)

    recovered = {}
    for cid, current in conditions.items():
        recorded = [r for r in rows if (r.get('condition') or 'none') == cid]
        if not recorded:  # Missing pooled calls still fail the grid check.
            recovered[cid] = asking(current)
            continue
        hashes = {r.get('condition_sha256') for r in recorded}
        if len(hashes) != 1 or None in hashes:
            raise ValueError(f'Missing or mixed condition hashes for {cid}')
        matches = []
        # A date keeps the settings it ran under: any search backend, and for
        # pooled conditions the URL guard of today or none (the pooled prompts
        # ran without one until the self-lookup guard of 2026-12,
        # experiments/airo.toml).
        guards = dict.fromkeys((current['url_block_patterns'], None)) if current['pooled'] else (
            current['url_block_patterns'],)
        for search in experiments.SEARCHES:
            for guard in guards:
                candidate = {**current, 'model_set': panel_set, 'search': search, 'url_block_patterns': guard}
                candidate['sha256'] = experiments.condition_sha256(candidate)
                candidate = asking(candidate)
                if candidate['sha256'] in hashes:
                    matches.append(candidate)
        if len(matches) != 1:
            raise ValueError(f'Unknown historical condition settings for {cid}')
        recovered[cid] = matches[0]
    if policies.get('protocol') == HORIZON_2035_SINCE:
        non_side = [r for r in rows if not r.get('side_only')]
        has_2035 = {('2035' in (r.get('resolves_on') or {})) for r in non_side}
        if len(has_2035) > 1:
            raise ValueError('Mixed 2035 horizon presence across rows')
        if has_2035 == {False}:
            policies = {**policies, 'protocol': PROTOCOL_LINEAGE[HORIZON_2035_SINCE][0]}
    if policies.get('protocol') in (HORIZON_2035_SINCE, SELF_LOOKUP_GUARD_SINCE):
        pooled_guards = {bool(recovered[cid]['url_block_patterns'])
                         for cid, c in conditions.items()
                         if c['pooled'] and any((r.get('condition') or 'none') == cid for r in rows)}
        if len(pooled_guards) > 1:
            raise ValueError('Mixed self-lookup guard across pooled conditions')
        if pooled_guards == {False}:
            if policies.get('protocol') == HORIZON_2035_SINCE:
                raise ValueError('Unguarded pooled conditions are invalid under 2035 protocol')
            policies = {**policies, 'protocol': PROTOCOL_LINEAGE[SELF_LOOKUP_GUARD_SINCE][0]}
    provenance = {'snapshot': snapshot.name,
                  'snapshot_sha256': hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                  'models': sorted(labels),
                  'search': {cid: c['search'] for cid, c in recovered.items()
                             if any((r.get('condition') or 'none') == cid for r in rows)}}
    if policies.get('slug') in ('combined', 'eciself', 'eciself6mo') and prompt_snapshot:
        provenance['prompt_snapshot'] = prompt_snapshot.name
        provenance['prompt_snapshot_sha256'] = hashlib.sha256(prompt_snapshot.read_bytes()).hexdigest()
    return policies, recovered, labels, provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=ROOT / 'results')
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--experiments', default=experiments.PUBLISHED,
                        help=f'comma-separated experiments to audit (default: {experiments.PUBLISHED})')
    args = parser.parse_args()
    names = [s.strip() for s in args.experiments.split(',') if s.strip()]
    unknown = [s for s in names if s not in experiments.names()]
    if unknown:
        parser.error(f"unknown experiment(s) {unknown}; choose from {experiments.names()}")
    module = importlib.util.spec_from_file_location('launch_runner', ROOT / 'code/run_unified.py')
    ru = importlib.util.module_from_spec(module)
    module.loader.exec_module(ru)
    report = {'date': args.date.isoformat(), 'instrument_version': CURRENT_INSTRUMENT,
              'models': [], 'experiments': {}, 'errors': [], 'coherence_warnings': [],
              # The debrief (2026-09-15) is asked after the forecasts are accepted
              # and cannot move them, so a missing or incomplete one is a warning
              # for the brief's author, never a reason to withhold the page.
              'debrief_warnings': [],
              # A published condition outside the pooled ones (airo's sixth,
              # "ai-banned", 2026-10-19): asked beside the five, never in the
              # published number, so a missing, short or defective call
              # (check_call) is a warning; the day is complete when the
              # pooled ones are. Its rows must still say what they ran under
              # (check).
              'condition_warnings': []}

    def check(ok, kind, detail):
        if not ok:
            report['errors'].append({'check': kind, 'detail': detail})

    def check_call(ok, kind, detail, row, name):
        """A check on what a CALL returned (its grid, its numbers, its
        rationale, its elicit). On an unpooled call (the sixth, `pooled:
        false`) a failure is a condition warning, never a reason to withhold
        the five; on a pooled call it is an error. What a row must SAY about
        its run (protocol, prompt, windows, dates, its condition's stamps)
        stays an error on every row: that is the code, not the model."""
        if ok:
            return
        if row.get('pooled') is False:
            report['condition_warnings'].append({'experiment': name, 'condition': row.get('condition') or 'none',
                                                 'label': row['label'], 'problem': kind, 'detail': detail})
        else:
            report['errors'].append({'check': kind, 'detail': detail})

    for name in names:
        exp = experiments.load(name)
        conds = {cid: c for cid, c in exp['conditions'].items() if c['publish']}
        sets = {c['scenarios'] for c in conds.values()}
        if len(sets) != 1:
            parser.error(f"experiment {name}: its published conditions ask {sorted(sets)}; "
                         "one scenario set per audited experiment")
        policies = ru.load_policies(ROOT / sets.pop())
        slug = ru.set_slug(policies)
        path = args.results / f'conditional_runs_{slug}.jsonl'
        digest = hashlib.sha256()
        for log_file in log_files(path):
            with log_file.open('rb') as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                    digest.update(chunk)
        # A draw the same day replaced (redlines.superseded) is not part of
        # the day's grid: without this, a re-run day fails as duplicates.
        rows = [r for r in iter_rows(path) if r.get('run_date') == args.date.isoformat()
                and r.get('instrument_version') == CURRENT_INSTRUMENT
                and not is_superseded(r)]
        # A day with no open cell asks only the set's open quantities
        # (run_unified.py PROMPT_SIDE); those rows have a log of their own.
        side_rows = [r for r in iter_rows(args.results / f'side_runs_{slug}')
                     if r.get('run_date') == args.date.isoformat()
                     and r.get('instrument_version') == CURRENT_INSTRUMENT and not is_superseded(r)]
        # The answers of a model dropped from the run stay in the log and are
        # in nothing published: the grid is the remaining models'.
        aside = [r for r in rows + side_rows if refusals.is_dropped(r.get('panel'), r.get('label'))]
        rows, side_rows = ([r for r in rs if not refusals.is_dropped(r.get('panel'), r.get('label'))]
                           for rs in (rows, side_rows))
        dropped = next((r['panel']['dropped'] for r in rows + side_rows if (r.get('panel') or {}).get('dropped')), None)
        try:
            scopes = recorded_scopes(rows + side_rows, exp, conds, args.date)
            policies, conds, labels, provenance = historical_inputs(rows + side_rows, policies, conds, args.date,
                                                                    exp, scopes)
        except (ValueError, KeyError, FileNotFoundError) as exc:
            check(False, 'historical_inputs', {'experiment': name, 'error': str(exc)})
            continue
        report['models'] = sorted(set(report['models']) | labels)
        policies = ru.resolve_set(policies, args.date)
        scenarios = list(policies['conditions'])
        groups, by_group, horizons, _, spec = ru.load_batch(ru.LADDER, ru.CROSS, ru.UNBATCHED)
        horizons = ru.set_horizons(policies, horizons)
        if policies.get('slug') == 'combined' and policies.get('protocol') in PROTOCOL_LINEAGE.get(HORIZON_2035_SINCE, ()):
            # Replaying a pre-v14 run (before 2035 entered the horizon grid):
            # drop 2035 from the horizon list and rebuild question texts as they stood then.
            horizons = [h for h in horizons if h != '2035']
            by_group = {
                gk: [dict(q, horizons=[h for h in q['horizons'] if h != '2035'],
                          text=q['text'].replace(' / by the end of 2035', ''))
                     for q in qs]
                for gk, qs in by_group.items()
            }
        snapshots = {r.get('resolution_snapshot', 0) for r in rows + side_rows}
        if len(snapshots) > 1:
            raise ValueError("Inconsistent resolution snapshot across forecast calls")
        if any(snapshots):
            from dashboard import resolutions
            _, resolved = resolutions.forecast_snapshot(through=next(iter(snapshots)))
            policies = ru.open_elicits(policies, args.date, resolved)
            scenarios = list(policies['conditions'])
            by_group = ru.open_batch(by_group, horizons, spec, args.date, resolved)
        qs = {q['id']: q for g in groups for q in by_group[g['key']]}
        side_only = not qs
        check(side_only or not side_rows, 'side_rows_beside_open_cells', {'experiment': name, 'rows': len(side_rows)})
        if side_only:
            scenarios = []
            # A side-only day asks the whole survey's open quantities and nothing of a scope.
            conds = {cid: c for cid, c in conds.items() if not any(c.get(k) for k in ru.SIDE_UNSUPPORTED)
                     and c['asks'] == experiments.FULL}
        prompt, n, cells = ru.build_prompt_joint(groups, by_group, horizons, spec, scenarios, policies, args.date)
        prompt_sha = hashlib.sha256(prompt.encode()).hexdigest()
        # WHAT EACH CONDITION ASKED: the whole survey, or its scope's
        # questions with no scenario and nothing beside the grid
        # (run_unified.py run(): `parts`).
        all_qs = qs
        whole = {'qs': qs, 'by_group': by_group, 'scenarios': scenarios,
                 'scenario_ids': {None} | {c['id'] for c in scenarios}, 'policies': policies,
                 'prompt': prompt, 'cells': cells}
        asked = {experiments.FULL: whole}
        for scope in {c['asks'] for c in conds.values()} - {experiments.FULL}:
            batch = ru.scope_batch(by_group, experiments.scope_questions(exp, scope, list(all_qs)))
            its_set = ru.scope_set(policies)
            scope_prompt, _, scope_cells = ru.build_prompt_joint(groups, batch, horizons, spec, [], its_set, args.date)
            asked[scope] = {'qs': {q['id']: q for g in groups for q in batch[g['key']]},
                            'by_group': batch, 'scenarios': [], 'scenario_ids': {None},
                            'policies': its_set, 'prompt': scope_prompt, 'cells': scope_cells}
            check(bool(asked[scope]['qs']), 'scope_has_questions', {'experiment': name, 'scope': scope})
        part = {cid: asked[c['asks']] for cid, c in conds.items()}
        # WHAT THE DATE OWED: each condition that ran asked at least its
        # scheduled scope. Only the whole survey covers the whole survey.
        for cid, c in conds.items():
            owed = experiments.scope_on(exp, exp['conditions'][cid], args.date)
            if side_only or owed == c['asks'] or c['asks'] == experiments.FULL \
                    or not any((r.get('condition') or 'none') == cid for r in rows):
                continue
            covers = owed != experiments.FULL and set(
                experiments.scope_questions(exp, owed, list(all_qs))) <= set(part[cid]['qs'])
            check(covers, 'scheduled_scope', {'experiment': name, 'condition': cid,
                                              'scheduled': owed, 'asked': c['asks']})
        # One call per model per published condition, each with its own
        # prompt. The pooled conditions make the grid; any other (the sixth)
        # is optional per model: absent, or complete.
        pooled = [cid for cid, c in conds.items() if c['pooled']]
        unpooled = {cid: c for cid, c in conds.items() if not c['pooled']}
        minimal = {cid: c['instrument'] == 'minimal' for cid, c in conds.items()}
        prompts = {cid: ru.condition_prompt(part[cid]['prompt'], c) for cid, c in conds.items()}
        shas = {cid: hashlib.sha256(p.encode()).hexdigest() for cid, p in prompts.items()}
        ws_expected = {}
        if any(r.get('execution_mode') == 'workspace' for r in rows + side_rows):
            for cid, c in conds.items():
                if not workspace_mode.is_condition_supported(c, side_only=side_only):
                    continue
                pinfo = part[cid]
                c_elicits = ru.set_elicits(pinfo['policies'])
                ws_files, _ = workspace_mode.build_workspace_files(
                    today=args.date,
                    inline_prompt=prompts[cid],
                    groups=groups,
                    by_group=pinfo['by_group'],
                    horizons=horizons,
                    spec=spec,
                    scenarios=[] if side_only else pinfo['scenarios'],
                    policies=pinfo['policies'],
                    condition=c,
                    elicits=c_elicits,
                    side_only=side_only,
                )
                ws_prompt = workspace_mode.build_workspace_prompt(
                    args.date,
                    variant=c['variant'],
                    elicit_keys=[e['key'] for e in c_elicits],
                    side_only=side_only,
                )
                ws_expected[cid] = {
                    'prompt': ws_prompt,
                    'prompt_sha256': hashlib.sha256(ws_prompt.encode()).hexdigest(),
                    'survey_md': ws_files[workspace_mode.SURVEY_MD_FILE],
                    'files_sha256': workspace_mode.readonly_files_sha256(ws_files),
                }
        scenario_ids = whole['scenario_ids']
        # A model kept on its finished prompts (fri_forecaster.refusals): the
        # record names every pooled prompt once, the refused ones have no row
        # (the grid below), and the averaged ones ask every cell and every
        # quantity any prompt asked. Nothing else may be missing.
        partial = next((r['panel']['partial'] for r in rows + side_rows if (r.get('panel') or {}).get('partial')), None)
        refused = {(partial['label'], v) for v in partial['refused_calls']} if partial else set()
        if partial:
            def cells_of(vs):
                return ({(q, c) for v in vs for q in part[v]['qs'] for c in part[v]['scenario_ids']}
                        | {e['key'] for v in vs for e in ru.set_elicits(part[v]['policies'])})
            named = partial['refused_calls'] + partial['averaged_calls']
            check(not side_only and sorted(named) == sorted(pooled)
                  and cells_of(partial['averaged_calls']) == cells_of(pooled), 'partial_member_covers_every_cell',
                  {'experiment': name, 'partial': partial})
        expected = {(label, v, q, c) for label in labels for v in pooled if (label, v) not in refused
                    for q in part[v]['qs'] for c in part[v]['scenario_ids']}
        keys = Counter((r['label'], r.get('condition') or 'none', r['question_id'], (r.get('scenario') or {}).get('id'))
                       for r in rows)
        pooled_keys = Counter({k: n for k, n in keys.items() if k[1] not in unpooled})
        check(set(pooled_keys) == expected and all(v == 1 for v in pooled_keys.values()), 'complete_unique_grid',
              {'experiment': name, 'expected_rows': len(expected), 'actual_rows': sum(pooled_keys.values()),
               'missing': len(expected-set(pooled_keys)), 'extra': len(set(pooled_keys)-expected),
               'duplicates': sum(v-1 for v in pooled_keys.values())})
        unpooled_calls, unpooled_ok = 0, []
        side_calls = Counter((r['label'], r.get('condition') or 'none') for r in side_rows) if side_only else {}
        for key in ((label, v) for label in labels for v in pooled) if side_only else ():
            check(side_calls.get(key) == 1, 'side_only_call', [name, *key, side_calls.get(key, 0)])
        for r in side_rows if side_only else ():
            v = r.get('condition') or 'none'
            ident = [name, r['label'], v, 'side_only']
            c = conds.get(v)
            check(c is not None, 'known_condition', ident)
            if c is None:
                continue
            check(r.get('protocol') == policies['protocol'], 'protocol', ident)
            mode = r.get('execution_mode', 'inline')
            check(mode in ('inline', 'workspace'), 'execution_mode', ident)
            if mode == 'workspace':
                exp_ws = ws_expected.get(v)
                check(exp_ws is not None, 'workspace_supported', ident)
                if exp_ws is not None:
                    check(r.get('prompt') == exp_ws['prompt']
                          and r.get('prompt_sha256') == exp_ws['prompt_sha256']
                          and r.get('system_prompt') == ru.MINIMAL_SYSTEM, 'exact_prompt_replay', ident)
                    check(r.get('survey_md') == exp_ws['survey_md']
                          and r.get('survey_sha256') == exp_ws['files_sha256'][workspace_mode.SURVEY_MD_FILE],
                          'exact_survey_replay', ident)
                    check(r.get('workspace_files_sha256') == exp_ws['files_sha256'], 'workspace_files_hash', ident)
                check(r.get('prior_history') is None and r.get('prior_baseline_snapshot') is None
                      and not any('prior_history' in k for k in (r.get('workspace_files_sha256') or {})),
                      'workspace_blind', ident)
            else:
                check(r.get('prompt') == prompts[v] and r.get('prompt_sha256') == shas[v]
                      and r.get('system_prompt') == ru.MINIMAL_SYSTEM, 'exact_prompt_replay', ident)
            check(r.get('condition_sha256') == c['sha256'] and r.get('experiment') in (None, name),
                  'condition_stamp', ident)
            check(r.get('pooled', True) == c['pooled']
                  and r.get('url_block_patterns') == c['url_block_patterns'], 'pooled_stamp', ident)
            check_call(bool(r.get('rationale')), 'rationale_present', ident, r, name)
            for elicit in ru.set_elicits(policies):
                check_call(bool(ru.clean_elicit((r.get('elicited') or {}).get(elicit['key']), elicit)),
                           'elicited_metadata', ident + [elicit['key']], r, name)
        for v in () if side_only else unpooled:
            # A condition its cadence did not run that day, and nobody ran by
            # hand, is simply absent (redlines/experiments.py is_due).
            if not experiments.is_due(unpooled[v], args.date) and not any(k[1] == v for k in keys):
                continue
            for label in labels:
                grid = {k: n for k, n in keys.items() if k[0] == label and k[1] == v}
                want = {(label, v, q, c) for q in part[v]['qs'] for c in part[v]['scenario_ids']}
                if not grid:
                    report['condition_warnings'].append({'experiment': name, 'condition': v, 'label': label,
                                                         'problem': 'no call'})
                elif set(grid) != want or any(n != 1 for n in grid.values()):
                    report['condition_warnings'].append({'experiment': name, 'condition': v, 'label': label,
                        'problem': 'incomplete grid', 'missing': len(want-set(grid)),
                        'extra': len(set(grid)-want), 'duplicates': sum(n-1 for n in grid.values())})
                else:
                    unpooled_calls += 1
                    unpooled_ok.append(v)
        calls, probabilities = defaultdict(list), {}
        for r in rows:
            v = r.get('condition') or 'none'
            ident = [name, r['label'], v, r['question_id'], (r.get('scenario') or {}).get('id')]
            c = conds.get(v)
            # A question outside what the condition asked is an extra row of the grid above.
            q = (part[v]['qs'] if c is not None else all_qs).get(r['question_id'])
            if q is None:
                continue
            check(c is not None, 'known_condition', ident)
            if c is None:
                continue
            check((r.get('scope') or experiments.FULL) == c['asks'], 'scope_stamp', ident)
            hs = {h for h in horizons if h in q['horizons']}
            fs = r.get('forecasts') or []
            check_call(len(fs) == len(hs) and {f['horizon'] for f in fs} == hs,
                       'complete_horizons', ident, r, name)
            check(r.get('protocol') == policies['protocol'], 'protocol', ident)
            mode = r.get('execution_mode', 'inline')
            check(mode in ('inline', 'workspace'), 'execution_mode', ident)
            if mode == 'workspace':
                exp_ws = ws_expected.get(v)
                check(exp_ws is not None, 'workspace_supported', ident)
                if exp_ws is not None:
                    check(r.get('prompt_sha256') == exp_ws['prompt_sha256'], 'prompt_hash', ident)
                    check(r.get('survey_sha256') == exp_ws['files_sha256'][workspace_mode.SURVEY_MD_FILE],
                          'survey_hash', ident)
                check(r.get('prior_history') is None and r.get('prior_baseline_snapshot') is None,
                      'workspace_blind', ident)
            else:
                check(r.get('prompt_sha256') == shas.get(v), 'prompt_hash', ident)
            # Every row says what it ran under: the condition's settings (a
            # row from before the stamps existed carries none), whether it is
            # pooled, and its URL guard.
            check(r.get('condition_sha256', c['sha256']) == c['sha256']
                  and r.get('experiment') in (None, name), 'condition_stamp', ident)
            check(r.get('pooled', True) == c['pooled']
                  and r.get('url_block_patterns') == c['url_block_patterns'], 'pooled_stamp', ident)
            check(r.get('counting_window') == counting_windows(q, horizons, args.date, spec),
                  'incident_window', ident)
            check(r.get('resolves_on') == {h: ru.resolves_on(h, args.date, spec) for h in horizons},
                  'resolution_dates', ident)
            for f in fs:
                p = f.get('probability')
                valid = isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p) and 0 <= p <= 1
                check_call(valid, 'bounded_probability', ident+[f.get('horizon'), p], r, name)
                if valid:
                    probabilities[tuple(ident[1:])+ (f['horizon'],)] = p
            calls[r['call_id']].append(r)
        call_report = []
        for call_id, rs in calls.items():
            retained = [r for r in rs if r.get('prompt')]
            check(len(retained) == 1, 'one_retained_prompt', call_id)
            if retained:
                first = retained[0]
                cid = first.get('condition') or 'none'
                small = minimal.get(cid, False)
                modes = {r.get('execution_mode', 'inline') for r in rs}
                check(len(modes) == 1, 'consistent_execution_mode', call_id)
                if first.get('execution_mode') == 'workspace':
                    exp_ws = ws_expected.get(cid)
                    check(exp_ws is not None, 'workspace_supported', call_id)
                    if exp_ws is not None:
                        check(first['prompt'] == exp_ws['prompt']
                              and first.get('system_prompt') == ru.MINIMAL_SYSTEM,
                              'exact_prompt_replay', call_id)
                        check(first.get('survey_md') == exp_ws['survey_md'],
                              'exact_survey_replay', call_id)
                        check(first.get('workspace_files_sha256') == exp_ws['files_sha256'],
                              'workspace_files_hash', call_id)
                    check(not any('prior_history' in k for k in (first.get('workspace_files_sha256') or {})),
                          'workspace_blind', call_id)
                else:
                    check(first['prompt'] == prompts.get(cid)
                          and first.get('system_prompt') == (ru.MINIMAL_SYSTEM if small else ru.SYSTEM),
                          'exact_prompt_replay', call_id)
                evidence = [e for r in rs for e in r.get('evidence') or []]
                if not small:   # the minimal instrument has no research floor
                    check(len(evidence) >= ru.MIN_RESEARCH and all(r.get('grounded') for r in rs),
                          'grounding_floor', call_id)
                check_call(bool(first.get('rationale')), 'rationale_present', call_id, first, name)
                status = first.get('debrief_status') or {}
                if not small and not (isinstance(first.get('debrief'), dict) and status.get('complete')):
                    report['debrief_warnings'].append({
                        'experiment': name, 'call_id': call_id, 'label': first['label'],
                        'attempts': status.get('attempts'), 'error': status.get('error'),
                        'problems': status.get('problems') or (['no debrief recorded'] if not status else [])})
                for elicit in ru.set_elicits(part[cid]['policies']) if cid in part else ():
                    value = (first.get('elicited') or {}).get(elicit['key'])
                    check_call(bool(ru.clean_elicit(value, elicit)), 'elicited_metadata',
                               [call_id, elicit['key']], first, name)
                call_report.append({'call_id': call_id, 'label': first['label'],
                                    'condition': cid,
                                    'pooled': bool(first.get('pooled', True)), 'rows': len(rs),
                                    'evidence': len(evidence), 'usage': first.get('usage'),
                                    'submission': first.get('delivery')})
        rungs = [r['short'] for r in spec['rungs']]
        legs = [l['key'] for l in spec['legs']]

        def ordered(left, right, kind):
            a, b = probabilities.get(left), probabilities.get(right)
            if a is not None and b is not None and a > b + 1e-9:
                report['coherence_warnings'].append({'experiment': name, 'check': kind,
                    'left': left, 'right': right, 'values': [a, b], 'excess_pp': (a-b)*100})

        for label, v in ((l, v) for l in labels for v in conds):
            for c in scenario_ids:
                for q in qs:
                    hs = sorted([h for h in horizons if h in qs[q]['horizons']],
                                key=lambda h: ru.resolves_on(h, args.date, spec))
                    for h1, h2 in zip(hs, hs[1:]):
                        ordered((label,v,q,c,h1), (label,v,q,c,h2), 'horizon')
                for h in horizons:
                    ordered((label,v,'catastrophe:ai',c,h), (label,v,'catastrophe:general',c,h), 'ai_within_general')
                    for cause in ('ai','cyber','bio','misalign'):
                        for leg in legs:
                            for lo, hi in zip(rungs, rungs[1:]):
                                ordered((label,v,f'ladder:{cause}:{hi}:{leg}',c,h),
                                        (label,v,f'ladder:{cause}:{lo}:{leg}',c,h), 'severity')
                            if cause != 'ai':
                                for rung in rungs:
                                    ordered((label,v,f'ladder:{cause}:{rung}:{leg}',c,h),
                                            (label,v,f'ladder:ai:{rung}:{leg}',c,h), 'subtype_within_ai')
        # 4 x 6 = 24 calls under airo's six conditions; the unpooled ones
        # count where they answered, and are listed as missing where not.
        report['experiments'][name] = {'scenario_set': slug, 'file_sha256': digest.hexdigest(),
            'replay_inputs': provenance,
            'prompt_sha256': prompt_sha, 'rows': len(rows), 'probabilities': len(probabilities),
            'expected_probabilities': (sum(part[v]['cells'] * len(part[v]['scenario_ids']) for l in labels for v in pooled if (l, v) not in refused)
                                       + sum(part[v]['cells'] * len(part[v]['scenario_ids']) for v in unpooled_ok)),
            # What each condition's calls asked that day: the whole survey, or a scope.
            'scopes': {cid: c['asks'] for cid, c in conds.items()},
            **({'dropped': dropped, 'dropped_rows': len(aside)} if dropped else {}),
            **({'partial': partial} if partial else {}),
            'expected_calls': len(labels) * len(conds) - len(refused), 'pooled_calls': len(labels) * len(pooled) - len(refused),
            'unpooled_calls': unpooled_calls, 'side_only': side_only,
            'calls': call_report + [{'call_id': r['call_id'], 'label': r['label'],
                                     'condition': r.get('condition') or 'none',
                                     'pooled': bool(r.get('pooled', True)), 'rows': 1,
                                     'evidence': len(r.get('evidence') or []), 'usage': r.get('usage'),
                                     'submission': None} for r in side_rows]}
    report['passed_integrity_checks'] = not report['errors']
    report['recorded_cost_usd'] = round(sum((c.get('usage') or {}).get('cost_usd',0)
        for s in report['experiments'].values() for c in s['calls']),6)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps({'integrity_errors': len(report['errors']),
                      'coherence_warnings': len(report['coherence_warnings']),
                      'debrief_warnings': len(report['debrief_warnings']),
                      'condition_warnings': len(report['condition_warnings']),
                      'recorded_cost_usd': report['recorded_cost_usd'], 'report': str(args.out)}))
    return int(bool(report['errors']))


if __name__ == '__main__':
    raise SystemExit(main())
