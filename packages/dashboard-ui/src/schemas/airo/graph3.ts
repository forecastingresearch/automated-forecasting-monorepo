// window.__GRAPH3__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const GRAPH3 = s.object({
  bare: s.object({
    pts: s.array(s.object({
      pred: s.number,
      obs: s.number,
      n: s.number,
      lo95: s.number,
      hi95: s.number,
    })),
    n: s.number,
    brier: s.number,
    resolution: s.number,
    base: s.number,
    lo: s.object({
      n: s.number,
      pred: s.number,
      obs: s.number,
    }),
    split: s.object({
      dataset: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
      market: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
    }),
    vsMarket: s.object({
      n: s.number,
      brier: s.number,
      market: s.number,
      edge: s.number,
      corr: s.number,
      medianGap: s.number,
    }),
    models: s.array(s.string),
    rounds: s.array(s.string),
    absent: s.array(s.string),
    minModels: s.number,
  }),
  tools: s.object({
    pts: s.array(s.object({
      pred: s.number,
      obs: s.number,
      n: s.number,
      lo95: s.number,
      hi95: s.number,
    })),
    n: s.number,
    brier: s.number,
    resolution: s.number,
    base: s.number,
    lo: s.object({
      n: s.number,
      pred: s.number,
      obs: s.number,
    }),
    split: s.object({
      dataset: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
      market: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
    }),
    vsMarket: s.object({
      n: s.number,
      brier: s.number,
      market: s.number,
      edge: s.number,
      corr: s.number,
      medianGap: s.number,
    }),
    entries: s.array(s.string),
    rounds: s.array(s.string),
  }),
  panel: s.object({
    pts: s.array(s.object({
      pred: s.number,
      obs: s.number,
      n: s.number,
      lo95: s.number,
      hi95: s.number,
    })),
    n: s.number,
    brier: s.number,
    resolution: s.number,
    base: s.number,
    lo: s.object({
      n: s.number,
      pred: s.number,
      obs: s.number,
    }),
    split: s.object({
      dataset: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
      market: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
    }),
    vsMarket: s.object({
      n: s.number,
      brier: s.number,
      market: s.number,
      edge: s.number,
      corr: s.number,
      medianGap: s.number,
    }),
    k: s.number,
    minMembers: s.number,
    eciVintage: s.string,
    rounds: s.array(s.object({
      round: s.string,
      n: s.number,
      members: s.array(s.object({
        model: s.string,
        eci: s.number,
      })),
    })),
    unmatched: s.array(s.string),
  }),
  sup: s.object({
    pts: s.array(s.object({
      pred: s.number,
      obs: s.number,
      n: s.number,
      lo95: s.number,
      hi95: s.number,
    })),
    n: s.number,
    brier: s.number,
    resolution: s.number,
    base: s.number,
    lo: s.object({
      n: s.number,
      pred: s.number,
      obs: s.number,
    }),
    split: s.object({
      dataset: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
      market: s.object({
        n: s.number,
        brier: s.number,
        lo: s.object({
          n: s.number,
          pred: s.number,
          obs: s.number,
        }),
      }),
    }),
    vsMarket: s.object({
      n: s.number,
      brier: s.number,
      market: s.number,
      edge: s.number,
      corr: s.number,
      medianGap: s.number,
    }),
    round: s.string,
  }),
  perModel: s.record(s.object({
    dataset: s.object({
      n: s.number,
      brier: s.number,
      lo: s.object({
        n: s.number,
        pred: s.number,
        obs: s.number,
      }),
    }),
    market: s.object({
      n: s.number,
      brier: s.number,
      lo: s.object({
        n: s.number,
        pred: s.number,
        obs: s.number,
      }),
    }),
    n: s.number,
  })),
  grokControl: s.array(s.object({
    round: s.string,
    entry: s.string,
    n: s.number,
    bare: s.object({
      brier: s.number,
      lo: s.object({
        n: s.number,
        pred: s.number,
        obs: s.number,
      }),
    }),
    tools: s.object({
      brier: s.number,
      lo: s.object({
        n: s.number,
        pred: s.number,
        obs: s.number,
      }),
    }),
  })),
  horizons: s.object({
    bare: s.object({
      ge90d: s.number,
      total: s.number,
    }),
    tools: s.object({
      ge90d: s.number,
      total: s.number,
    }),
    panel: s.object({
      ge90d: s.number,
      total: s.number,
    }),
    sup: s.object({
      ge90d: s.number,
      total: s.number,
    }),
  }),
  provenance: s.object({
    dataset: s.string,
    license: s.string,
    superCaveat: s.string,
    crossRound: s.string,
    toolsNote: s.string,
  }),
});

export type Graph3 = s.Infer<typeof GRAPH3>;
