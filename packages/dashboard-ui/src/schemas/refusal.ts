// Structured refusal warning emitted by fri_forecaster.refusals.warnings().
// Shared across AIRO, RSI, and EEAI blobs.
import * as s from "../schema.ts";

export const RefusalWarning = s.object({
  /** Display name of the model that refused (e.g. "Claude Opus 5.6"). */
  model: s.string,
  /** Number of prompts refused by this model in the relevant latest run. */
  refused_prompts: s.number,
  /** Total number of prompts asked of this model in the relevant latest run. */
  total_prompts: s.number,
  /** Safe plain-text filter categories / refusal reasons recorded by the provider. */
  reasons: s.array(s.string),
  /** Optional provider/lab name (e.g. "Anthropic"). */
  provider: s.optional(s.string),
  /** Optional refused prompt/condition IDs when multiple prompts were asked. */
  refused_calls: s.optional(s.array(s.string)),
  /** Optional total refused provider replies recorded across attempts/calls. */
  refusal_count: s.optional(s.number),
});

export type RefusalWarning = s.Infer<typeof RefusalWarning>;
