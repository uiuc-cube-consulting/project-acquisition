# CUBE Consulting — Project Acquisition Automation

Automates CUBE's weekday client outreach: sources fresh leads, drafts personalized cold emails, writes pre-approved drafts to a Google Sheet, and sends approved, unsent rows via Gmail — then emails you a short summary. Afterwards it reads the mailbox (read-only) to record who replied, who bounced, and who was out of office, and turns all of it into a metrics dashboard.

## Current campaign: Spring 2027

Outreach runs a semester ahead — the Fall 2026 cycle is underway, so these emails
source projects for **Spring 2027**. `TARGET_TERM`, `CAMPAIGN_START`,
`ALUMNI_TARGET_SHARE` and `ENTERPRISE_TARGET_SHARE` live in
[config/campaign.yaml](config/campaign.yaml), the single source of truth for the
current campaign; an environment variable of the same name still overrides it
for one-off runs. The other settings below are workflow env values:

| Setting | Value | Effect |
|---|---|---|
| `TARGET_TERM` | `Spring 2027` | Named in the subject line and twice in the body. Substituted in Python, never by the model, so it cannot be paraphrased away. |
| `CAMPAIGN_START` | `2026-08-18` | Anyone first emailed on/after this date counts toward the Spring 2027 numbers on the dashboard. |
| `ALUMNI_TARGET_SHARE` | `0.35` | 35% of each batch to UIUC alumni, **65% to everyone else**. |
| `ENTERPRISE_TARGET_SHARE` | `0.35` | 35% of each batch reserved for big, well-known companies (see below). |
| `ENTERPRISE_COMPANIES_PER_RUN` | `12` | How many uncontacted companies from `config/enterprise_targets.yaml` to search per run. |
| `AUTO_APPROVE` | `1` | Drafts are written pre-approved; `send` mails them unattended. |
| `COMPANY_DEDUPE` | on | Excludes known companies during preparation. |
| `PACKET_URL` | *(not set — code default)* | Info-packet link in every first email. Deliberately **not** a GitHub secret: it is a public URL that appears in every email we send. The `fall2026` slug is intentional — the packet's contents are unchanged for Spring 2027, and the tinyurl is a redirect the team owns, so re-pointing it updates emails already sent. |

**Sending is unattended.** `prepare` writes drafts already marked approved and
`send` mails them the same morning, capped at `DAILY_SEND_CAP`. The suppression
list is checked during preparation; sending skips previously contacted addresses
for initial outreach. Follow-ups are a separate, disabled-by-default path. To put a human back in the loop, drop `AUTO_APPROVE` from
`.github/workflows/prepare.yml`.

### Who we email

Apollo's People Search cannot filter by school. UIUC alumni come from the
Sheet's `Alumni` tab (name + company, with Apollo enrichment for missing emails),
the optional CUBE alumni Sheet, or explicitly flagged `Prospects` rows. The
`cube_member` column on `Alumni` selects the warmer former-member template.

`_Selector` in [src/main.py](src/main.py) fills three quotas: 35% alumni
(`ALUMNI_TARGET_SHARE`), 35% non-alumni at large companies
(`ENTERPRISE_TARGET_SHARE`), and the remainder other discovery. With the default
target of 15, rounding gives 5 alumni, 5 enterprise and 5 other slots. Unfilled
slots are offered to the other pools; available contacts and the reveal budget
still limit the final batch.

Other discovery combines manually entered `Prospects` with three rotating
Apollo breadth profiles per run. Enterprise sourcing searches enterprise-tier
profiles and a subset of [config/enterprise_targets.yaml](config/enterprise_targets.yaml)
each run. See [config/search_profiles.yaml](config/search_profiles.yaml) for
the current profiles rather than adding a school filter to an Apollo search.

Preparation excludes known emails/LinkedIn URLs, suppressed addresses,
non-alumni `@illinois.edu` addresses, and companies already in the pipeline.
[config/scoring.yaml](config/scoring.yaml) defines scoring and exclusion settings;
[src/companies.py](src/companies.py) implements company-name/domain matching
against `Leads` and `Companies`. Scores order the alumni and general discovery
pools; enterprise candidates alternate by source, preferring available emails
and then score within each source.

### One company, one conversation

Dedupe used to be per-person (email address + LinkedIn URL), so nothing stopped
the pipeline from working through **eleven people at PwC**, seven at Deloitte and
five each at Microsoft, RSM and United Airlines. Across the Fall cycle, 83 of 497
emails (17%) went to a company already pitched. That reads as spam from the
prospect's side and burns Apollo credits and send slots on an account we had
already contacted.

`src/companies.py` now tracks two identifiers, because neither alone is enough:

- **Normalized name** — works *before* an Apollo reveal, so a known company is
  dropped without spending a credit. Legal suffixes, region tags and generic
  descriptors are stripped, so `RSM US LLP`, `Deloitte Consulting LLP` and
  `Huron Consulting Group` collapse onto `rsm`, `deloitte`, `huron`. Descriptor
  stripping is guarded by `MIN_CORE_LEN`, so `Apex Systems` and `Apex Capital`
  stay distinct rather than both becoming `apex`.
- **Email domain** — only available after the reveal, but catches what a name
  never will: `PwC` and `PricewaterhouseCoopers` both land on `pwc.com`. Free
  providers (gmail, outlook, …) are ignored — they identify a person, not an
  employer.

The running list lives in the Sheet's **`Companies`** tab, seeded with all 420
companies contacted to date. It is auditable and hand-editable: **add a row by
hand and that company is permanently blocked.** Dedupe applies at three points —
the pre-reveal pool filter, within each reveal batch (two founders at the same
new company no longer both cost a credit), and at selection once the domain is
known. Set `COMPANY_DEDUPE=0` to disable.

The dashboard tracks `people per company`, whose target is 1.00.

### Gemini quota (why drafting is batched)

The free tier caps both requests/minute and requests/day, and the daily cap is
the binding one. One Gemini call per lead exhausted it mid-batch: a 15-lead run
lost 11 drafts to 429s **after** their Apollo credits had been spent, and spent
18 minutes asleep in retry backoff — past the workflow's old 15-minute timeout.

Three changes make the daily run fit:

- **Batched drafting** (`DRAFT_BATCH_SIZE`, default 5) — one call drafts five
  contacts, cutting daily requests ~5x. Anything the batch omits is retried
  individually, so a malformed entry costs one email, not the batch.
- **Proactive pacing** (`GEMINI_MIN_INTERVAL_SECONDS`, default 12.5) — stay under
  the per-minute limit instead of tripping it and eating a 60s backoff.
- **`timeout-minutes: 45`** on `prepare`, so a slow run finishes instead of dying.

A drafting shortfall now logs at ERROR and is recorded in the `Runs` tab's
`drafts_failed` column, because every lost draft is a wasted Apollo credit.

### Settings, secrets, and the empty-string trap

The checked-in workflows currently read credentials, sender/footer settings,
summary recipients, `DAILY_PREPARE_TARGET` and `DAILY_SEND_CAP` from GitHub
Actions secrets. Campaign settings (`TARGET_TERM`, `CAMPAIGN_START`,
`ALUMNI_TARGET_SHARE`, `ENTERPRISE_TARGET_SHARE`) come from
`config/campaign.yaml`; `AUTO_APPROVE` is a workflow literal;
`PACKET_URL` uses its code default. See the [production settings table](#6-production-github-actions-secrets).

The maintainer confirmed that `DAILY_PREPARE_TARGET` and `DAILY_SEND_CAP`
should remain GitHub Actions secrets. Change those repository secrets to tune
volume; the workflows continue to read their existing secret references.

This matters more than it looks. **A missing GitHub secret is exported as an
empty string, not as "unset"** — so `${{ secrets.NOPE }}` gives `NOPE=""`, and
`os.environ.get("NOPE", default)` returns `""` because the key does exist. The
damage ranged from loud to silent:

| Setting unset | Old behaviour |
|---|---|
| `DAILY_PREPARE_TARGET` | `int("")` → **ValueError, `prepare` dies on startup** |
| `DAILY_SEND_CAP` | `int("")` → **ValueError, `send` dies on startup** |
| `SENDER_NAME` / `SENDER_PHONE` | outreach signed by nobody, "reach me at ." |
| `ORG_NAME` / `ORG_PHYSICAL_ADDRESS` / `UNSUBSCRIBE_MAILTO` | broken CAN-SPAM footer on real mail |
| `PACKET_URL` | "take a look:" followed by nothing |

`src/env.py` (`env_str` / `env_int` / `env_float` / `env_flag`) treats blank as
absent, so every one of those now falls back to its documented default. Anything
a workflow might pass should be read through those helpers, not
`os.environ.get`.

Scheduled runs are unattended. Keep the source tabs stocked, review failures,
and handle replies and suppression as described under day-to-day operation.

## Metrics dashboard

Open [dashboard/index.html](dashboard/index.html) in a browser to view the
committed snapshot. A maintainer with Sheets access can rebuild it with
`python -m src.main report --open`; this reads Sheets and writes local files.
It does not rescan the inbox. The scheduled `dashboard` workflow runs the inbox
scan before rebuilding the report. Local inbox checks must use
`python -m src.main replies --dry-run --no-classify` against test resources only
(see [Smoke test](#smoke-test)).

`report` writes a **single self-contained HTML file** — no server, no CDN, works
offline — so it can be emailed, dropped in Slack, or published to GitHub Pages
straight from `dashboard/`. It contains aggregate numbers and company names
only: no contact names, no email addresses. `dashboard/data.json` holds the same
figures for anything else you want to build.

The JSON also includes `reply_timing`: all-history reply rates by Central-time
weekday, hour, and weekday × hour, plus elapsed time to the first human reply.
Each recipient counts once at their earliest initial send. Recipients with a
sent follow-up are excluded entirely; bounces leave the delivered denominator,
and automatic replies never count as human replies. Exclusion counts are
included. The timing cohort can therefore differ from the headline metrics.
Replies classified as `ooo` (out of office) are excluded even when their
category is `human`. First-reply delays use the earliest known human reply
across Leads and Replies; Lead timestamps matching known automatic replies
are excluded from that calculation.

`REPLY_TIMING_MIN_SENDS` controls the timing data's small-sample flag (default
30, minimum 1). Pure Python callers can pass `min_sends` to
`metrics.reply_timing()` or `reply_timing_min_sends` to `metrics.compute()`.
Positive-reply rates require that many sends, at least one human reply, and
complete classification of the bucket's human replies; otherwise the rate is
unknown. Latency buckets are <1h, 1–<4h, 4–<24h, 1–<3 days, and 3+ days,
including nights and weekends. Recent sends have had less time to get replies,
and excluding follow-up recipients can bias comparisons; these descriptive
figures alone do not establish that changing send time improves reply rates.
The report displays a weekday × hour heatmap, weekday/hour summaries, and a
reply-delay histogram. Its measure selector switches between human and positive
reply rates; every heatmap cell shows its send count, with small samples greyed
out. The page's data-table toggle exposes the full timing counts and rates.

To preview the dashboard with a few hundred fictional `example.com` contacts,
run this from the repository root (after activating your Python environment):

```bash
python -m src.report_fixture --open
```

This writes `index.html` and aggregate `data.json` to a new temporary folder
and opens the HTML at the timing section in your default browser. It needs no
credentials, does not load `.env`, and never reads Sheets or contacts outreach
services. The preview is prominently labeled synthetic; its patterns are
invented and provide no evidence for changing the send window.

Omit `--open` to print the file path without launching a browser. For a stable
output location, a different fixture seed, or another sample threshold:

```bash
python -m src.report_fixture --out-dir /tmp/reply-timing-preview --seed 36 --min-sends 30
```

Re-running with the same seed produces the same input rows (the report's
generation timestamp still updates). Reusing an output folder replaces its
preview files; output inside the published `dashboard/` directory is rejected.
Fixtures include automatic replies, bounces, follow-ups, incomplete sentiment,
empty and small samples, DST weeks, an early-morning reply, and invalid times.

It answers the questions worth asking about the pipeline:

| Metric | What it means |
|---|---|
| **Reply rate** | People who typed a real answer back, over **delivered** mail. Bounced addresses never reached a human, so counting them would understate the rate. |
| **Interested replies** | Replies Gemini labelled positive — wants a call, asks a qualifying question, or names the right person. The front of the project pipeline. |
| **Delivered / bounce rate** | How many sourced addresses actually exist. This is the accuracy half of lead sourcing, and it doubles as a sender-reputation warning: sustained bounce rates above ~5% get a sender throttled. |
| **Apollo email find rate** | How often a lookup returns an address at all, and — multiplied by the delivered rate — the share of Apollo credits that reach a real person. |
| **Funnel** | Sourced → drafted → sent → delivered → replied, with the conversion at each step. |
| **Alumni bench / runway** | How many people are left on the Alumni tab and how many business days that lasts at the current pace. |

Where the numbers come from: `replies` scans the sending mailbox over IMAP
(read-only — it cannot delete, move, or mark anything), matches each message
back to a lead by threading headers, subject, or sender, and sorts it into
`bounce` / `auto_reply` / `human`. Results land in the **`Replies`** tab and are
mirrored onto `Leads.status` / `Leads.replied_at`. Human replies are labelled
positive / neutral / negative / unsubscribe by Gemini. The `send` workflow runs a separate `replies` step
automatically, so the numbers stay current without anyone remembering to.

### Call-prep brief with every Hot Lead alert

Each lead in a Hot Lead alert email comes with a short brief, which is also saved
in the `brief` column on `Hot Leads` (`src/brief.py`):

| Section | Where it comes from |
|---|---|
| Who | The lead's row on `Leads`: name, title, company, industry, location, stage, UIUC alum or not. No new lookups |
| What they said | The reply excerpt and the classifier's reason |
| Relevant past work | Up to 3 past CUBE projects from `data/past_projects.json`, one per client, each with the keywords it shares with the lead |
| Angles and questions | **Gemini**: 3 project ideas and 5 discovery questions |

Gemini is used only for the last section. Its prompt carries the lead's title,
company, industry, location and stage, the reply excerpt, and the matched past
projects. It never sees an email address, a LinkedIn URL or the person's name.
It's told not to state anything about the company that the prompt doesn't say,
and to phrase anything uncertain as a question. Output is capped (3 ideas,
5 questions, 220 characters each, 3,000 characters per brief). If Gemini isn't
configured or fails, the alert still goes out with the other three sections.
`GEMINI_BRIEF_MODEL` picks the model (default `gemini-2.5-flash`).

### Conversation stages: from reply to signed project

Tracking used to stop at the first reply. Now each Hot Lead has a **`stage`**
dropdown, and the board moves it along as the conversation goes:

| Stage | Means |
|---|---|
| `replied` | They wrote back positively. Every new hot lead starts here |
| `call scheduled` | A first call is on the calendar |
| `call held` | We've had the call |
| `proposal sent` | They have a written project proposal |
| `signed` | They committed to a project. Also sets their `Leads` status to `closed`, so they leave every other queue |
| `lost` | It's not happening. Say why in `lost_reason` |
| `not now` | Interested, but not this semester. Revisit later |

Only change the dropdown; the bot fills in the dates. On every `replies` run
(weekdays, after `send`) and every dashboard build, it compares each row with
the last stage recorded on the `Stage History` tab. Each change is logged there
once and stamped on the row's `stage_updated_at`. `signed`, `lost` and
`not now` end the conversation, so the follow-through reminders stop for that
lead. Rows from before stages existed are set to `replied` as of when they were
flagged.

The dashboard's **After the first reply** section shows, for hot leads flagged
this campaign: the funnel (replied → call → proposal → signed) with the
conversion between steps, the median days spent in each stage, conversations
stuck in one open stage for more than 14 days (`STAGE_STALLED_DAYS`), and which
templates and lead sources the signed projects came from. The stalled list
shows the company, never the person, because the dashboard is public.

### Hot Lead follow-through reminders

`python -m src.main remind` emails the board the Hot Leads that need a nudge
from us. It never contacts the prospect. One grouped email goes to
`DIGEST_RECIPIENT` (falling back to the sending account). If a lead's `owner`
cell holds an email address, that person also gets an email with only their
own items. When nothing is due, nothing is sent.

What it checks, counting business days (weekends and the dates in
`config/blackout_dates.yaml` don't count):

| Reminder | When | How to clear it |
| --- | --- | --- |
| Reply owed | The prospect wrote last in the Gmail thread, more than 2 business days ago (`REMIND_REPLY_OWED_DAYS`) | Reply from the outreach account, or CC it. The next `replies` scan sees the newer message |
| Due | `next_touch` is today or earlier | Move `next_touch` forward or clear it |
| Unowned | No `owner` more than 1 business day after the lead was flagged | Fill in `owner` (a name or an email address) |
| No next step | An `owner` but no `next_step` more than 3 business days after flagging | Fill in `next_step` |

"Who wrote last" comes from the `replies` scan. It reads Gmail's thread id
(`X-GM-THRID`) for every message in `[Gmail]/All Mail`, including our own, and
writes `thread_id` and `waiting_since` on the `Replies` tab. `waiting_since` is
blank once anyone other than the prospect has written after them. A reply sent
from someone's personal address without CCing the outreach account is invisible
to the scan, so it still counts as owed.

Each reminder sent is logged on the `Reminders` tab. The same lead and reason
is repeated at most once every 2 business days. On weekends and blackout dates
`remind` exits without sending unless given `--force`.
`python -m src.main remind --dry-run` prints the emails it would send. It reads
the live Sheet and writes nothing.

The `next_touch` column is new: run `python -m src.main bootstrap` once to add
it to an existing `Hot Leads` tab. The `send` workflow runs `remind` right after `replies`, so it goes out on weekdays
without anyone starting it.

A plain-text version of the same figures is written to the **`Dashboard`** tab
inside the Sheet (`python -m src.main stats`).

## How it works

Three GitHub Actions workflows run on these UTC schedules; CT shifts with daylight saving:

| Workflow | UTC schedule | CT (winter / summer) | Does |
|---|---|---|---|
| [prepare](.github/workflows/prepare.yml) | 12:00 M–F | 06:00 / 07:00 | Sources, filters and scores contacts; fills three quotas; drafts up to `DAILY_PREPARE_TARGET` emails; writes `Leads`, pre-approved `Drafts`, `Companies`, `Runs` and the Sheet dashboard |
| [send](.github/workflows/send.yml) | 16:00 M–F | 10:00 / 11:00 | Sends approved, unsent drafts up to `DAILY_SEND_CAP`, spaced by `SEND_INTERVAL_SECONDS` (30); updates sent records and emails a summary; then runs a separate inbox scan |
| [dashboard](.github/workflows/dashboard.yml) | 13:00 Mon | 07:00 / 08:00 | Rescans replies, rebuilds the HTML/JSON dashboard and commits it |

The `send` CLI command sends mail and the summary; it does **not** invoke
`replies` itself. The workflow provides that second step. Both workflows that
scan replies allow a scan failure without failing the whole job.

### The `approved` column

`prepare` writes each draft as a row in the **`Drafts`** tab. With `AUTO_APPROVE=1`
(the current workflow setting) those rows arrive already ticked and the morning `send` job
mails them. Without it, a human sets **`approved`** to `yes`/`TRUE` and only
those rows go out. Either way `send` mails exactly the rows that are approved
and unsent — clearing `approved` before the send job reads the Sheet removes it from that run. The Sheet is the single source of truth. Sending is one-way
(SMTP); the only inbox access anywhere in the pipeline is the read-only IMAP scan
that records what came back, and it never approves or sends anything.

## Repository layout

```
src/
  main.py               # CLI: prepare / send / replies / report / stats / bootstrap
  models.py             # Pydantic: Lead, Draft, Reply, TemplateType
  metrics.py            # Every dashboard number, computed in one place
  replies.py            # Read-only IMAP scan: replies / bounces / auto-replies
  report.py             # Builds the standalone HTML dashboard
  report_template.html  # That dashboard's markup, CSS and charts
  dashboard.py          # Plain-text metrics into the Sheet's `Dashboard` tab
  env.py                # Env readers that treat a blank value as unset
  companies.py          # Company-level dedupe: normalization + the running list
  templates.py          # Outreach templates, former-member variant and footer
  past_projects.py      # Loads + matches past CUBE projects (credibility line)
  scoring.py            # Weighted lead scoring + hard filters
  template.py           # Industry → template router
  draft.py              # Gemini personalization (fills {term} in Python)
  sheets.py             # Google Sheets data layer
  gmail_send.py         # Gmail SMTP send (App Password, send-only)
  follow_up.py          # one safe follow-up per person (off unless ENABLE_FOLLOW_UPS=1)
  summary.py            # Daily summary email
  sourcing/
    apollo.py           # Apollo People Search wrapper (lead discovery)
    cube_alumni.py      # Read CUBE alumni Sheet
config/
  scoring.yaml          # Tune lead scoring weights here
  industry_template_map.yaml  # Map industry → template
  search_profiles.yaml  # Rotating breadth + enterprise Apollo profiles
  enterprise_targets.yaml # Named companies for enterprise sourcing
data/
  past_projects.json    # Past projects used for credibility matching
dashboard/
  index.html            # Built by `report` — the shareable metrics page
  data.json             # The same metrics as JSON
.github/workflows/
  prepare.yml           # 12:00 UTC M-F (source + draft, auto-approved)
  send.yml              # 16:00 UTC M-F (send + separate inbox scan)
  dashboard.yml         # 13:00 UTC Mon (weekly metrics refresh + commit)
```

### Sheet tabs

[TAB_HEADERS in src/sheets.py](src/sheets.py) currently defines **nine** tabs.
`bootstrap` creates missing tabs and repairs their headers; it can also remove
the default `Sheet1`. [src/dashboard.py](src/dashboard.py) creates `Dashboard`
separately when metrics are refreshed, bringing the total to ten.

| Tab | Purpose |
|---|---|
| `Leads` | Contacts in the pipeline, status, timestamps and message IDs |
| `Drafts` | Email content, `approved`, send timestamps and errors |
| `Alumni` | UIUC alumni input; `cube_member` marks former CUBE members |
| `Prospects` | Manually entered contacts with known email addresses |
| `Suppression` | Addresses to exclude during preparation |
| `Companies` | Company names/domains excluded during preparation |
| `Replies` | Inbox scan results, one row per person per category; rebuilt on a live scan |
| `Runs` | Preparation sourcing, reveal and draft counts |
| `Hot Leads` | One row per positive reply, added by the inbox scan; `owner`, `next_step`, `next_touch`, `stage` and `lost_reason` are for the board |
| `Stage History` | Written by the bot: one row each time a Hot Lead's `stage` changes (`email, from, to, at`). Don't edit |
| `Dashboard` | Aggregate Sheet metrics, written separately |

There is no `Approvals` entry in `TAB_HEADERS`; approval uses `Drafts.approved`.
Positive replies set `Leads.status` to `hot`, appear in `Replies`, and are added
to `Hot Leads` once. Each scan that adds any sends one email listing them to
`DIGEST_RECIPIENT` (or `GMAIL_ADDRESS`), with a link to each reply in Gmail.

## One-time setup

Production provisioning below is for maintainers. Contributors working on an
issue do not need production credentials or new personal Apollo/Gemini keys.
Start with [Local test](#5-local-test).

### 1. Apollo API key

Use the organization's existing `APOLLO_API_KEY` for live sourcing. The client
uses People API Search for candidates and Bulk People Enrichment for email
reveals; see [src/sourcing/apollo.py](src/sourcing/apollo.py). Search does not
reveal an email; enrichment spends credits. Reveals happen near selection, with
a budget of twice `DAILY_PREPARE_TARGET`, so failed lookups and exclusions can
make credit use exceed the final number of drafts.

If `APOLLO2_API_KEY` is also set, the client switches to it for the rest of the
run once `APOLLO_API_KEY` returns "insufficient credits".

When Apollo can't reveal emails at all, `HUNTER_API_KEY` (Hunter.io) takes
over where it can (see [src/sourcing/hunter.py](src/sourcing/hunter.py)):
Alumni tab rows go through Hunter's Email Finder, and the remaining slots are
filled from `config/enterprise_targets.yaml` via Domain Search. Hunter can't
look up Apollo discovery leads, because Apollo's search hides their last
names. Each run spends only its share of the credits left in Hunter's billing
cycle (capped by `HUNTER_MAX_CREDITS_PER_RUN`), and emails below
`HUNTER_MIN_SCORE` (default 70) are skipped to protect the bounce rate.

Apollo does not identify UIUC alumni by school. See [Who we email](#who-we-email)
and [config/search_profiles.yaml](config/search_profiles.yaml) for targeting.
Without an Apollo key, preparation uses Sheet sources with existing emails;
alumni rows needing an email lookup cannot be enriched.

### Source tabs: `Prospects` and `Alumni`

`Prospects` columns are `name`, `title`, `company`, `email`, `linkedin`,
`industry`, `location`, `is_uiuc_alum`. Name and a valid email are required;
the other fields improve scoring and drafting. Flag only confirmed UIUC alumni.

`Alumni` columns are `name`, `company`, `linkedin`, `title`, `industry`,
`location`, `email`, `cube_member`. The team identifies alumni using LinkedIn's
Alumni tool and enters them here. Name + company suffice for Apollo lookup;
name + email allow sourcing without a lookup. Every row is treated as an alum
and competes within the alumni quota. Mark `cube_member` true only for former
CUBE members. Live preparation caches resolved emails or `NOT_FOUND` in this
tab so failed lookups are not repeatedly charged.

### 2. Gemini API key

Maintainers configure the organization's `GEMINI_API_KEY`. Drafting uses the
model named by `GEMINI_DRAFT_MODEL` (default `gemini-2.5-flash`, in
[src/draft.py](src/draft.py)); reply sentiment uses `GEMINI_CLASSIFY_MODEL`
(default `gemini-3.5-flash-lite`, in [src/replies.py](src/replies.py)). Both are
GitHub Actions repository **variables**, not secrets, so a retired model can be
swapped under Settings → Secrets and variables → Actions → Variables without a
code change. Unset, they fall back to the defaults. Requests are paced and drafts are batched,
but quota exhaustion can still cause drafting shortfalls. Do not create a
personal key to experiment with real contact details or reply text.

### 3. Google Cloud and Gmail setup

Create a Google Cloud project in the [Cloud console](https://console.cloud.google.com/),
enable the Google Sheets and Drive APIs, and create a service account with a
JSON key. Its JSON becomes `GOOGLE_SERVICE_ACCOUNT_JSON`. For local test
resources, `GOOGLE_SERVICE_ACCOUNT_FILE` can instead point to a private key file
(the code defaults to `service_account.json`). Never commit either credential.

The service account accesses Sheets. Gmail uses a separate account and App
Password over SMTP and read-only IMAP; the bot does not use the Gmail API or
domain-wide delegation. On the sending account, enable
[2-Step Verification](https://myaccount.google.com/security), create an
[App Password](https://myaccount.google.com/apppasswords), and configure
`GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`. The account must permit IMAP access.
`you@example.com` is a placeholder in examples, not a usable Gmail account.

### 4. Create the outreach Sheet

Create the workbook and share it with the service account as Editor. Set
`SHEET_ID` to the identifier between `/d/` and `/edit` in its URL. A maintainer
initializes it with `bootstrap` as part of provisioning; that command writes
to Sheets and has no dry-run option.

Optionally share a separate CUBE alumni workbook with the service account as
Viewer and set `ALUMNI_SHEET_ID`. Its `Alumni` worksheet is read by
[src/sourcing/cube_alumni.py](src/sourcing/cube_alumni.py).

To avoid overlapping sponsorship outreach, optionally share the sponsorship
workbook with the **same service account as Viewer** and set
`SPONSORSHIP_SHEET_ID` to its workbook ID. For scheduled preparation, add the
ID as a repository Actions secret named `SPONSORSHIP_SHEET_ID`;
[prepare.yml](.github/workflows/prepare.yml) passes it to the bot.

During `prepare`, the bot reads `Sponsors` (`company`, `status`) and `Leads`
(`email`) without modifying that workbook. Every company on `Sponsors` is
excluded from new outreach, regardless of status, using the existing company
normalization (for example, `Acme Corp.` matches `Acme Corporation`). This
exclusion applies even with `COMPANY_DEDUPE=0`. `Leads` excludes the listed
email addresses after trimming whitespace and ignoring case; it does not
exclude everyone at those people's companies.

An unset or blank `SPONSORSHIP_SHEET_ID` leaves targeting unchanged. An
unreadable workbook or tab logs a warning and preparation continues without
cross-bot exclusions. A successful read logs the distinct company and email
counts; `Runs` records them in `cross_bot_sponsor_companies` and
`cross_bot_people`. These count exclusions loaded, not candidates rejected.
Unset or failed reads record zero counts. `prepare --dry-run` never reads
the sponsorship workbook. Tests use fake worksheets; a maintainer validates
access and behavior against the real workbooks.

### 5. Local test

Use Python 3.11 (the workflow version) and git. Claim an issue using its
**Assignees** field in the GitHub sidebar. The `claimed-by:username` label is
synced automatically from that field; a comment is not a claim. Take one issue
at a time. If GitHub does not let you assign yourself, ask a maintainer to set
the assignee rather than treating a comment as ownership. Branch from `main`; **never push
directly to `main`**, which scheduled workflows use for production.

Changing or clearing the assignee updates/removes only the corresponding
`claimed-by:` labels; area, size and status labels are preserved. Multiple
assignees get a label each. Do not edit claim labels manually: **Assignees is
the source of truth**. Maintainers can run **Actions → Issue claim labels →
Run workflow** to backfill all open issues after enabling the workflow.

From a fresh clone, in Bash:

```bash
git clone https://github.com/uiuc-cube-consulting/project-acquisition.git
cd project-acquisition
git switch -c feat/18-offline-prepare
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -c "import src.main; print('ok')"
python -m pytest
python -m src.main prepare --dry-run
python -m src.main send --dry-run --help
python -m src.main replies --dry-run --help
```

In Windows PowerShell, create the environment with `py -3.11 -m venv .venv`
and activate it with `.\.venv\Scripts\Activate.ps1`; the remaining Python
commands are the same. The send/replies help commands exit before running a
pipeline. No credentials or `.env` are needed for these checks.

Before testing, move any real `.env` out of the repository and its parent
folders: the CLI's `load_dotenv()` searches upwards. Keep it private and restore
it afterward. `.env.example` documents available settings; copying it is
optional and unnecessary for an offline preview. To guarantee offline drafting
even if a key is already exported, use `GEMINI_API_KEY= python -m src.main prepare --dry-run`
in Bash, or set `$env:GEMINI_API_KEY = ''` before running the command
in PowerShell.

`prepare --dry-run` never constructs a Sheet client, bootstraps tabs, reads or
writes the Sheet, or calls Apollo, Hunter or Gmail. It scores and selects seven
fictional fixture contacts using the real selection logic and an empty company
registry. Their addresses use distinct reserved `example.com` subdomains so
company-domain dedupe can run without treating them all as one employer.
The fixtures include alumni, non-alumni, a former CUBE member and all four
industry templates. Enterprise slots have no enterprise fixtures and backfill
from the other pools. A lower preparation target or different quota settings
can select fewer fixtures.

With `GEMINI_API_KEY` unset or blank, expect an **OFFLINE PREVIEW** banner, a
selection report (quota, score, template and matched past projects for each
selected lead), then every selected draft. Templates are filled locally using
the first name, industry, campaign term and top matched past project; absent
matches get a generic credibility line. The info-packet link and unsubscribe
footer remain visible. The preview uses a fictional sender and an explicit
placeholder when the postal address is unset. Nothing is approved or sent.

If a nonblank Gemini key is present, the same dry run uses the existing Gemini
drafting path for the fictional contacts; it still never accesses the Sheet
or live sourcing services. Do not create a personal key to test this issue.
`send --dry-run` and `replies --dry-run` are not credential-free; maintainers
handle those integration checks below using isolated test resources.

### Running tests

The suite in `tests/` runs offline: no `.env`, no credentials, and nothing
touches Apollo, Gmail, Gemini, or the Sheet.

```bash
python -m pip install -r requirements-dev.txt  
pytest                                        
pytest tests/test_env.py -v                  
```

Run it from the repo root. `scoring.py` and `template.py` open `config/*.yaml`
relative to the current directory, so running from inside `tests/` breaks
them. `pyproject.toml` points pytest at `tests/` and puts the repo root on the
import path, which is why plain `pytest` can import `src`.

New tests go in `tests/test_<module>.py`, named after the file in `src/` they
cover, and must keep the suite offline. Set environment variables with
pytest's `monkeypatch` fixture rather than the real environment, fake network
clients instead of calling them, and use only made-up `example.com` addresses
in fixtures.

### 6. Production: GitHub Actions secrets

Maintainers configure repository secrets under Settings → Secrets and
variables → Actions. This table describes the current references in
[prepare.yml](.github/workflows/prepare.yml), [send.yml](.github/workflows/send.yml)
and [dashboard.yml](.github/workflows/dashboard.yml).

| Secret | Purpose / example |
|---|---|
| `APOLLO_API_KEY` | Organization's Apollo key |
| `APOLLO2_API_KEY` | Optional fallback Apollo key, used once the first is out of credits |
| `HUNTER_API_KEY` | Optional Hunter.io key, used when Apollo can't reveal emails |
| `GEMINI_API_KEY` | Organization's Gemini key |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Service-account JSON for Sheets |
| `SHEET_ID` | Outreach workbook ID |
| `ALUMNI_SHEET_ID` | Optional separate CUBE alumni workbook ID |
| `SPONSORSHIP_SHEET_ID` | Optional sponsorship workbook ID; excludes Sponsors companies and Leads email addresses during preparation |
| `GMAIL_ADDRESS` | Sending account; placeholder `you@example.com` |
| `GMAIL_APP_PASSWORD` | Sending account's App Password |
| `ORG_NAME` | Organization name, such as `CUBE Consulting` |
| `ORG_PHYSICAL_ADDRESS` | Actual postal address for live mail; placeholder `123 Main St`. Live preparation refuses a blank value |
| `UNSUBSCRIBE_MAILTO` | Monitored unsubscribe address; placeholder `you@example.com` |
| `SENDER_NAME` | Sender's name; placeholder `Jane Doe` |
| `SENDER_PHONE` | Sender's phone; placeholder `202-555-0100` |
| `APPROVER_EMAIL` | Summary recipient; placeholder `you@example.com` |
| `DIGEST_RECIPIENT` | Fallback summary recipient if `APPROVER_EMAIL` is blank |
| `DAILY_PREPARE_TARGET` | Preparation target; unset/blank defaults to 15 |
| `DAILY_SEND_CAP` | Send cap; unset/blank defaults to 10 |

If both summary-recipient settings are blank, summaries go to `GMAIL_ADDRESS`.
Despite its name, `APPROVER_EMAIL` only chooses the summary recipient.
The current workflows set `AUTO_APPROVE=1`, so triggering live preparation can
queue mail for the next scheduled send without human review. Maintainers must
complete a controlled integration check before enabling production schedules.

## Smoke test

Step 1 is the credential-free contributor check described under Local test.
The remaining integration steps require a **maintainer-provisioned test Sheet,
a dedicated test mailbox and organization-managed test credentials**. Use only fictional contacts such
as `Jane Doe` at `you@example.com`; never copy production data into the test
Sheet, logs, fixtures or PR. The test Sheet needs initialized headers and a
synthetic approved draft to exercise send preview: prepare's dry run does not
persist its drafts.

1. Preview preparation with `python -m src.main prepare --dry-run`.
   With no `.env` and no exported Gemini key, expect the offline banner,
   selection report and locally rendered drafts. No credentials are required,
   no services are contacted, and no Sheet tabs, headers or rows are changed.
   If a Gemini key is present, only drafting uses that API; the Sheet and live
   sourcing remain untouched.
2. Preview sending with `python -m src.main send --dry-run`.
   Set `DAILY_SEND_CAP=1` in the test environment first. Sheets access is
   required, and `GMAIL_ADDRESS`/`GMAIL_APP_PASSWORD` must be set because the
   sender constructor reads them (dummy values suffice for SMTP dry run).
   Expect a would-send log for the synthetic approved, unsent draft and no
   SMTP send, sent timestamp or summary. **This can still write `send_error`
   cells for duplicate drafts or errors.** It does not scan replies.
3. Preview inbox matching with
   `python -m src.main replies --dry-run --no-classify`.
   This connects to the test mailbox over read-only IMAP using valid test Gmail
   credentials and reads the test Sheet. It prints matched results without
   writing reply/status rows. `--no-classify` skips Gemini; `--dry-run` alone
   does not skip classification. With no matching test messages, zero matches
   is expected. It never creates a `Hot Leads` row or sends an alert.
4. **Maintainer-only final live check:** in an isolated test configuration,
   initialize tabs with `bootstrap`, prepare a small controlled batch, verify
   `Drafts.approved`, send to a maintainer-controlled test recipient, and reply
   from that mailbox. Run the inbox scan and verify `Replies`, `Leads.status`
   (`hot` for a positive classified reply, otherwise `replied` for a human
   reply), `replied_at`, the summary and both dashboards. Only this final step
   may omit `--dry-run`. Keep test recipient details private and publish only
   aggregate outcomes. Do not trigger production workflows as a smoke test.

## Day-to-day operation

- Keep `Alumni` and `Prospects` stocked and maintain enterprise targets.
  The scheduled prepare workflow auto-approves initial drafts; daily manual
  approval is not required. For manual review, set `AUTO_APPROVE=0` in
  `prepare.yml` and explicitly clear any existing approvals that should wait.
  Review new rows and set `Drafts.approved` to `yes`/`TRUE` before sending.
- Check workflow logs and `Runs` for sourcing or drafting shortfalls. Preparation
  targets 15 by default, while sending caps at 10; approved drafts can accumulate.
- After the send workflow, check the summary and `Replies`. The workflow's
  separate IMAP scan records human replies, auto-replies and bounces; Gemini
  labels human sentiment when available. Staff still respond to people manually.
- The inbox scan adds hard bounces (`hard bounce: <reason>`) and unsubscribe
  replies (`unsubscribe reply`) to `Suppression` by itself, once each. A reply
  that is just "unsubscribe", "remove me" or "stop emailing me" is caught by a
  strict keyword match even when Gemini is unavailable; anything subtler needs
  Gemini's `unsubscribe` label. For other do-not-contact requests, add the
  address to `Suppression` by hand. Both `prepare` and `send` check it, so
  pending drafts to that address are skipped.
- Review Sheet metrics and the weekly HTML dashboard. A failed reply scan can
  leave metrics stale even when sending succeeds. Follow-ups are disabled unless
  `ENABLE_FOLLOW_UPS=1` (see [Follow-ups](#follow-ups)); staff handle repeat
  outreach manually by default.

## Tuning

| Change | Current control |
|---|---|
| Batch size / daily send cap | Repository secrets `DAILY_PREPARE_TARGET` / `DAILY_SEND_CAP`, defaults 15 / 10. Change the secrets currently referenced by the workflows; there is no literal `DAILY_SEND_CAP: "10"` to edit |
| SMTP spacing | `SEND_INTERVAL_SECONDS` in `send.yml`, currently 30 seconds |
| Manual review | `AUTO_APPROVE` in `prepare.yml`; 1 auto-approves new initial drafts, 0 leaves them unchecked |
| Audience mix | `alumni_target_share` and `enterprise_target_share` in [config/campaign.yaml](config/campaign.yaml). Alumni and enterprise slots are rounded; general discovery gets the remainder |
| Apollo rotation | `DISCOVERY_PROFILES_PER_RUN` and [config/search_profiles.yaml](config/search_profiles.yaml); breadth profiles rotate, enterprise-tier profiles run each time when the enterprise share is positive |
| Named enterprise searches | [config/enterprise_targets.yaml](config/enterprise_targets.yaml) and `ENTERPRISE_COMPANIES_PER_RUN`, currently 12 |
| Ranking | [config/scoring.yaml](config/scoring.yaml); scoring weights do not replace audience quotas |
| Company exclusions | [src/companies.py](src/companies.py) and the `Companies` tab; `COMPANY_DEDUPE` defaults on |
| Templates / routing | [src/templates.py](src/templates.py) and [config/industry_template_map.yaml](config/industry_template_map.yaml) |
| Gemini models | Repository variables `GEMINI_DRAFT_MODEL` / `GEMINI_CLASSIFY_MODEL`; unset uses the code defaults `gemini-2.5-flash` / `gemini-3.5-flash-lite` |
| Gemini batching / pacing | `DRAFT_BATCH_SIZE` (default 5) and `GEMINI_MIN_INTERVAL_SECONDS` (default 12.5); add workflow env overrides if needed. Missing batch drafts are retried individually |
| Campaign / packet | `target_term` and `campaign_start` in [config/campaign.yaml](config/campaign.yaml), and optional `PACKET_URL` |
| Bounce circuit breaker | `BOUNCE_WINDOW_DAYS` (14), `BOUNCE_PAUSE_RATE` (0.05), `BOUNCE_MIN_SENDS` (50), `BOUNCE_SOURCE_LIMIT` (0.08), `BOUNCE_SOURCE_MIN_SENDS` (25); see [Bounce circuit breaker](#bounce-circuit-breaker) |

Keep the volume caps in repository secrets, as confirmed by the maintainer.

### Follow-ups

Off by default. With `ENABLE_FOLLOW_UPS=1`, `prepare` drafts **one** follow-up
per person (`src/follow_up.py`), and only when all of these hold:

- the first email went out at least 4 business days ago
  (`FOLLOW_UP_AFTER_BUSINESS_DAYS`; weekends and blackout dates don't count),
  and it didn't bounce
- the person hasn't replied, and **nobody else at their company has either**
  (matched by company name and email domain; free-mail domains like gmail.com
  never count as a company)
- they aren't on `Suppression` and didn't send an unsubscribe-like reply
- no auto-reply says they've left the company (an ordinary out-of-office is fine)
- today isn't a weekend or blackout day

A follow-up is a threaded reply: `Re:` plus the original subject, with
`In-Reply-To`/`References` pointing at the first email, so it lands in the same
conversation. The text is `FOLLOW_UP` in `src/templates.py`, with the usual
unsubscribe footer. It's approved the same way as new outreach (`AUTO_APPROVE`).
Follow-ups count against `DAILY_SEND_CAP`, but `send` mails new outreach first
and gives follow-ups only the slots left over, so they can never crowd out
reaching new people.

**Turning it on:**

1. See who would get one: `python -m src.main follow-ups` prints every first
   email with either FOLLOW UP or the reason it's skipped, plus a tally by
   reason. It writes nothing.
2. Clear the old backlog of unsent follow-up drafts from the old human-approval
   flow: `python -m src.main follow-ups --expire-stale` shows how many there are,
   and `--expire-stale --apply` marks them `skipped: expired follow-up` with
   `approved` cleared. No rows are deleted, and `send` skips them.
3. Add `ENABLE_FOLLOW_UPS: "1"` to the `prepare` workflow's env.

### Bounce circuit breaker

Bounces are the fastest way to get the outreach account's mail filed as spam,
for every recipient, not only the bad addresses. Google's
[sender guidelines](https://support.google.com/a/answer/81126) expect bounce and
complaint rates well under a few percent. So before `send` mails anything, it
looks at the **first emails sent in the last 14 days** (follow-ups go to
addresses that already took our mail, so they don't count). A bounce is a
`bounce` row on `Replies` or a `Leads` status of `bounced`.

| Situation | What `send` does |
|---|---|
| Over **5%** bounced, across at least **50** sends | Sends nothing this run, logs why, and emails the board once (logged on the `Reminders` tab) |
| One lead source over **8%**, across at least **25** of its sends | Holds that source's first emails (`send_error` = `held: …`) and sends everything else. Held drafts stay approved and go out on the first run after the source recovers |
| Fewer sends than that | Nothing. Ten sends with one bounce is noise, not a crisis |

Why these numbers: 14 days is enough mail to judge at our volume, and short
enough that a fixed source recovers within two weeks. 5% is where we're clearly
in trouble rather than unlucky. 8% per source catches a bad source (for
example, guessed alumni addresses) before it drags the whole account over 5%.

There's nothing to reset. While paused nothing new goes out, so old bounces
age out of the window and sending resumes by itself. To send anyway, run the
`send` workflow by hand with **force** checked. The dashboard shows the rolling
rate under "Performance by lead source", plus an alert while sending is paused
or a source is held. Each setting in the Tuning table can be overridden with a
workflow env var.

## Cost and limits

Apollo email enrichment consumes credits even when a revealed contact is later
filtered out or drafting fails. `Runs` records attempted reveals, emails found
and draft failures. Gemini quotas depend on the organization's allocation;
batching and pacing reduce requests but do not guarantee every draft succeeds.
Check actual service usage rather than assuming a fixed daily cost.

## Out of scope

- LinkedIn auto-DM
- Phone outreach
- LOI / contract automation
- Multi-step nurture beyond the optional single follow-up

The HTML dashboard is implemented; see [Metrics dashboard](#metrics-dashboard).

## Maintenance notes for successors

- Cron expressions are UTC and do not adjust for daylight saving. Use the
  schedule table above when planning local checks.
- Maintain [data/past_projects.json](data/past_projects.json) in the schema read
  by [src/past_projects.py](src/past_projects.py). The original source document
  is not checked into this repository.
- Keep PRs scoped to one issue and include `Closes #5` for this documentation
  change. Before review, run the import and tests from Local test and check the
  diff for credentials, local `.env` files and real contact data. Use fictional
  examples at `example.com`; never publish Sheet contents or inbox screenshots.

### Send bookkeeping failures

After Gmail accepts outreach, `send` records timestamps and message IDs in one
Drafts batch and updates Leads in a separate batch. Sheets HTTP 429 writes retry
at most four times (1, 2, then 4 seconds); recovery never retries Gmail. Both tabs
are attempted independently. Unconfirmed writes are logged with the recipient,
Drafts row, timestamp, message ID and affected tab, and included in the summary
under “Sent but not recorded — check the Sheet.” The command exits nonzero.
Reconcile these messages against Gmail before rerunning.

A durable Drafts timestamp removes that draft from the next run. A durable Leads
`sent_at` prevents initial outreach from being resent through the deduplication
guard. Follow-ups intentionally bypass that guard: if their Drafts write fails,
a Leads record alone does not prevent resending that follow-up. If neither tab
has a durable record, a second run may resend initial outreach too. This is not
an exactly-once delivery guarantee; process interruption between Gmail acceptance
and the batch writes has the same risk. The daily cap counts Drafts timestamps,
so missing Drafts records can also undercount sends.

Compared with the old per-message writes, batching widens the interruption
window: a timeout, cancellation, or process kill before the writes can leave
**every accepted send in the batch** unrecorded, without a summary. Previously,
completed earlier iterations normally had durable records; only the current
send was exposed. A persistent Drafts failure now also leaves the whole batch
unmarked, instead of stopping at the first affected message. Initial outreach
is protected if Leads succeeds, but pending follow-ups can resend even when
Leads records `last_follow_up_at`. Follow-ups bypass the initial-contact guard.
The new flow deliberately finishes sending before attempting bookkeeping so
Sheets errors do not prevent later sends, as requested in issue #51.

Preventing these interruption resends requires a broader delivery design (for
example, a durable send journal with reconciliation or incremental checkpoints).
Per-message checkpoints trade the constant Sheets call count for a smaller risk
window; a journal needs durable storage and recovery rules, and SMTP still has
an ambiguous acceptance boundary. Those changes are outside this batching fix.
Missing Leads rows are reported as unrecorded even when the other Leads updates
succeed; summary pending counts appear as `unknown` if the post-send read fails.

### Failed draft retries

Send retries temporary failures up to `MAX_SEND_ATTEMPTS` (default 3).
Drafts records failed sends in the appended `send_attempts` column. Run
`bootstrap` to add this column to an existing Sheet before sending.
Permanent recipient rejections use a `permanent:` error prefix and stop
immediately. Drafts marked `skipped:` also stay out of the send queue.
After correcting a failed draft, clear its `send_error` and reset
`send_attempts` to 0 to make it eligible again. The send summary reports
how many drafts reached the retry limit during that run.
