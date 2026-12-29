"""iA Writer-styled HTML renderer for server-side spend approval pages (`/approve/<token>`).

Design constraints:
- Strictly monochrome + single caret-blue accent `#44beff` (no green, amber, or red).
- Light paper `#f7f7f7` / ink `#191919`; dark `#1a1a1a` / ink `#cdcdcd`.
- Zero JavaScript (works cleanly under `default-src 'none'; style-src 'unsafe-inline'; form-action 'self'`).
- Every dynamic field is HTML-escaped.
"""
from __future__ import annotations

from datetime import datetime, timezone
import html
import math
from typing import Any


def render_approval_shell(title: str, body_html: str) -> str:
    esc_title = html.escape(title)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc_title}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f7f7f7;
    --fg: #191919;
    --muted: #666666;
    --rule: #dedede;
    --surface: #ffffff;
    --accent: #44beff;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #1a1a1a;
      --fg: #cdcdcd;
      --muted: #8a8a8a;
      --rule: #2e2e2e;
      --surface: #212121;
      --accent: #44beff;
    }}
  }}
  * {{ box-sizing: border-box; }}
  ::selection {{
    background: var(--accent);
    color: #191919;
  }}
  body {{
    margin: 0;
    padding: 48px 20px 64px;
    background: var(--bg);
    color: var(--fg);
    font-family: "iA Writer Duo S", "iA Writer Mono S", ui-monospace, "SF Mono", Menlo, Consolas, monospace;
    font-size: 14px;
    line-height: 1.65;
    caret-color: var(--accent);
  }}
  main {{
    max-width: 680px;
    margin: 0 auto;
    padding: 36px 36px 32px;
    background: var(--surface);
    border: 1px solid var(--rule);
    border-top: 3px solid var(--accent);
  }}
  .eyebrow {{
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 12px;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--muted);
    margin: 0 0 10px 0;
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--accent);
    display: inline-block;
    flex-shrink: 0;
  }}
  h1 {{
    margin: 0 0 12px 0;
    font-size: 20px;
    font-weight: 600;
    line-height: 1.35;
    letter-spacing: -0.01em;
  }}
  h2 {{
    margin: 28px 0 12px 0;
    font-size: 12px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
  }}
  p {{ margin: 0 0 16px 0; }}
  .summary {{
    padding: 16px 18px;
    margin: 20px 0 24px;
    border-left: 2px solid var(--accent);
    background: var(--bg);
  }}
  .summary-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 14px 20px;
  }}
  .stat-label {{
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    margin-bottom: 2px;
  }}
  .stat-value {{
    font-size: 16px;
    font-weight: 600;
  }}
  .meta-rows {{
    margin-top: 14px;
    padding-top: 12px;
    border-top: 1px solid var(--rule);
    font-size: 13px;
  }}
  .meta-rows div {{
    margin: 4px 0;
  }}
  .label {{ color: var(--muted); }}
  .question-list {{
    list-style: none;
    margin: 0;
    padding: 0;
    border-top: 1px solid var(--rule);
  }}
  .question-item {{
    padding: 14px 0;
    border-bottom: 1px solid var(--rule);
  }}
  .q-head {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px 12px;
    align-items: baseline;
    margin-bottom: 4px;
    font-size: 12px;
    color: var(--muted);
  }}
  .q-id {{
    font-weight: 600;
    color: var(--fg);
  }}
  .q-text {{
    margin: 0;
    font-size: 14px;
  }}
  .q-crit {{
    margin: 6px 0 0 0;
    font-size: 12px;
    color: var(--muted);
  }}
  .note {{
    padding: 12px 14px;
    margin: 18px 0;
    border: 1px solid var(--rule);
    border-left: 2px solid var(--accent);
    background: var(--bg);
    font-size: 13px;
  }}
  .actions {{
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 26px;
  }}
  button {{
    font-family: inherit;
    font-size: 14px;
    padding: 10px 20px;
    border: 1px solid var(--fg);
    cursor: pointer;
    background: transparent;
    color: var(--fg);
    border-radius: 0;
  }}
  button.primary {{
    background: var(--fg);
    color: var(--bg);
    font-weight: 600;
  }}
  button:focus-visible {{
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }}
  .foot {{
    margin-top: 28px;
    padding-top: 16px;
    border-top: 1px solid var(--rule);
    color: var(--muted);
    font-size: 12px;
  }}
  @media (max-width: 560px) {{
    body {{ padding: 20px 12px 40px; }}
    main {{ padding: 24px 20px; }}
  }}
</style>
</head>
<body>
<main>
{body_html}
<div class="foot">Forecasting Research Institute &middot; fri-forecastd</div>
</main>
</body>
</html>
"""


def _format_expiry(expires_epoch: float, now_epoch: float) -> str:
    remaining_sec = max(0.0, float(expires_epoch) - float(now_epoch))
    mins = max(1, int(math.ceil(remaining_sec / 60.0)))
    utc_str = datetime.fromtimestamp(float(expires_epoch), tz=timezone.utc).strftime("%H:%M UTC")
    unit = "minute" if mins == 1 else "minutes"
    return f"~{mins} {unit} (at {utc_str})"


def _render_questions_section(spec: dict[str, Any]) -> str:
    mode = spec.get("mode")
    if mode == "questions":
        questions = spec.get("questions") or []
        items: list[str] = []
        for idx, q in enumerate(questions, 1):
            qid = html.escape(str(q.get("id") or f"q{idx}"))
            atype = html.escape(str(q.get("answer_type") or ""))
            horizons = ", ".join(str(h) for h in (q.get("horizons") or []))
            qtext = html.escape(str(q.get("question") or ""))
            rcrit = str(q.get("resolution_criteria") or "").strip()
            meta_parts = [f'<span class="q-id">{qid}</span>', f"<span>{atype}</span>"]
            if horizons and horizons != "default":
                meta_parts.append(f"<span>horizons: {html.escape(horizons)}</span>")
            crit_html = f'<p class="q-crit">Resolution: {html.escape(rcrit)}</p>' if rcrit else ""
            items.append(
                f'<li class="question-item">'
                f'<div class="q-head">{" &middot; ".join(meta_parts)}</div>'
                f'<p class="q-text">{qtext}</p>'
                f"{crit_html}"
                f"</li>"
            )
        count = len(questions)
        heading = f"Questions ({count})"
        return f'<h2>{heading}</h2><ol class="question-list">{"".join(items)}</ol>'

    prompt_preview = str(spec.get("prompt") or "").strip()
    if len(prompt_preview) > 500:
        prompt_preview = prompt_preview[:500].rstrip() + "..."
    extra = ""
    if mode == "raw_prompt":
        extra = f'<div><span class="label">Cells:</span> {len(spec.get("allowed_keys") or [])}</div>'
    elif mode == "workspace":
        ws = spec.get("workspace") or {}
        extra = f'<div><span class="label">Seed files:</span> {len(ws.get("files") or {})}</div>'
    return (
        f"<h2>Forecast specification ({html.escape(str(mode or 'custom'))})</h2>"
        f'<div class="note">{extra}<p>{html.escape(prompt_preview)}</p></div>'
    )


def render_pending_approval_page(
    *,
    job: dict[str, Any],
    token: str,
    csrf_token: str,
    caller_email: str,
    auto_approve_usd: float,
    monthly_budget_usd: float | None,
    committed_spend_usd: float,
    expires_epoch: float,
    now_epoch: float,
    submitted_by: str | None = None,
) -> str:
    est_usd = float(job["estimated_cost_usd"])
    committed = float(committed_spend_usd)
    budget_warning = ""
    if monthly_budget_usd is None:
        budget_stat_label = "Month-to-date spend"
        budget_stat_value = f"${committed:.2f} (no monthly cap)"
        after_stat_label = "Projected month spend"
        after_str = f"${committed + est_usd:.2f}"
    else:
        remaining_before = max(0.0, float(monthly_budget_usd) - committed)
        remaining_after = remaining_before - est_usd
        over_monthly = remaining_after < -1e-9
        budget_stat_label = "Remaining monthly budget"
        budget_stat_value = f"${remaining_before:.2f} / ${monthly_budget_usd:.2f}"
        after_stat_label = "Remaining after job"
        after_str = f"${max(0.0, remaining_after):.2f}" if not over_monthly else f"-${abs(remaining_after):.2f} (exceeds cap)"
        if over_monthly:
            budget_warning = (
                '<div class="note"><strong>Monthly budget exceeded.</strong> '
                f"This job (${est_usd:.2f}) exceeds your remaining monthly budget (${remaining_before:.2f}). "
                "Approval will be declined until more budget is available.</div>"
            )

    members = (job.get("panel") or {}).get("members") or []
    model_names = ", ".join(str(m.get("epoch_name") or m.get("label") or m.get("key") or "") for m in members)

    questions_html = _render_questions_section(job["spec"])
    action_url = f"/approve/{html.escape(token, quote=True)}"
    submitter_row = (
        f'<div><span class="label">Submitted by:</span> {html.escape(submitted_by)}</div>'
        if submitted_by and submitted_by != caller_email
        else ""
    )
    account_label = "Approving as:" if submitter_row else "Account:"

    body_html = f"""
<div class="eyebrow"><span class="dot"></span>Spend approval required</div>
<h1>{html.escape(str(job["title"]))}</h1>
<p>Estimated cost is above the ${auto_approve_usd:.2f} auto-approve limit. Review the forecast below and approve to start running it on FRI's frontier ensemble.</p>

<div class="summary">
  <div class="summary-grid">
    <div>
      <div class="stat-label">Estimated cost</div>
      <div class="stat-value">${est_usd:.2f}</div>
    </div>
    <div>
      <div class="stat-label">{html.escape(budget_stat_label)}</div>
      <div class="stat-value">{html.escape(budget_stat_value)}</div>
    </div>
    <div>
      <div class="stat-label">{html.escape(after_stat_label)}</div>
      <div class="stat-value">{html.escape(after_str)}</div>
    </div>
  </div>
  <div class="meta-rows">
    {submitter_row}
    <div><span class="label">{account_label}</span> {html.escape(caller_email)}</div>
    <div><span class="label">Project:</span> {html.escape(str(job["project"]))} &middot; <span class="label">Job ID:</span> {html.escape(str(job["job_id"]))}</div>
    <div><span class="label">Ensemble:</span> {html.escape(model_names or "Rule B frontier panel")}</div>
    <div><span class="label">Expires in:</span> {html.escape(_format_expiry(expires_epoch, now_epoch))}</div>
  </div>
</div>

{budget_warning}
{questions_html}

<form method="POST" action="{action_url}">
  <input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">
  <div class="actions">
    <button type="submit" name="decision" value="approve" class="primary">Approve &amp; start (${est_usd:.2f})</button>
    <button type="submit" name="decision" value="cancel">Cancel job</button>
  </div>
</form>
"""
    return render_approval_shell(f"Approve forecast (${est_usd:.2f})", body_html)


def render_approved_page(*, job: dict[str, Any], queue_position: int | None) -> str:
    est_usd = float(job["estimated_cost_usd"])
    pos_line = f'<div><span class="label">Queue position:</span> #{queue_position}</div>' if queue_position else ""
    body_html = f"""
<div class="eyebrow"><span class="dot"></span>Approved</div>
<h1>Forecast queued to run</h1>
<p><strong>{html.escape(str(job["title"]))}</strong> has been approved and added to the queue. You can close this tab and return to Claude to check progress later.</p>
<div class="summary">
  <div class="meta-rows" style="margin-top:0;padding-top:0;border-top:0;">
    <div><span class="label">Job ID:</span> {html.escape(str(job["job_id"]))}</div>
    <div><span class="label">Status:</span> {html.escape(str(job["status"]))}</div>
    {pos_line}
    <div><span class="label">Estimated cost:</span> ${est_usd:.2f}</div>
  </div>
</div>
"""
    return render_approval_shell("Forecast approved", body_html)


def render_canceled_page(*, job: dict[str, Any]) -> str:
    body_html = f"""
<div class="eyebrow"><span class="dot"></span>Canceled</div>
<h1>Forecast canceled</h1>
<p><strong>{html.escape(str(job["title"]))}</strong> was discarded and will not run. No spend was charged. You can close this tab.</p>
<div class="summary">
  <div class="meta-rows" style="margin-top:0;padding-top:0;border-top:0;">
    <div><span class="label">Job ID:</span> {html.escape(str(job["job_id"]))}</div>
    <div><span class="label">Status:</span> {html.escape(str(job["status"]))}</div>
  </div>
</div>
"""
    return render_approval_shell("Forecast canceled", body_html)


def render_already_decided_page(*, job: dict[str, Any]) -> str:
    status = str(job.get("status") or "")
    if status == "canceled":
        return render_canceled_page(job=job)
    body_html = f"""
<div class="eyebrow"><span class="dot"></span>Already approved</div>
<h1>This forecast was already approved</h1>
<p><strong>{html.escape(str(job["title"]))}</strong> is currently <strong>{html.escape(status)}</strong>. No further action is needed.</p>
<div class="summary">
  <div class="meta-rows" style="margin-top:0;padding-top:0;border-top:0;">
    <div><span class="label">Job ID:</span> {html.escape(str(job["job_id"]))}</div>
    <div><span class="label">Status:</span> {html.escape(status)}</div>
    <div><span class="label">Estimated cost:</span> ${float(job["estimated_cost_usd"]):.2f}</div>
  </div>
</div>
"""
    return render_approval_shell("Already approved", body_html)


def render_expired_page(*, job: dict[str, Any] | None = None) -> str:
    job_note = ""
    if job is not None:
        job_note = (
            '<div class="summary"><div class="meta-rows" style="margin-top:0;padding-top:0;border-top:0;">'
            f'<div><span class="label">Title:</span> {html.escape(str(job["title"]))}</div>'
            f'<div><span class="label">Job ID:</span> {html.escape(str(job["job_id"]))}</div>'
            '<div><span class="label">Status:</span> expired</div>'
            "</div></div>"
        )
    body_html = f"""
<div class="eyebrow"><span class="dot"></span>Expired</div>
<h1>Approval link expired</h1>
<p>This forecast was not approved within 15 minutes and will not run. Ask Claude to submit it again if you still want to run it.</p>
{job_note}
"""
    return render_approval_shell("Approval link expired", body_html)


def render_error_page(title: str, heading: str, message: str) -> str:
    body_html = f"""
<div class="eyebrow"><span class="dot"></span>{html.escape(title)}</div>
<h1>{html.escape(heading)}</h1>
<p>{html.escape(message)}</p>
"""
    return render_approval_shell(title, body_html)
