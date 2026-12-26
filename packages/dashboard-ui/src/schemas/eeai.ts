// window.__EEAI__: the Economic Effects of AI page's data (dashboards/eeai/eeai/build.py).
//
// First derived (December 2026) from what the Python builders emit:
// `python -m eeai build` over synthetic runs, and the build with no runs.
// Maintained by hand from here. The Python contract test
// (tests/test_blob_contracts.py) checks the builders against the JSON Schema
// printed from this file, so a builder change that breaks it fails CI.
import * as s from "../schema.ts";
import { RefusalWarning } from "./refusal.ts";

// One forecast: a median, and an 80% range where the question asks for one.
const cell = s.object({
  p10: s.optional(s.number),
  p50: s.number,
  p90: s.optional(s.number),
});
// {date: {condition: forecast}}, as the direct instrument asks it.
const forecasts = s.record(s.object({
  unconditional: cell,
  slow: cell,
  moderate: cell,
  rapid: cell,
}));

// What the composed instrument computes for one question
// (dashboards/eeai/eeai/instruments/composed/forecasts.py). Its scenarios are
// its own, so they are keys here and not fields.
const computed = s.record(s.record(cell));
const bySector = <T>(value: s.Schema<T>) => s.record(s.object({
  growth: s.array(s.array(value)),         // [industry][date]
  contribution: s.array(s.array(value)),
}));
const detailed = s.object({
  run_id: s.string,
  date: s.string,
  synthetic: s.boolean,
  models: s.array(s.string),
  skipped: s.record(s.string),
  worlds: s.number,
  years: s.array(s.string),
  industries: s.array(s.object({ id: s.string, name: s.string })),
  ensemble: computed,
  by_model: s.record(computed),
  sectors: s.object({
    ensemble: bySector(s.nullable(cell)),
    models: s.record(bySector(s.nullable(s.number))),
  }),
  diagram: s.record(s.object({
    gdp_index: s.array(s.nullable(s.number)),
    nominal_gdp: s.array(s.nullable(s.number)),
  })),
  rationales: s.record(s.record(s.record(s.string))),        // model, scenario, industry
  probabilities: s.record(s.nullable(s.record(s.number))),   // model, scenario
  human: s.object({
    "2030": s.record(s.nullable(cell)),
    "2050": s.record(s.nullable(cell)),
    growth_2025: s.nullable(s.number),
  }),
});

export const EEAI = s.object({
  instrument: s.string,
  source: s.string,
  scenarios: s.array(s.object({
    id: s.string,
    label: s.string,
    summary: s.nullable(s.string),
  })),
  // The composed instrument's scenarios in full.
  scenario_text: s.object({
    preamble: s.nullable(s.string),
    items: s.array(s.object({
      id: s.string,
      label: s.string,
      indicators: s.array(s.object({ name: s.string, text: s.string })),
    })),
    footnote: s.nullable(s.string),
  }),
  // The human survey's questions that differ from the page's.
  survey_questions: s.array(s.object({
    id: s.string,
    title: s.string,
    stem: s.string,
    horizons: s.array(s.object({ id: s.string, text: s.string })),
    details: s.string,
    unit: s.string,
    decimals: s.number,
  })),
  synthetic: s.boolean,
  /** Refusal warnings for models that refused prompts in the latest forecasts. */
  refusal_warnings: s.optional(s.array(RefusalWarning)),
  download: s.nullable(s.string),
  runs: s.array(s.object({
    run_id: s.string,
    date: s.string,
    models: s.array(s.string),
  })),
  latest: s.nullable(s.object({
    run_id: s.string,
    date: s.string,
    models: s.array(s.string),
    panel_snapshot: s.nullable(s.unknown),
    grounded: s.boolean,
  })),
  part1: s.nullable(s.object({
    scenario_probabilities: s.object({
      title: s.string,
      kind: s.string,
      ensemble: s.object({
        slow: s.number,
        moderate: s.number,
        rapid: s.number,
      }),
      models: s.record(s.object({
        slow: s.number,
        moderate: s.number,
        rapid: s.number,
      })),
    }),
    indicator_importance: s.object({
      title: s.string,
      kind: s.string,
      ensemble: s.object({
        research: s.number,
        problem_solving: s.number,
        creativity: s.number,
        agency: s.number,
        robotics: s.number,
      }),
      models: s.record(s.object({
        research: s.number,
        problem_solving: s.number,
        creativity: s.number,
        agency: s.number,
        robotics: s.number,
      })),
    }),
    household_robot: s.object({
      title: s.string,
      kind: s.string,
      ensemble: s.number,
      models: s.record(s.number),
    }),
    reliability: s.object({
      title: s.string,
      kind: s.string,
      ensemble: s.number,
      models: s.record(s.number),
    }),
  })),
  questions: s.array(s.object({
    id: s.string,
    title: s.string,
    short: s.string,
    category: s.string,
    unit: s.string,
    decimals: s.number,
    uncertainty: s.boolean,
    stem: s.string,
    details: s.string,
    preamble: s.nullable(s.string),
    period: s.nullable(s.string),
    survey_question: s.nullable(s.string),           // the human survey's question closest to this one
    human_question: s.nullable(s.string),            // the same, when it asks exactly this
    basis: s.nullable(s.literal("detailed")),        // the card shows the composed instrument's forecast
    detailed: s.nullable(detailed),                  // that forecast; null until there is one
    resolution_text: s.string,
    history: s.array(s.array(s.union(s.string, s.number))),
    ensemble: forecasts,
    models: s.array(s.object({
      label: s.string,
      forecasts: forecasts,
      rationale: s.string,
      problems: s.array(s.unknown),
    })),
    series: s.array(s.object({
      run_id: s.string,
      date: s.string,
      at: s.string,
      ensemble: forecasts,
      models: s.record(forecasts),
      rule_versions: s.record(s.number),
    })),
    horizons: s.array(s.object({
      id: s.string,
      text: s.string,
      added: s.boolean,
      date: s.string,
      asked: s.nullable(s.string),
      resolution_rule: s.object({
        version: s.number,
        method: s.string,
        series: s.optional(s.string),
        vintage: s.optional(s.string),
        numerators: s.optional(s.array(s.string)),
        denominator: s.optional(s.string),
        period: s.optional(s.string),
        anchor_date: s.optional(s.string),
        anchor_percent: s.optional(s.number),
        nominal: s.optional(s.string),
        base_date: s.optional(s.string),
      }),
      status: s.string,
      actual: s.nullable(s.unknown),
    })),
  })),
  realized_scenario: s.nullable(s.unknown),
  latest_realized_scenario: s.nullable(s.unknown),
  outcome_snapshot_id: s.optional(s.number),
  human: s.optional(s.array(s.object({
    question: s.string,
    horizon: s.string,
    condition: s.string,
    elicited_statistic: s.string,
    option: s.string,
    cohort: s.string,
    value: s.string,
    respondents: s.string,
    extracted_on: s.string,
  }))),
  human_extracted_on: s.optional(s.string),
  baseline: s.optional(s.object({
    source: s.string,
    as_of: s.nullable(s.unknown),
  })),
});
export type Eeai = s.Infer<typeof EEAI>;
