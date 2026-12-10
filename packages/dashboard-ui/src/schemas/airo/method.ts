// window.__METHOD__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const METHOD = s.object({
  today: s.string,
  promptRecorded: s.boolean,
  promptSha256: s.nullable(s.string),
  system: s.string,
  prompt: s.string,
  protocol: s.string,
  conditionSet: s.string,
  nQuestions: s.number,
  cells: s.number,
  k: s.number,
  chars: s.number,
  panel: s.object({
    set: s.string,
    rule: s.optional(s.string),
    k: s.number,
    snapshot: s.string,
    weighting: s.optional(s.object({
      method: s.string,
      half_life: s.number,
    })),
    members: s.array(s.object({
      label: s.string,
      lab: s.optional(s.string),
      eci: s.number,
      rank: s.number,
      weight: s.optional(s.number),
    })),
  }),
});

export type Method = s.Infer<typeof METHOD>;
