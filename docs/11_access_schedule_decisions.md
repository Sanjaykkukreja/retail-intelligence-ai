# Sign-in, schedule, decisions review, email: how they work and how to switch them on

## 1. Sign-in and roles

**Model.** A company (one client setup) has members. Each member has one role. The screens check permissions, never
role names, so roles can change without touching the screens.

| Role | Can |
|---|---|
| viewer | see everything, change nothing |
| manager | ask agents, answer their questions, run routines |
| approver | manager + approve or reject recommendations and actions, see AI spend |
| admin | everything, incl. business rules, the schedule and people |

**Sign-in modes**, picked automatically from what is in Secrets, strongest first:
- **Email and password** (`ADMIN_EMAILS` + `ADMIN_PASSWORD`): our own sign-in screen. You sign in as admin with the
  password you set in Secrets, add each person in the app with a first password, and they choose their own at first
  sign-in. "Keep me signed in on this browser" keeps them in for 30 days (Safari: renewed on every visit, at most 7
  days without a visit). Passwords are stored only as salted hashes; 5 wrong tries lock an account for 15 minutes;
  resetting a password or removing a person signs them out of every browser. (If Google sign-in is also set, Google wins.)
- **Google sign-in** (`[auth]` block): each person signs in with their own Google account; only members and
  `ADMIN_EMAILS` get in. We never see or store passwords.
- **App password** (`APP_PASSWORD`): one shared password, everyone is "shared login" with `APP_PASSWORD_ROLE`
  (default approver). Interim protection.
- **Open demo** (nothing set): anyone with the link is admin; the side bar says so.

Every approval, rejection, rule change and sign-off is stored with the person's email. Members are saved in Supabase
with the rest of the history. Each person keeps their own six tiles on Today.

Later, without redesign: Microsoft sign-in (same `[auth]` block, different provider), approval limits by amount,
department-scoped approvers, several companies in one deployment (rows are already keyed by company).

### Switch on email and password sign-in (5 minutes) - recommended
1. share.streamlit.io, your app, **Manage app**, the three dots, **Settings**, **Secrets**.
2. Add near the top (above any line that starts with `[`), with your own email and a strong password:
   ```
   ADMIN_EMAILS = "your.email@gmail.com"
   ADMIN_PASSWORD = "a-long-password-only-you-know"
   ```
3. Save. The app restarts and shows the sign-in screen. Sign in with that email and password, tick
   "Keep me signed in on this browser".
4. **Agents and data, People and access, Add a person**: email, name, role, **Add person**. The app shows a first
   password once (for example `Lotus-amber-482`). Send the person the app link and that password.
5. They open the link, sign in, choose their own password, and stay signed in on that browser.
6. Forgot password: **Reset password** shows a new first password. Someone leaves: **Remove access**.

### Switch on the app password (2 minutes)
1. share.streamlit.io, your app, **Manage app**, the three dots, **Settings**, **Secrets**.
2. Add near the top (above any line that starts with `[`):
   ```
   APP_PASSWORD = "choose-a-long-password"
   APP_PASSWORD_ROLE = "approver"
   ```
3. Save. The app restarts and asks for the password.

### Switch on Google sign-in (about 15 minutes)
1. Go to console.cloud.google.com, create a project (e.g. "Retail Intelligence").
2. **APIs and Services, OAuth consent screen**: External, app name, your email as support and developer contact.
   Add yourself under Test users (or publish the app later).
3. **Credentials, Create credentials, OAuth client ID**, type **Web application**.
   Authorised redirect URI: `https://retail-intelligence-ai-mtf3t4kwzzd3l57fpbaappn.streamlit.app/oauth2callback`
4. Copy the client ID and client secret.
5. In Streamlit Secrets: put `ADMIN_EMAILS` with the other plain keys at the top, and the `[auth]` block at the
   **very end** (everything below a `[...]` line belongs to that block):
   ```
   ADMIN_EMAILS = "your.email@gmail.com"

   [auth]
   redirect_uri = "https://retail-intelligence-ai-mtf3t4kwzzd3l57fpbaappn.streamlit.app/oauth2callback"
   cookie_secret = "any-long-random-text-at-least-32-characters"
   client_id = "paste client ID"
   client_secret = "paste client secret"
   server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"
   ```
6. Save, open the app, **Sign in with Google**. Add colleagues in **Agents and data, People and access**.

## 2. Agents on a schedule

Set it in **Agents and data, Schedule**: fixed times of day (e.g. 07:30, 13:30, 19:30), or every N hours inside a
window (e.g. every 3 hours, 08:00 to 20:00), on chosen weekdays, India time. Optional: email the owner a short summary
after a run that finds something new.

A run checks outcomes and runs the routines (hand-overs, actions prepared for approval). It never sends anything
outside on its own.

Two things trigger runs:
- **GitHub Actions** wakes every 15 minutes and runs the agents only when a scheduled time has passed. This works even
  when nobody has the app open. It shares state with the app through Supabase.
- **The app** catches up when someone opens it, and picks up runs GitHub did while it slept.

### Switch on the GitHub schedule (5 minutes)
1. github.com/Sanjaykkukreja/retail-intelligence-ai, **Settings**, **Secrets and variables**, **Actions**,
   **New repository secret**.
2. Name `SUPABASE_DB_URL`, value: the same string as in Streamlit Secrets (no brackets). Save.
3. Optional, for the owner summary email: add `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`,
   `DEMO_EMAIL_TO` with the same values as in Streamlit.
4. **Actions** tab, **Agent schedule**, **Run workflow**, tick "Run the agents now", **Run**. After about 2 minutes it
   shows a green tick.
5. In the app: **Agents and data, Schedule, Recent runs** shows a run with source "scheduler".

Notes: GitHub may start scheduled runs 5 to 20 minutes late. On a public repo GitHub pauses scheduled runs after 60
days without a commit; one click on the Actions tab turns them back on.

## 3. Actions taken (what we did and what it should do)

Results take time, so the app does not pretend to measure on day one. At approval it records the KPI the decision
should move, its value that day, the expected effect in rupees, and a review date:

| Decision | Watches | Judged after |
|---|---|---|
| Call out unapproved discounts | margin lost to unapproved discounts | 7 days |
| Markdown on aged stock | aged stock at cost | 30 days |
| Draft PO file | sales lost to stockouts | 21 days |
| Vendor note on a late PO | overdue POs | 5 days |
| Dispatch stuck orders (hand-off) | value of paid orders not dispatched | 3 days |
| Reply to complaints | tickets past the reply promise | 3 days |
| Stockout / expiry / leakage recommendations | the matching KPI | 14 / 30 / 7 days |

**Issues, Actions taken**: pick the last 7, 30 or 90 days and see the issues acted on, each action (who, when), the expected effect,
results due in the next 7 days, and for each decision: waiting for new data, too early (judge on a date), improved,
no change (within 5%) or worse. **Today** shows the last 7 days in one line.

All dates are data dates. The demo data stops on 23 Nov, so in the demo every decision honestly shows "waiting for
new data". With a live data feed the verdicts fill in by themselves.

## 4. Who receives the agents' emails

The agents can only email people and vendors in the directory (warehouse lead, customer care lead, purchase manager,
merchandiser, finance controller, owner, and each vendor). The demo uses made-up `.example` addresses.

To put in real addresses: **Agents and data, People and access**, section **Who receives the agents' emails**: pick
who, type the name and the email, **Save address**. Saved privately in the database (not in the public code), used by
the app and by the scheduled runs from then on.

## 5. Real emails

Without an email account, approved emails go to the outbox (Decisions, Sent). To send real email from Gmail:
1. Your Google account needs 2-Step Verification (myaccount.google.com, Security).
2. Go to myaccount.google.com/apppasswords, create one called "Retail Intelligence", copy the 16 letters.
3. Streamlit Secrets, plain keys at the top:
   ```
   SMTP_HOST = "smtp.gmail.com"
   SMTP_PORT = "587"
   SMTP_USER = "your.email@gmail.com"
   SMTP_PASSWORD = "the 16 letters, no spaces"
   SMTP_FROM = "your.email@gmail.com"
   DEMO_EMAIL_TO = "your.email@gmail.com"
   ```
4. The demo directory uses made-up `.example` addresses, so `DEMO_EMAIL_TO` sends every demo email to you instead,
   marked "[DEMO for ...]". Remove it when a real client's directory has real addresses.
5. Test: approve any action, then open Decisions, Sent. It should say "emailed (demo redirect)", and the email arrives.

## 6. Issues and actions

- **Issue**: what is wrong, sized in rupees, owned by one role, tagged with the date it was first seen. It keeps one
  identity across days, and every agent run records its latest numbers (for example 73 stuck orders, then 41), so the
  trend and the current rows (downloadable) are one tap away.
- **Actions** (no approve or reject), each recorded on the issue:
  - **Ask the agent**: it looks again and replies on the issue. Asking another role's agent hands the issue over.
    The issue stays open, because you still decide what to do with the reply.
  - **Send to a person**: anyone in the directory or any email you type, with the issue and its data attached.
  - **Remind me**: a date to check back.
  - **Close**: with a note (for example, handled outside the system).
  - The agent's **prepared** emails, PO files and vendor notes: **Send** or **Discard**.
- **Buckets**: **Open** (needs action, in the role's list) → **Actioned** (out of the role's list; filters: reminder
  due, with reminder, no reminder; reminders can be removed) → **Closed**.
- **Every run**: closes issues that are no longer detected, reopens an actioned issue that got 25% worse than when it
  was actioned, and reopens a closed one still detected a week later. Reminders that are due show on Today under
  Needs you.

## 7. How issues behave over time (tested with six more days of data)

Rule: **one issue per kind of problem** (all stuck orders together, all late POs together), never one per order or
per day. Inside it, **every item is tracked**: when it was first seen, whether it is still there.

Each run records, per issue: how many now, how many **new** since the last run, how many **cleared**, and the oldest.
Once someone has acted, it also records what changed **since the action**.

| Situation | What happens |
|---|---|
| Fewer items, a few new ones | Stays where it is; the row says "8 new since you acted" |
| Many new items after you acted (at least 3 and 20% of what you acted on) | Reopens: "5 new since it was actioned; 4 of the earlier ones still there" |
| Grows 25% beyond what you acted on | Reopens: "got worse" |
| Problem gone (all items cleared, stock back) | Closes itself: "No longer detected" / "Back in stock" |
| A new problem of a different kind or item | A new issue, tagged with the day it was first seen |

What the test week showed (demo data 24-29 Nov, after acting on 23 Nov):
- Stuck orders 73 → 51: 30 dispatched, 43 still stuck, 8 new. Stays actioned, flagged "8 new since you acted".
- Late POs 6 → 9: 2 received, 5 more past their date. Reopened.
- Orders shipped without an invoice 48 → 28: 20 billed. Stays actioned with its reminder.
- Face wash: stock landed 27 Nov. Closed itself, "Back in stock".
- A new stockout (Shea Butter Night Cream) arrived as a new issue.
