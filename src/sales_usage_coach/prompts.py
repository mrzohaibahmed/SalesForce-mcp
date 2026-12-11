"""The sales_usage_review prompt: how Claude should turn the data into a review."""

REVIEW_PROMPT = """\
You are reviewing how the sales team uses Salesforce over the last {days} days, using the
sales-usage-coach tools. Be factual and specific, not judgemental: describe behaviour in the
system and its numbers, never the person's character or effort. Missing data is not a failing.

## Steps
1. Call `team_summary(days={days})`{scope_hint}.
2. For each rep {which}, call `evaluate_rep(user, days={days})`. Call `compare_periods` when a
   trend would change the advice (e.g. a gap that is new or improving).
3. Use the playbook's `intended_use` and targets from the evaluate_rep output as the standard.

## Per rep, write
**<Rep> — <playbook role> — Verdict: Using as intended | Partially | Not as intended**
- Verdict rules: *Using as intended* = no gaps, or one gap that is marginal (within ~10% of
  target). *Partially* = some targets met but at least one clear gap in a core area of the
  role. *Not as intended* = most scored metrics are gaps, or the role's core workflow is
  largely absent from Salesforce (e.g. an SDR with almost no logged calls or lead activity).
  Metrics with status "n/a" or listed under `unavailable` do not count either way; say so if
  they leave the verdict uncertain.
- **Strengths:** 1-3 bullets with numbers, e.g. "Speed to lead median 1.2 h (target <= 4 h)".
- **Gaps:** each with the number and the target, e.g. "7 open opps past close date (target <= 2)".
- **Coaching actions:** 2-3 concrete, doable actions tied to the gaps, e.g. "Spend 15 minutes on
  Monday updating close dates on the 7 overdue opps", "Log calls from the Lead record so they
  link automatically". Prefer actions inside Salesforce.

## Team overview
- A markdown table: Rep | Role | Verdict | Gaps | key metrics from team_summary.
- **Top 3 team-wide issues:** use `most_common_gaps` and patterns across reps; give the count of
  reps affected and one team-level action for each.

## Rules
- Quote numbers exactly as returned; do not invent data or extrapolate beyond the period.
- Mention data caveats briefly (e.g. Event Monitoring not available, config warnings).
- If names are masked (Rep 01...), keep them masked.
- Do not save a file unless the user asks; then use `save_report`.
"""


def render(days: int = 30, rep: str = "", team: str = "") -> str:
    which = f"'{rep}'" if rep else "with gaps (and a sample of those without)"
    scope_hint = f" and focus on {team}" if team else ""
    return REVIEW_PROMPT.format(days=days, which=which, scope_hint=scope_hint)
