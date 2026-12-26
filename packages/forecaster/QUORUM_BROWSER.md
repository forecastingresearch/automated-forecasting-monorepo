# Quorum Browser + Vision Mode (`mode="quorum"`)

Opt-in headless Chromium (Playwright) browser+vision runner for taking Quorum
(`https://quorumapp.com/...`) surveys directly in `fri_forecaster` and `fri-forecastd`.

## Why Browser + Vision Only (Not Quorum's Agent API)

A 10-page forensic audit of a sample RSI Quorum survey showed that
Quorum's hidden `#quorum-agent-instructions` / `/api/agent/*` HTTP surface differs from
what a human participant sees in several material ways:

1. **Hyperlinks stripped:** Quorum's Agent API converts rich Quill HTML to plain text
   and drops all `<a href>` URLs (including links to supporting Google Docs with embedded
   figures/tables, external benchmark scales, papers, PDFs, and prior survey waves).
2. **Optional questions omitted:** Page 8 optional questions (AI-tool usage & survey
   feedback) visible to the human browser were omitted from the Agent API for the exact
   same participant.
3. **Visual widgets & layout:** Future Quorum studies with embedded charts, sliders,
   tables, or visual anchors lose visual fidelity in a text-only API.
4. **Validation edge case:** Out-of-range API submissions returned `submissionInvalid: true`
   while still saving the invalid value and setting `completion.isComplete: true`.

Browser+vision mode fixes all four by running each forecasting model in a real headless
Chromium browser session and attaching PNG screenshots directly to Pi multimodal tool
results (`ImageContent` blocks via `_pi_images` in `pi_tools.ts`).

---

## Security & Safety Invariants

- **Agent API hard-blocked:** Both DOM extraction (strips `#quorum-agent-instructions`,
  `#quorum-agent-start-session`, `[data-agent-surface]`) and Playwright route interception
  (aborts `**/api/agent/**`) guarantee models never bypass the browser UI.
- **Safe dry-run by default (`quorum.dry_run = true`):**
  - All mutating HTTP writes (`POST`, `PUT`, `PATCH`, `DELETE`) outside Quorum's read-only
    SPA boot/load allowlist (`/api/checkCommunityLink/`, `/api/loadingImage/`,
    `/api/teamForecastsForSteps/`, `/api/getQuestionReferenceValues/`, `/api/get*`,
    `/api/load*`, `/api/fetch*`, `/api/questionSets`) are intercepted before hitting the
    network, logged to `quorum_dry_run_blocked.jsonl`, and answered locally with synthetic
    `{"ok": true, "dryRun": true, "saved": false}` so Knockout UI state stays functional
    without writing anything to Quorum's database.
  - Final submit button clicks (`Submit survey`, `Finish survey`, `Complete study`) are
    also blocked and logged in dry-run mode.
  - Live submission requires explicitly passing `"dry_run": false` (REST/CLI) or
    `"quorum_dry_run": false` (MCP), and assigns each ensemble model a distinct
    `?user=<prefix>-<model_key>-<job_short_id>` participant tag.
- **SSRF & self-lookup protection:**
  - `quorum.url` must be `https://quorumapp.com/...` (no credentials, no `/api/agent`).
  - Reference URLs opened via `quorum_read_reference` block private/loopback/link-local
    and cloud-metadata IPs (`169.254.169.254`, `10.0.0.0/8`, `127.0.0.0/8`, etc.) and
    enforce `FORECASTER_BLOCK_DOMAINS` / `FORECASTER_BLOCK_URL_PATTERNS`.
- **Bounded multimodal context:** `pi_tools.ts` reads `_pi_images` strictly confined
  inside `$FORECASTER_OUT` (max 4 images / 5 MiB each), never dumps raw base64 into
  `details` or `evidence.json`, and pairs with `flat_context: {"keep_last": 1}` +
  `prune_result: true` so screenshots from earlier pages auto-prune after 1 turn.
- **Zero Chromium leaks:** `worker.py` calls `quorum_browser.shutdown_browser(call_workdir)`
  in a `finally:` block after every model finishes, and the per-model daemon also enforces
  a 30-minute idle timeout and terminates on `SIGTERM` with the job's process group.

---

## `forecast-prod` Deployment Checklist

1. **Install Playwright + Chromium (once per VM / release venv):**
   ```sh
   # Install Python Playwright into the forecast venv
   /srv/forecasts/service/current/code/.venv/bin/pip install 'playwright>=1.45'

   # Install Chromium shared-library dependencies (requires sudo)
   sudo /srv/forecasts/service/current/code/.venv/bin/playwright install-deps chromium

   # Install headless Chromium into a shared path readable by the `forecast` user
   sudo install -d -m 755 -o forecast -g forecast /usr/local/share/ms-playwright
   sudo -u forecast PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright \
     /srv/forecasts/service/current/code/.venv/bin/playwright install chromium
   ```
   *(Note: if future deploys recreate `.venv` per release, either add `playwright>=1.45`
   to the production venv bootstrap step or install `pip install '.[quorum]'` in
   `packages/forecaster`. Keeping Chromium in `/usr/local/share/ms-playwright` avoids
   re-downloading ~150 MB per release.)*

2. **Systemd environment & memory sizing:**
   - Add `Environment=PLAYWRIGHT_BROWSERS_PATH=/usr/local/share/ms-playwright` to
     `fri-forecastd.service` and `fri-forecast-worker.service`.
   - **RAM budget:** Each headless Chromium instance uses ~250–450 MiB RSS (`--disable-dev-shm-usage`
     is enabled automatically so small `/dev/shm` mounts do not crash Chromium). With a
     4-model ensemble running concurrently (`ThreadPoolExecutor`) across up to 2 concurrent
     jobs, peak browser RAM is ~2–3.5 GiB. Ensure the `forecast-prod` VM has >= 8 GiB RAM
     (or set `MemoryMax` / swap appropriately, and keep `max_concurrent_jobs <= 2`).
   - **Timeouts:** Per-model calls default to no timeout (`per_call_timeout_sec = null`),
     matching all other modes; individual browser tool calls time out at `90s` (`quorum_observe`,
     `quorum_interact`, `quorum_read_reference`).

3. **Verify health before running a live job:**
   ```sh
   fri-forecast health
   ```
   Confirm `capabilities.quorum_browser_ready: true` (`playwright_installed: true`,
   `chromium_installed: true`). If Chromium is missing, `handle_submit` fails fast with
   HTTP `503 quorum_browser_unavailable` before reserving budget or queuing a job.

4. **Cost & budget expectations:**
   - Browser+vision turns carry 1–3 PNG screenshots + DOM controls + paginated reference
     docs per page, so input token volume is higher than text-only `questions` mode.
   - Preflight estimate heuristic: `$6.00/model` LLM + `$0.75/model` Exa research
     (`~$27.00` for a 4-model ensemble with screenshots enabled; `execution.max_turns`
     defaults to unlimited/`null` and estimates against the 120-turn reference baseline,
     scaling up if an explicit `max_turns` above 120 or `max_retries` above 2 is set).
   - Standard spend guardrails apply unchanged (`$50` auto-approve / browser approval link
     above `$50`, `$200/mo` default staff cap, `1.5x` runtime cost cap).

---

## Companion `fri-skills` `/fri-forecaster` Update Checklist

Once this PR is merged and Playwright + Chromium are installed on `forecast-prod`, update
`plugins/fri/skills/fri-forecaster/SKILL.md` in `forecastingresearch/fri-skills` with:

1. **Input detection:** When a user pastes a `https://quorumapp.com/...` survey link, do
   NOT convert it into manual `questions` JSON — pass `quorum_url` directly to
   `estimate_forecast` and `submit_forecast`.
2. **Dry-run default & confirmation:** Always preview with `quorum_dry_run: true` by
   default and clearly show in the confirmation prompt whether the run is **dry-run**
   (writes intercepted locally; results returned in `result.json`/`result.csv` only) or
   **live submission** (`quorum_dry_run: false`, writes attributable per-model responses
   to Quorum).
3. **Cost flag:** Remind users that browser+vision mode uses screenshots + DOM and costs
   more than plain JSON questions (`~$27` default preflight estimate for 4 models; higher
   for long surveys with large supporting docs).
4. **Domain blocklist:** If the Quorum survey is already published publicly (e.g. a live
   LEAP or RSI report), remind callers to pass `block_domains` / `block_url_patterns` so
   models do not look up published human aggregates during web research.
