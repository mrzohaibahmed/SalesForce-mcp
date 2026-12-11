# sales-usage-coach

A local, **read-only** MCP server that lets Claude review how each member of a sales team
(sized for 30-40 reps) uses Salesforce. It checks usage against your sales practices document (optional) or default
role targets (SDR, Account Executive, Account Manager, Sales Manager), plus **custom rules**
such as "every Order has a dispatch plan within 1 day", and shows what each rep is missing.

- Runs on your machine over stdio. Nothing is stored. A report file is written only when you
  ask Claude to save one, and only into a folder you configure.
- Only SOQL `SELECT` queries (REST and Tooling API), describe calls, and (if available)
  EventLogFile downloads. Every one is an HTTP GET. The code has no create, update, delete,
  Apex or metadata-deploy path. A unit test scans the source to enforce this.
- The only files it writes are reports you ask for and `rules.yaml` in the custom rules
  folder you choose (when you approve rules). Nothing is ever written to Salesforce.
- Tools return **aggregated numbers only**. The server never selects subjects, descriptions,
  email bodies, notes or customer contact details. `MASK_NAMES=true` replaces rep names with
  `Rep 01`, `Rep 02` and so on.

---

## 1. Setup

Requirements: Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```powershell
cd "C:\Zohaib Ahmed\SalesForce MCP"
uv sync                      # installs dependencies into .venv
copy .env.example .env       # then edit .env
uv run pytest                # offline tests, no Salesforce needed
```

**Test against a sandbox first.** Point `SF_DOMAIN` at your sandbox My Domain
(e.g. `yourcompany--uat.sandbox.my`) and work through section 6. Only then create the
production Connected App.

### .env example

```dotenv
SF_CLIENT_ID=3MVG9...your_consumer_key
SF_CLIENT_SECRET=                # leave empty to use the OS keychain (below)
SF_DOMAIN=yourcompany--uat.sandbox.my
SF_USERNAME=sales-coach-integration@yourcompany.com.uat
MASK_NAMES=false
```

- `SF_DOMAIN`: the client-credentials flow **must** use your My Domain (`yourcompany.my`, or
  `yourcompany--sandboxname.sandbox.my` for a sandbox). Salesforce rejects client credentials on
  `login` and `test`, and the server's error message says so.
- `SF_USERNAME` (required): the dedicated integration user. After login the server checks which user the
  token belongs to and **refuses to run** if it is anyone else.
- `.env`, key files and `reports/` are in `.gitignore`. Secrets are never logged, and a log
  filter also scrubs the client id, secret and access token from any log line.

### Optional: keep the secret in the OS keychain

```powershell
uv sync --extra keyring
uv run keyring set sales-usage-coach SF_CLIENT_SECRET    # prompts; stored in Windows Credential Manager
```

If `SF_CLIENT_SECRET` (or `SF_CLIENT_ID`) is empty in `.env`, the server reads it from the
keychain under the service name `sales-usage-coach`.

---

## 2. Salesforce setup

### 2.1 Integration user
1. Create a user just for this server, for example `sales-coach-integration@yourcompany.com`.
   The recommended setup is the **Salesforce Integration** user license with the
   **Minimum Access - API Only Integrations** profile. That user cannot log in to the UI.
   If you lack that license, use a minimal custom profile with **API Only User** checked.
2. Assign the permission set from 2.2.
3. On the profile, set **Login IP Ranges** to the public IP range(s) the server runs from
   (office or VPN egress).

### 2.2 Minimum permissions (read-only permission set)

Create a permission set named **Sales Usage Coach - Read Only** with the settings below and
nothing else. With these settings the user **cannot modify data**, even if the client secret
leaks, as long as you don't add the optional Manage Users permission.

**System permissions**

| Permission | Why | Required? |
|---|---|---|
| API Enabled | All access is via the REST API | Yes |
| View All Users | See every user (all active users are reviewed) | Yes |
| View Setup and Configuration | Tooling API reads for `discover_business_process` / `suggest_rules` (active Flows, validation rules); `GroupMember` when scoping by public group | Yes for discovery (everything else works without it) |
| View Event Log Files | Report and dashboard views, report exports | Optional (needs the Event Monitoring licence) |
| Manage Users | Salesforce gates reading **other users'** `LoginHistory` behind it | Optional, see note |

> **Note on LoginHistory.** Salesforce's documentation ties querying other users'
> `LoginHistory` to *Manage Users*. That is a broad permission, so confirm what your org needs
> in the sandbox. If you choose not to grant it, the logins part of `get_adoption` returns
> "unavailable" with the reason and every other tool still works. `LastLoginDate` is always
> shown in `list_sales_users`.

**Object permissions** (Read only: never Create, Edit or Delete)

| Object | Access | Used for |
|---|---|---|
| Account | Read, View All | Account coverage, activity links |
| Opportunity | Read, View All | Pipeline, stages, outcomes, `OpportunityHistory`, `OpportunityFieldHistory`, `OpportunityStage` |
| Lead | Read, View All | Lead handling |
| Contact | Read | Visibility of activities moved to a contact when a lead converts, and of `OpportunityContactRole`. No Contact fields are selected. |
| Order, OrderItem | Read, View All | Custom rules on orders (e.g. "order has products") and discovery |
| Each object a custom rule uses (e.g. `Dispatch_Plan__c`, `Booking__c`) | Read, View All | Custom rules. A rule whose object or field is not readable is reported as "not found or not readable" and skipped. |

Tasks and Events need no object permission. They are visible through the records they relate
to. Private tasks with no related record are visible only with *View All Data*, which you
should **not** grant, so such tasks may be slightly undercounted.

**Field-level security** (Read access to each field)

| Object | Fields |
|---|---|
| Opportunity | StageName, CloseDate, Amount, NextStep, Type, ForecastCategoryName, LastActivityDate, plus any field you add to `required_fields` |
| Lead | Status, LeadSource, IsConverted, ConvertedDate, ConvertedContactId |
| Task | Type, TaskSubtype, Status, ActivityDate, CompletedDateTime, WhatId, WhoId, AccountId |
| Event | Type, StartDateTime, WhatId, WhoId, AccountId |
| User | Profile, Role, Manager, LastLoginDate |

For custom rules, also give Read on every field a rule names (owner, date, filter, checked
field, child lookup). For a `timing` rule on a non-date field (e.g. a `Dispatch_Plan__c` lookup
on Order), turn on Field History Tracking for that field; the rule reads `OrderHistory`
(`<Object>__History` for custom objects).

Optional: turn on **Field History Tracking** for Opportunity `StageName`, `CloseDate` and `Amount`, and Lead `Status`. The activity log then shows each change the user made, with old and new values. Close-date
pushes then come from `OpportunityFieldHistory`. Without it they are derived from
`OpportunityHistory`, which gives the same counts.

### 2.3 Connected App (OAuth client credentials)

> If your org no longer allows new Connected Apps, create an **External Client App** with the
> same settings.

1. **Setup → App Manager → New Connected App.** Name it `Sales Usage Coach`.
2. Select **Enable OAuth Settings**. Set the callback URL to `https://localhost` (it is not used).
   For **Selected OAuth Scopes**, choose only **Manage user data via APIs (api)**.
3. Select **Enable Client Credentials Flow**. Save, then wait a few minutes.
4. **Manage → Edit Policies**:
   - **Permitted Users:** *Admin approved users are pre-authorized*.
   - **Client Credentials Flow → Run As:** the integration user.
   - **IP Relaxation:** *Enforce IP restrictions*.
   - **Timeout Value:** 15-30 minutes. The server logs in again automatically.
5. **Manage → Manage Permission Sets:** add *Sales Usage Coach - Read Only*. Only users with
   that permission set can use the app.
6. **Manage Consumer Details:** copy the Consumer Key into `SF_CLIENT_ID` and the Consumer
   Secret into `SF_CLIENT_SECRET` (or the keychain).

**Hardening checklist**
- Admin-approved users only, and only the integration user's permission set is assigned.
- IP restrictions enforced on both the Connected App and the integration user's profile.
- Only the `api` scope (no `full`, no `refresh_token`).
- The integration user is API-only, with read-only object permissions and no *Modify All*
  or *View All Data*.
- Rotate the consumer secret periodically. Check the integration user's login history
  for unexpected IPs.
- Build and verify in a **sandbox** before creating the production app.

---

## 3. Configure

### config.yaml
| Key | Meaning |
|---|---|
| `period_days` | Default look-back window |
| `scope.profiles` / `scope.roles` / `scope.public_groups` | **Who counts as the sales team** (required; any match). Only active Standard users are included. |
| `stale_opp_days` | An open opp with no activity for this long counts as stale (default 14) |
| `stale_lead_days` | An open, unconverted lead older than this counts as stale |
| `lead_sla_hours` | Used for "% of leads touched within SLA" |
| `leads.lead_sources` | Empty means all leads; otherwise only these LeadSource values |
| `leads.closed_statuses` | Lead statuses that mean closed without converting |
| `opportunity.required_fields` | Fields every open opp must have (missing or invisible fields produce a warning) |
| `opportunity.renewal_types` / `upsell_types` | Opportunity.Type values for the Account Manager playbook. **Salesforce's default picklist has no "Renewal" value**, so set these to your org's values. Values that don't exist are reported as warnings. |
| `opportunity.stage_order` | Empty means read from `OpportunityStage` (active, by SortOrder) |
| `masking.mask_names` | Mask rep names (`MASK_NAMES` in `.env` overrides it) |
| `reports.output_dir` | Folder for `save_report`. Empty means saving is disabled. |

### The standard: where verdicts come from
Every verdict states its basis, and `standard.sources` in `evaluate_rep` / `team_summary`
lists the sources in use:

| Source | When it is used | What it judges |
|---|---|---|
| **Sales practices document** (PDF, Word .docx, .txt, .md) | When one is chosen in the extension settings | Claude reads it with `get_sales_practices`, builds a checklist per role citing pages, and marks each expectation Met / Not met / "Not verifiable from Salesforce data". It never invents a threshold the document doesn't state. |
| **Playbook default targets** (`playbooks.yaml`) | Only when **no** document is set | A scorecard per rep: meets / below / above per metric, `basis: "playbook default"`. |
| **Custom rules** (`rules.yaml`) | Always, when enabled | Record-level checks with their own target and verdict, `basis: "custom rule (manual / discovered / pdf)"`. |

The document is optional. Without one, `get_sales_practices` returns "No practices document
configured" and reviews use the playbook defaults plus custom rules. The path is read on every
call, so a document you add or replace later in the settings is used straight away; no
reinstall is needed. One document is supported; to combine several, merge them into one PDF
or Word file.

**Definitions come from the document too.** If the document defines "stale opportunity"
(no activity for N days), "stale lead", the lead contact time, or the mandatory opportunity
fields, Claude passes those values to the tools (`stale_opp_days`, `stale_lead_days`,
`lead_sla_hours`, `required_fields`), so the numbers are counted its way. Each result's
`definitions` shows which values came from the document and which are `config.yaml` defaults.

### playbooks.yaml
Maps users to a role (SDR, Account Executive, Account Manager, Sales Manager, Other user):
per-user overrides first, then ordered rules that match a Role or Profile name
(case-insensitive "contains"), then `default`. Use `list_sales_users` to check the mapping.

Each role also has **default targets** under `metrics` (`{min: x}`, `{max: x}`), used only when
no practices document is set. `evaluate_rep` then adds a scorecard: **below** (under a minimum),
**above** (over a maximum, or 20% or more over a minimum, which is not a gap), **meets**, or
**n/a**, and `team_summary` adds gap columns. With a document, the targets are ignored.

### Custom rules (rules.yaml)
Custom rules check record-level practices on any object. They live in `rules.yaml` in the
**Custom rules folder** chosen in the extension settings (if left empty:
`Documents\Sales Usage Coach`), never inside the bundle. Edit the
file by hand, or let Claude propose rules and approve them. A rule only runs when
`enabled: true`; new and suggested rules start disabled with `target_pct: 100`.

```yaml
rules:
  - id: order_has_dispatch_plan          # lower_snake_case, unique
    name: Every booked Order has a dispatch plan within 1 day
    description: Booking an order must create a Dispatch Plan (practices doc p.4).
    enabled: true
    source: discovered                   # manual | discovered | pdf
    object: Order
    owner_field: OwnerId                 # default OwnerId; or CreatedById, any lookup to User
    date_field: CreatedDate              # puts the record in the review window (default CreatedDate)
    filter: "Status = 'Activated'"       # optional; or {field: Status, in: [Activated, Booked]}
    target_pct: 100                      # verdict "met" when compliance >= target
    check:
      type: timing                       # required_field | related_record | timing | value_rule
      child_object: Dispatch_Plan__c
      child_lookup_field: Order__c
      within_days: 1                     # or within_hours
```

| Check | Fields | Passes when |
|---|---|---|
| `required_field` | `field` | The field is filled (checkbox: true). Use `filter` for "only at status X". |
| `related_record` | `child_object`, `child_lookup_field` | At least one child record looks up to the record. |
| `timing` | `field`, **or** `child_object` + `child_lookup_field` (+ `child_date_field`, default CreatedDate); `within_hours` or `within_days` | The date field, the first child, or (for a non-date field) the first field-history change comes within the limit of `date_field`. Not yet due = `pending`, not failed. |
| `value_rule` | `field`, `operator` (`equals`, `not_equals`, `in`, `not_in`, `gt`, `gte`, `lt`, `lte`), `value` / `values` | The field matches. `gt`/`lt` only for number and date fields. Text compares ignore case. |

Before any query, every object and field is checked with describe(). A bad rule is listed with
a clear reason (e.g. "Field Order.Dispatch_Plan__c not found or not readable by the integration
user") and the others still run. Results contain counts, % compliance, target, verdict and at
most 20 failed record IDs: no other record content.

**Discovery → suggestions → your approval**
1. `discover_business_process()` reads the org's setup (no records): sales objects (Lead,
   Opportunity, Account, Order) and custom objects related to them, lookups and master-detail
   relationships, required fields, Status/Stage picklist values, active record-triggered and
   screen Flows (trigger object and condition, objects and fields they create or update), and
   active validation rules (error message, formula summary).
2. `suggest_rules()` turns that into proposals with a plain-English explanation and evidence,
   e.g. *Flow "Book Order" creates `Dispatch_Plan__c` linked to Order, so every activated Order
   should have one within 1 day: Orders without one show where reps bypass the flow.* A screen
   flow that always fills a field on records it creates becomes "records with this field empty
   were created outside the flow".
3. You pick which ones to keep; Claude calls `approve_rules(rule_ids, overrides)`, which
   validates each rule and writes it to your `rules.yaml` with `source: discovered`, enabled.
   Claude is instructed never to call it without your explicit approval, and Claude Desktop
   asks before running the tool. `approve_rules` can also enable a disabled rule already in the
   file, or add a rule you approved from the practices document (`source: pdf`).

### Metric reference

| Metric | Definition |
|---|---|
| login_days_per_week | Distinct days with a successful login ÷ weeks |
| failed_logins, mobile_login_pct | From LoginHistory |
| report_views_per_week, dashboard_views_per_week, report_exports | EventLogFile (Event Monitoring) |
| calls_per_week, emails_per_week, meetings_per_week, activities_per_week | Tasks (by created date) + Events (by start) owned by the rep. Calls: TaskSubtype/Type Call. Emails: TaskSubtype Email/ListEmail or Type Email. Meetings: Type Meeting or any Event. |
| activity_linked_pct | % of activities linked to an Opportunity, Account (WhatId/AccountId) or Lead |
| overdue_tasks | Open tasks owned now with a due date before today |
| activities_per_open_opp_per_week | Activities on opportunities ÷ open opps ÷ weeks |
| account_coverage_pct | % of owned accounts with the rep's own activity in the period |
| speed_to_lead_median_hours | Lead CreatedDate to first completed task or past event (including after conversion) |
| leads_within_sla_pct, leads_never_contacted_pct, lead_conversion_pct | For leads created in the period. Leads younger than the SLA are "pending", not "never contacted". |
| stale_open_leads | Open, unconverted leads older than `stale_lead_days` |
| opps_past_close_date, stale_opps, opps_missing_fields_pct, opps_without_contact_roles_pct | Open opportunities now (snapshot) |
| skipped_stages | Forward stage moves that jump over at least one open stage |
| close_date_pushes_per_opp | Close date moved later ÷ opps open during the period |
| win_rate_pct, avg_deal_size, avg_sales_cycle_days | Opps closed in the period |
| forecast_accuracy_pct | Of opps in **Commit** at period start with a close date inside the period, % won by period end |
| renewal_upsell_open | Open opps whose Type is in renewal_types/upsell_types |
| team_coverage_pct | Managers: % of direct reports' open opps with activity in the last `stale_opp_days` |

---

## 4. Tools, prompt

| Tool | Purpose |
|---|---|
| `list_sales_users()` | Reps in scope with Profile, Role, Manager, LastLoginDate, playbook role |
| `get_adoption(user, days)` | Logins, web vs mobile, report/dashboard usage |
| `get_activity_summary(user, days)` | Calls, emails and meetings per week, task status, linkage, account coverage |
| `get_lead_handling(user, days)` | Speed to lead, never contacted, stale, conversion |
| `get_pipeline_hygiene(user, days)` | Past close date, stale, missing fields, no contact roles |
| `get_stage_discipline(user, days)` | Days in stage, skipped or backward stages, close-date pushes, amount changes |
| `get_outcomes(user, days)` | Win rate, won/lost, deal size, cycle, new/renewal/upsell, forecast accuracy |
| `get_role_playbook(role)` | A playbook's intended use and targets |
| `get_sales_practices(offset, max_chars)` | Text of the sales practices document (PDF/TXT) chosen in settings; paged |
| `evaluate_rep(user, days)` | Everything above plus custom-rule results, the scorecard when no document is set, and the sources verdicts are based on |
| `team_summary(days)` | One compact row per rep with key metrics and custom-rule compliance (`<rule>_pct`, `rules_not_met`) |
| `compare_periods(user, days)` | This period vs the previous one (improved/worsened/flat) |
| `get_user_activity_log(user, days=7, limit=200)` | What a user did and how: timeline (user's time zone) of logins and channel, calls/emails/meetings, records created or edited, field changes (stage, amount, close date, lead status), plus work patterns. No record names or content. |
| `check_custom_rules(user, days=30, rule_id)` | Enabled custom rules (or one) for a rep or the team: records, passed, failed, pending, % compliance, target, verdict, up to 20 failed record IDs, per-rep breakdown |
| `list_rules()` | All rules in `rules.yaml`: enabled, source, valid (with the reason if not) |
| `discover_business_process(objects)` | Read-only scan of objects, relationships, required fields, Status/Stage values, Flows, validation rules |
| `suggest_rules(objects)` | Proposed rules with explanation and evidence; nothing enabled |
| `approve_rules(rule_ids, overrides)` | Writes rules you approved to the local `rules.yaml` (never to Salesforce) |
| `daily_digest(day, user)` | One UTC day per rep: logged in, calls/emails/meetings, new and contacted leads, overdue tasks and pipeline flags now, custom-rule failures |
| `save_report(filename, content)` | Writes markdown to `reports.output_dir`. Only when you ask. |

`user` accepts a user id, a username, or a masked label like `Rep 03`. Only users in the
configured sales scope can be looked up.

Prompt **`sales_usage_review`** (args: `days`, `rep`, `team`) tells Claude how to write each rep's
verdict (*Using as intended / Partially / Not as intended*), strengths, gaps with numbers and
2-3 coaching actions, then a team table and the top 3 team-wide issues.

---

## 5. Add to Claude

### Claude Desktop: install the MCP Bundle (recommended)

The bundle uses the **uv runtime** (manifest 0.4, `server.type: "uv"`). It ships only the
source, `pyproject.toml` and `uv.lock`. On first start, Claude Desktop runs
`uv run --frozen --no-dev --directory <bundle> main.py`, which creates the Python environment
from the lock file. You don't need to install Python or packages yourself, but the first
start needs internet access to download them.

**Install**
1. Build the bundle (or use one you were given):
   ```powershell
   uv run python scripts/build_mcpb.py      # -> dist\sales-usage-coach.mcpb
   ```
2. Drag `dist\sales-usage-coach.mcpb` onto **Claude Desktop → Settings → Extensions**
   (or use Advanced settings → Install Extension...).
3. Fill in the settings form. Four fields are required; the last two are optional:
   - **Salesforce My Domain** (e.g. `yourcompany--uat.sandbox.my`, sandbox first)
   - **Connected App consumer key**
   - **Connected App consumer secret** (stored by Claude Desktop in Windows Credential Manager)
   - **Integration username**
   - **Sales practices document (optional)**: text-based PDF, Word (.docx), .txt or .md. Users
     are reviewed against it; leave it empty to use the playbook default targets. You can add it
     later.
   - **Custom rules folder (optional)**: where `rules.yaml` lives. Leave it empty to use
     `Documents\Sales Usage Coach`. The file is created when you first approve a rule.

   Everything else is automatic:
   - **Who is reviewed:** every active, full-license (Standard) user, except the integration
     user. Portal, guest and automated users are skipped.
   - **Each user's role** comes from Role names containing SDR/BDR, Account Executive,
     Account Manager, or Manager/Director/VP. Everyone else is **Other user**: checked only
     against practices the document sets for all users and custom rules, otherwise described
     without a verdict.
   - Measurement definitions come from the document when it states them.
   - Saved reports go to `Documents\Sales Usage Coach Reports`, only when you ask.
4. Enable the extension. To change anything later, open the extension's settings in Claude
   Desktop and edit the form.

**Update**
1. Bump `version` in `pyproject.toml` (e.g. 0.5.0 → 0.5.1) and rebuild with
   `uv run python scripts/build_mcpb.py`.
2. Drag the new `.mcpb` onto Extensions. It replaces the installed extension of the same name.
   Claude Desktop normally keeps the extension settings; if it asks again, re-enter them.

> Developers can still use `config.yaml`/`playbooks.yaml` (in the project, or via
> `SALES_COACH_CONFIG`/`SALES_COACH_CONFIG_DIR`); values from the form always take priority.

The bundle contains only `manifest.json`, `main.py`, `pyproject.toml`, `uv.lock`, `README.md`,
the default `config.yaml`/`playbooks.yaml` and `src/` (no `rules.yaml`: rules live only in your folder). `.mcpbignore` excludes everything
else. The build script then opens the finished `.mcpb` and deletes it if it contains `.env`,
keys, tests, reports, a venv or bundled packages. If you change dependencies, run `uv lock`
before building, because the bundle runs with `--frozen`.

> Use **either** the bundle **or** a manual `claude_desktop_config.json` entry, not both, or
> the server loads twice. For development you can still use the manual entry below
> (`%APPDATA%\Claude\claude_desktop_config.json`; for the Microsoft Store version of
> Claude, `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\`):

```json
{
  "mcpServers": {
    "sales-usage-coach": {
      "command": "uv",
      "args": ["--directory", "C:\\Zohaib Ahmed\\SalesForce MCP", "run", "sales-usage-coach"]
    }
  }
}
```

**Claude Code**:

```powershell
claude mcp add sales-usage-coach --scope user -- uv --directory "C:\Zohaib Ahmed\SalesForce MCP" run sales-usage-coach
claude mcp list
```

In Claude Code, the prompt is available as `/mcp__sales-usage-coach__sales_usage_review`.

---

## 6. First run against a sandbox

1. Fill in `.env` for the sandbox and set `scope` in `config.yaml`.
2. `uv run mcp dev src/sales_usage_coach/server.py` opens the MCP Inspector. Alternatively,
   connect Claude Code and ask "list the sales users".
3. Check that `list_sales_users` returns exactly your sales team with the right playbook roles.
4. Run `evaluate_rep` on one rep. Read `unavailable` and `config_warnings`; they name the
   missing permission or config value.
5. Adjust `playbooks.yaml` targets to your team's real expectations before reviewing anyone.

## 7. Example questions

- "Use the sales_usage_review prompt for the last 30 days."
- "Which reps have the most gaps this month, and what are the top three team-wide issues?"
- "Evaluate Rep 07 against the SDR playbook. What are they missing?"
- "How has alice@company.com's speed to lead changed compared to last month?"
- "Which AEs have more than 3 stale opportunities or keep pushing close dates?"
- "Do our managers actually use dashboards?"
- "What did Rep 03 do in Salesforce yesterday?"
- "How does alice@company.com use Salesforce: when does she work, mobile or web, and which objects?"
- "Does Bob update stages after each meeting or in bulk?"
- "Did Ali add a dispatch plan when booking orders this month?" (with a rule such as
  `order_has_dispatch_plan`: `check_custom_rules("Ali", 30, "order_has_dispatch_plan")`)
- "Discover how orders are booked in our org and suggest rules." Then: "Approve
  order_has_dispatch_plan, but allow 12 hours."
- "Which custom rules are enabled, and where did each come from?"
- "Give me yesterday's daily digest."
- "Save the team review as 'December team review'."

## 8. Tests

```powershell
uv run pytest
```

All Salesforce responses are mocked (`tests/conftest.py::FakeSF`), so the tests make no
network calls. The security tests check that only SELECT is allowed, that the source has no
write calls, that no sensitive fields are queried, that SOQL quoting is safe, that error
messages contain no secrets, that the integration user identity is checked, and that report
paths are sanitised. They also check that Tooling API calls are SELECT-only HTTP GETs with
validated paging URLs, that only `reports.py` and `rules_store.py` write files, and that SOQL
and Tooling queries never select sensitive fields. Custom rules, discovery (mocked Flow and
validation rule metadata) and suggestions are tested for every check type.

## Known limitations
- Activity on converted leads is found through the converted contact. Speed to lead is measured
  from lead creation, so leads that waited in a queue look slower.
- Skipped-stage detection uses one global stage order. If you have several sales processes,
  set `opportunity.stage_order` or expect some false positives.
- Pipeline hygiene, overdue tasks and stale leads are snapshots of today, so `compare_periods`
  excludes them.
- Public-group scope includes direct user members only (not nested groups or roles).
- `daily_digest` days are UTC days.
- A `timing` rule on a non-date field uses the field's first history entry; a field filled when
  the record was created counts as set at creation.
- Discovery reads at most 60 active flows and 80 validation rules per call (pass `objects` to
  narrow it), and summarises formulas (fields, functions, "X required when Status = Y") rather
  than interpreting them fully.
- One practices document at a time.
