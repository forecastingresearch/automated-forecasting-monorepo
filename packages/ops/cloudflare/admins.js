/**
 * Declarative per-dashboard admin allowlist for /stats (organizational FRI emails).
 *
 * Must stay identical to packages/ops/dashboard_admins.json (enforced by unit tests).
 * Any temporary personal/external admin emails are supplied privately via the
 * Worker secret STATS_EXTRA_ADMINS (comma-separated) so personal emails never
 * enter the public repository.
 */

export const DASHBOARD_ADMINS = {
  core: [
    "nick@forecastingresearch.org",
    "ezra@forecastingresearch.org",
  ],
  dashboards: {
    airo: [],
    eeai: [
      "otto@forecastingresearch.org",
    ],
    rsi: [
      "simas@forecastingresearch.org",
    ],
  },
};

export function adminsForDashboard(dashboard, extraAdmins = "") {
  const key = String(dashboard || "").trim().toLowerCase();
  if (!Object.prototype.hasOwnProperty.call(DASHBOARD_ADMINS.dashboards, key)) {
    return new Set();
  }
  const extra = typeof extraAdmins === "string"
    ? extraAdmins.split(",").map((s) => s.trim()).filter(Boolean)
    : [];
  const emails = [
    ...(Array.isArray(DASHBOARD_ADMINS.core) ? DASHBOARD_ADMINS.core : []),
    ...(Array.isArray(DASHBOARD_ADMINS.dashboards[key]) ? DASHBOARD_ADMINS.dashboards[key] : []),
    ...extra,
  ];
  return new Set(
    emails
      .filter((e) => typeof e === "string" && e.trim())
      .map((e) => e.trim().toLowerCase()),
  );
}
