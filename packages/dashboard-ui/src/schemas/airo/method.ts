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
    k: s.number,
    snapshot: s.string,
    members: s.array(s.object({
      label: s.string,
      eci: s.number,
      rank: s.number,
    })),
  }),
});

export type Method = s.Infer<typeof METHOD>;
