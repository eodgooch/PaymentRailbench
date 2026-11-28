# PaymentRailbench

A double-entry Ledger for Mintwharf, a fictional collectibles marketplace, tested against a
payment-rail Simulator that injects the failures real sandboxes don't. See `SPEC.md`,
`GLOSSARY.md` and `docs/adr/`.

## Running it locally

You need Docker and [uv](https://docs.astral.sh/uv/).

```sh
make dev    # Postgres 16, migrations, the Ledger API (:8000) and the Simulator (:8100); waits until healthy
make test   # unit tests, plus integration tests against a throwaway Postgres (testcontainers)
make lint   # ruff check, ruff format --check, mypy --strict
make night  # the Night on simulated time, written up as build/night/index.html (needs make dev's Postgres)
```

`make down` stops the stack and deletes its data. `make hooks` installs the pre-commit hooks
(gitleaks and ruff). Configuration comes from the environment; `.env.example` lists every
setting. If a port is already taken, override it: `make dev LEDGER_HOST_PORT=8001`.

Both services answer `GET /health` with their database connectivity, and return 503 when the
database is unreachable. Logs are JSON, one object per line.

## The Ledger model

The Ledger is double-entry and append-only, in the `ledger` schema (migration `0002`).

- **Accounts** have a code, a type (asset, liability, revenue, expense) and one currency.
- A **Transaction** is a set of **Entries**. Each Entry is a signed, non-zero integer amount
  in Minor Units (positive is a debit, negative a credit) posted to one Account in that
  Account's currency, with an **Effective Time**, a **Recorded Time** (from the Clock) and an
  **Actor**: a system job (name and version), a Provider Event (Inbox ID), or a person
  (operator ID and approved Proposal ID). The database checks each Actor kind has exactly its
  own fields.
- Entries **sum to zero per currency**: checked in code before posting, and again at commit
  by deferred constraint triggers, which also refuse a Transaction with no Entries.
- **Balances are bitemporal and derived (ADR 0002, ADR 0009).**
  `Journal.balances(account, effective_at, known_at=None)` and
  `GET /accounts/{code}/balances?effective_at=…&known_at=…` (both with a UTC offset;
  `known_at` defaults to now and can't be later) return the **Posted**, **Pending** and
  **Available** Balances, plus the `held` and `unsettled_outflows` behind Available =
  Posted − Holds − unsettled outflows. A row counts when its Effective Time ≤ `effective_at`
  and its Recorded Time ≤ `known_at` (both inclusive), so a backdated Entry changes the
  balance "as known now" but not "as known then". Balances read in the Account's normal
  direction: a Customer Balance (a liability) holding $30 reads `3000`, while the Entries
  stay debit-positive. Nothing is stored or cached: every read is one SQL derivation over an
  index on Entries by (Account, Effective Time, Recorded Time).
- **Pending and Settlement.** A Transaction is posted (the default) or `pending`, fixed when
  it's posted. `POST /transactions/{id}/settlement` appends a **Settlement**, with its own
  Effective Time, Actor and Idempotency Key, from which the pending Entries count as Posted.
  No Entry changes. A Transaction settles once. Reversing an unsettled pending Transaction
  (a decline) posts a pending Reversal that cancels it, and it can't settle afterwards;
  reversing a posted or settled one (a Return) is posted, and can't take effect before the
  original or its Settlement. Settle and reverse take one advisory lock per Transaction, so
  they can't race. **Unsettled outflows** are the in-flight pending Transactions that take
  money out of the Account. Pending inflows aren't Available until they settle.
- **Holds.** `POST /holds` reserves a positive amount on one Account, reducing Available
  without moving money. A Hold ends once: `POST /holds/{id}/release` (no money moves) or
  `POST /holds/{id}/capture` with a Transaction, which is posted in the same commit and must
  take money out of the held Account. A second release or capture, or a release after a
  capture, is a `409`. Holds are append-only too (`holds` and `hold_ends`), and bitemporal
  like Entries.
- **Daily Close** (`make close-day`, ADR 0016) locks a reconciled Banking Day: nothing new
  takes effect inside it. See [Daily Close](#daily-close).
- **Idempotency:** every Transaction has a unique Idempotency Key and a SHA-256 fingerprint of
  its payload (times compared as instants). The row goes in with `ON CONFLICT DO NOTHING`,
  so concurrent posts of one key post once. The fingerprint covers the Entries, Actor,
  Effective Time and description, so a retry that changes only its description is a
  conflict (ADR 0008). Over HTTP the first post answers `201 Created`;
  a retry with the same payload answers `200 OK` with the original and
  `Idempotent-Replayed: true`; the same key with another payload answers `409 Conflict`.
- **Reversal** (`POST /transactions/{id}/reversal`, with its own Idempotency Key and Actor)
  posts a Transaction that negates every Entry of the original and references it. A unique
  `reverses_id` means a Transaction is reversed at most once (a second attempt is a `409`).
  A Reversal can't itself be reversed: post a new Transaction instead (ADR 0008).
- **Append-only (ADR 0006):** the Ledger API runs as `railbench_app` (`SET ROLE` on every
  connection, `LEDGER_DATABASE_ROLE`), which has `SELECT` and `INSERT` only on Ledger tables.
  A statement trigger rejects `UPDATE`, `DELETE` and `TRUNCATE` from every role, the owner
  included, unless the session set `railbench.migrating = on`, which only `migrations/env.py`
  does (`SET LOCAL`, inside the migration transaction). That setting guards against
  accidents, not against the owner, who can always disable a trigger; the app role has no
  `UPDATE` or `DELETE` grant whatever it sets. Transaction and Entry IDs are unique but not
  gapless: a refused or replayed post can use up an ID.

The API: `POST /accounts`, `GET /accounts/{code}`, `GET /accounts/{code}/balances`,
`POST /transactions`, `GET /transactions/{id}`, `POST /transactions/{id}/reversal`,
`POST /transactions/{id}/settlement`, `POST /holds`, `GET /holds/{id}`,
`POST /holds/{id}/release` and `POST /holds/{id}/capture`. Every write takes an Idempotency
Key and replays or conflicts the same way. Money is a JSON integer: `12.5`, `12.0`,
`"1250"` and `true` are all refused with `422`.

## Payments, the Inbox and the Simulator

An ACH pull funds a Customer Balance end to end (SPEC §4.1–4.3, §6, ADR 0004, ADR 0005,
ADR 0010):

1. `POST /payments` on the Ledger (`rail: ach`, `direction: pull`, a Customer Balance, an
   integer amount, an Idempotency Key) asks the Provider for the Payment through the
   **Provider interface** (`railbench.payments.provider`): create Payment, get Payment,
   verify and read a webhook. `SimulatorProvider` is its HTTP adapter for the Simulator; no
   Ledger or Payments module imports the Simulator (a test checks the imports). The Payment
   is recorded as `created`. Retries replay with `200`; another payload under the same key
   is a `409`.
2. The Simulator submits the pull, settles it at 08:30 New York time on the Banking Day
   after submission (the 16:00 Cutoff pushes a late one a day), and delivers signed
   Provider Events (`payment.submitted`, `payment.settled`) to
   `POST /providers/simulator/events`, retrying non-2xx answers and timeouts after 30 s,
   60 s, … up to an hour apart, 10 attempts at most. It claims due events in a short commit
   and POSTs outside any transaction, so a slow Ledger holds no locks.
3. The Ledger verifies the HMAC signature (401 if it fails; nothing is stored), stores the
   event raw in the **Inbox**, deduplicates it by event ID, and applies it at most once.
   The ACH state machine (`created → submitted → settled → available`, or `canceled` /
   `declined` before settlement) moves forward only: an event for a state already passed
   is recorded `stale`, an impossible one (a decline after settlement, or a `submitted`
   for a Payment that was declined without ever being submitted) is recorded as an
   `exception` with no Ledger write, and both show on `GET /payments/{id}`.
4. Booking, through the Journal, with the Provider Event's Inbox ID as Actor:
   **submitted**: a pending Transaction, Clearing Account → Customer Balance (Pending);
   **settled**: its Settlement (now Posted), a Transaction from the Clearing Account to Bank
   Cash (Clearing nets to zero), and a Hold on the Customer Balance;
   **declined/canceled**: a pending Reversal.
5. **Available** is the Ledger's decision, not the Provider's: a job on the Ledger's Clock
   releases the Hold at midnight New York time at the start of the second Banking Day after
   the settlement's Banking Day. A pull settled on Friday 4 September 2026 is Available on
   Wednesday 9 September, after a weekend and Labor Day.

The **Banking Day calendar** (`railbench.common.calendar`) knows weekends and the Federal
Reserve's holidays as it publishes them (a Sunday holiday closes the Monday; a Saturday
holiday doesn't close the Friday). Payments, the Inbox, outcomes and state changes live in
the `payments` schema and are append-only like the Ledger (migration `0004`); replaying the
Inbox into an empty Ledger reproduces it (tested). The Simulator keeps its own mutable state
in the `simulator` schema (migration `0005`), which the Ledger's role can't read.

**The Clock in tests and running services.** Tests run both apps in-process on one
`ManualClock`, each on a real localhost port, so webhooks cross real HTTP; they call
`Simulator.tick()` and `Payments.make_available()` by hand. Running services use the wall
clock and do the same work on timers (`SIMULATOR_TICK_SECONDS`, `LEDGER_TICK_SECONDS`, on in
Compose), so under `make dev` a pull reaches `submitted` within a second but settles on the
real next Banking Day. `make night` and `make scenario` run both in-process on a
`ManualClock` instead, so weeks of Banking Days pass in a minute.

Three settings extend SPEC §13: `LEDGER_WEBHOOK_URL` (where the Simulator delivers Provider
Events), `SIMULATOR_TICK_SECONDS` and `LEDGER_TICK_SECONDS` (the timers above; `0` turns
them off). Applying one Provider Event is one database transaction: the Journal runs as a
unit of work on the Inbox's connection, so a step the Ledger refuses leaves no Ledger rows
behind, only the exception.

The Ledger API adds `POST /payments`, `GET /payments/{id}` and
`POST /providers/{provider}/events`; the Simulator serves `POST /payments` and
`GET /payments/{id}` (and, for Returns, `POST /payments/{id}/returns`).

## Auction Closes and Payouts

At an Auction Close sellers get paid (SPEC §4.4, ADR 0004, ADR 0012).
`POST /auction-closes` takes one auction's lots (buyer, seller, hammer price, each Customer
named by their Customer Balance) and the sellers asking for an Instant Payout:

```json
{"auction_id": "fall-auction", "closed_at": "2026-09-03T17:00:00-04:00", "currency": "USD",
 "lots": [{"lot_id": "lot-1", "buyer": "customer:c-avery:usd",
           "seller": "customer:c-bram:usd", "hammer_price": 25000}],
 "instant_payouts": ["customer:c-bram:usd"]}
```

- **Booking, gross.** Each lot is one posted Transaction at the close, by the
  `auction-close` system job: the buyer's Customer Balance pays the hammer price, the
  seller's is credited it less Mintwharf's fee (`SELLER_FEE_BPS`, 10% by default, rounded
  down; fictional), and Fee Revenue takes the fee. A Customer who both bought and sold owes
  their purchases and is owed their sales, lot by lot, and funds their purchases like any
  buyer. `GET /auction-closes/{auction_id}` returns the lots, each Customer's position
  (`owes`, `sold`, `fees`, `owed`) and each Payout with its steps and Payments. An auction
  closes once: a retry answers `200` with `Idempotent-Replayed: true`, other lots `409`.
- **Reserved until it goes out.** Every Payout's amount is held on the seller's Customer
  Balance from the close, so the proceeds are Posted but not Available. The Payout's
  Payment names that Hold, and the Transaction booking the money going out captures it (an
  RTP settlement, an ACH push's submission). If the money stays (an ACH push declined), it's
  Available again: reversed, or the Hold released.
- **Standard Payout** (over ACH): sent when the funds behind it are Available, that is when
  neither the buyers of that seller's lots nor the seller has a negative Available Balance
  (a buyer who funded by ACH: once the Ledger releases their funding's Hold; the seller: once
  their own purchases are paid for). The `payout-release` job then sends an ACH credit push.
  Until then the Payout's `waiting_for` names who it's waiting on.
- **Instant Payout** (over RTP): sent at once, at Mintwharf's risk, if the seller's
  outstanding exposure (their Instant Payouts not declined whose funds aren't Available yet)
  plus this one is within `INSTANT_PAYOUT_LIMIT_CENTS` (inclusive) and the seller doesn't
  owe for their own purchases. Otherwise the whole amount falls back to a Standard Payout. A
  declined RTP moved nothing, and also falls back to Standard. A per-seller lock keeps two
  auctions closing at once from both spending one seller's limit.
- **Pushes in the Ledger** mirror the pull through the Clearing Account for their Rail: an
  ACH push is a pending Transaction from the Customer Balance to the Clearing Account at
  submission (an unsettled outflow, no longer Available), then its Settlement and Bank Cash
  to the Clearing Account; declined, a pending Reversal gives the money back. A settled RTP
  push is two posted Transactions, Customer Balance to the RTP Clearing Account and Bank Cash
  to it, so the Clearing Account nets to zero at once. `POST /payments` only makes pulls.
- **RTP in the Simulator** is credit push only (an RTP pull is a `422`), instant and final:
  it settles, or is declined if planned, the moment it's created, any day at any hour (no
  Cutoff, no Banking Days), with one Provider Event, `payment.settled` or `payment.declined`,
  and no Returns. Its state machine is `created → settled | declined`; anything else is an
  exception. Duplicate and delayed delivery Faults work on RTP events; out-of-order needs a
  later event, which RTP never has. ACH pushes run on the pull's timetable.

A Payout's steps, each at most once, are `reserved`, then `instant` or `standard`, then
`released` (sent over ACH) and, if its ACH Payment ended without moving money, `returned`.
The Ledger's ticker (`LEDGER_TICK_SECONDS`) runs ACH availability, then Payout release, then
Settlement Report ingest.
`SELLER_FEE_BPS` extends SPEC §13. Auction Closes, lots, Payouts and Payout steps are
append-only in the `marketplace` schema (migration `0007`).

## Returns and Recovery Receivable

A settled ACH pull can be sent back with a NACHA return code (SPEC §4.3, ADR 0004,
ADR 0013). The Simulator knows each code's Return Window, measured from the Settlement Date
on the Banking Day calendar (`railbench.common.returns`, checked against nacha.org on
2026-11-27): R01, R02, R03, R04 and R29 by the opening of the second Banking Day after it;
unauthorized consumer debits, R05, R07, R10 and R11, by the opening of the Banking Day after
the 60th calendar day. It returns a pull as planned by a `return` Fault, or now through
`POST /payments/{id}/returns` (`{"code": "R10"}`), emitting `payment.returned` with the code,
and refuses a Return outside its window (`422`), on RTP or a push, or before settlement
(`409`). The Ledger's ACH state machine adds `returned`, from `settled` or `available`,
final; a Return for a Payment never settled is an exception with no Ledger write. Applying
one, in one database transaction with the Provider Event as Actor:

- a posted **Reversal** of the funding (Customer Balance → Clearing Account) and of its sweep
  to Bank Cash, so the money leaves Bank Cash and the Clearing Account still nets to zero;
  nothing is edited;
- the availability Hold, if still in place, is released, so the money is never Available;
- if the Customer Balance is left short (the money was spent, say at an Auction Close), the
  deficit moves to that Customer's **Recovery Receivable** (`recovery-receivable:<Customer
  Balance>`) at the moment it occurs, from the Return's Effective Time on (so a delayed
  Return still leaves no negative balance at any time from then), and a **return exception**
  records the exposure in Minor Units, the return code and whether it was a **Late Return**
  (after the funds became Available, by time). `GET /return-exceptions[?customer_account=…]`
  lists them, and `GET /payments/{id}` shows a Payment's.

What a Customer owes in Recovery Receivable counts against them for Payouts: a Standard
Payout behind a returned buyer goes on waiting, and an Instant Payout whose buyer was
returned is back on its seller's limit, until the buyer funds what they owe.

The headline Scenario, `scenarios/late-r10-after-instant-payout.yaml`, is a Late R10 thirty
two days after the buyer's funds settled, when the seller's Instant Payout has long cleared
over RTP; it ends with the buyer's Customer Balance at 0, 300.00 in Recovery Receivable, one
return exception for 30000, Bank Cash down by the 270.00 paid out, the seller untouched,
every Clearing Account at zero, and an Inbox replay that reproduces the Ledger (tested).
`scenarios/duplicate-settlement-after-return.yaml` redelivers a settlement after its Return:
the Inbox recognises it and nothing changes.

## Settlement Reports and Provider Adjustments

The Simulator publishes one **Settlement Report** per Provider per Banking Day, as CSV, at
20:00 New York, listing what settled and any **Provider Adjustments** (SPEC §4.5, §6,
ADR 0014). The format and Cutoffs are a shared contract (`railbench.common.settlement_reports`):

```csv
report_date,provider,line_id,type,provider_payment_id,idempotency_key,rail,direction,currency,amount,settled_at,original_line_id,reason
2026-09-04,simulator,simline_…,settlement,simpay_…,scenario:…:wren-funding,ach,pull,USD,59500,2026-09-04T12:30:00Z,,
2026-09-04,simulator,simline_…,adjustment,simpay_…,auction:…:rtp,rtp,push,USD,2000,2026-09-04T16:00:00Z,simline_…,payout_recall
```

`amount` is signed integer Minor Units, + into Mintwharf's account at the Provider and -
out. A settlement counts toward its Banking Day if it happened before the Provider's
**Cutoff** for its Rail (ACH 16:00, RTP 18:00 New York, fictional), otherwise toward the next
Banking Day, so weekend and holiday RTP lands on the next one. A day with nothing settled
still gets a header-only report. `GET /settlement-reports/{provider}/{date}` on the Simulator
serves one, signed with the webhook signature header; the same Scenario and seed give
byte-identical reports (tested).

Report Faults, in Scenarios and the Fault Manifest like the others:

```yaml
faults:
  - {id: short, kind: wrong_report_amount, payment: wren-funding, by: -500}
  - {id: gone, kind: missing_report_line, payment: pax-funding}
  - {id: late, kind: settlement_after_cutoff, payment: jules-funding}
  - {id: twice, kind: duplicate_report_line, payment: ottoline-payout}
  - {id: fee, kind: provider_adjustment, payment: wren-funding, amount: 150, reason: fee_correction, after: 2}
  - {id: recall, kind: provider_adjustment, payment: ottoline-payout, amount: 2000, reason: payout_recall}
  - {id: stranger, kind: orphan_adjustment, payment: pax-funding, amount: 450}
```

The Ledger's `settlement-report-ingest` job fetches each due report through the Provider
interface, verifies the signature, and stores it raw and as lines, once per report (the same
bytes again do nothing; a different report for an ingested day is kept as a `conflict`, an
unreadable one as `malformed`). Lines change no balance: a missing, wrong or late line is
evidence for Reconciliation. A Provider Adjustment is booked against the original Payment,
through its Clearing Account: a fee correction from Bank Cash to Provider Fees (Mintwharf
bears it), a Payout recall pulled back from the recipient into Bank Cash and credited to
the seller's Customer Balance (Mintwharf owes them that part again). One for a Payment the
Ledger hasn't heard settled yet is kept `pending` and decided again on every run of the job;
one with no matching Payment (an `orphan_adjustment` Fault makes one), contradicting it, or
for a Payment that ended without settling is stored `unmatched`, never booked.
`GET /settlement-reports/{provider}/{date}` on the Ledger lists what it received, and
`GET /payments/{id}` shows a Payment's adjustments. `scenarios/settlement-report-faults.yaml`
has every report Fault; replaying it reproduces the Ledger, adjustments included (tested).

## Reconciliation and the Exception Queue

Reconciliation (SPEC §7.1, ADR 0015) matches each Provider's Banking Day D two-way: the
Payments the Ledger recorded settled for D's report (by the published Cutoff rule, from
their Settlement's Effective Time), and D's Provider Adjustments, against the lines of D's
Settlement Report. It waits for the next Banking Day's report too, so a line one day late is
a timing mismatch rather than missing, and matches what the Ledger knew when the later of
the two arrived, so re-running a day finds the same Breaks and adds nothing. The
`reconciliation` job runs on the Ledger's Clock after report ingest. Every disagreement is a
**Break**, one rule per **Break Type**:

| Break Type | When |
|---|---|
| missing at Provider | settled for D's report, on no report up to the next Banking Day's |
| timing mismatch | its line is on another day's report than the one it counts toward |
| amount mismatch | its line's amount isn't what settled |
| duplicate | a second settlement line for one Payment (`duplicate_report_line` makes one), or a re-issued report stating other lines |
| status mismatch | a line for a Payment the Ledger hasn't recorded settled, or a Provider Adjustment still pending |
| missing in Ledger | a line for no Payment the Ledger has (or contradicting it), or an unmatched Provider Adjustment |

Duplicate, delayed and out-of-order webhooks and Returns are absorbed by the Inbox and the
state machines and raise no Break (a settlement webhook still unheard when the day is
reconciled is a status mismatch); the report Faults each raise theirs, and a booked Provider
Adjustment none (ADR 0015 has the table; tested against the Fault Manifest). Each Break
stores its exposure in Minor Units, its facts and its evidence, as foreign keys to the
Payments, state changes, Inbox events, Ledger Transactions, reports, lines and Provider
Adjustment decisions it rests on; its id is a hash of Provider, day, Break Type and match
key, the same in every run of a Scenario. Its age runs from when its Banking Day's report
was due. A line more than a Banking Day late is missing at the Provider on its own day and
a timing mismatch on the day it lands, and the two name each other (`related_breaks`).

`GET /breaks` is the **Exception Queue**: open Breaks, within each currency largest exposure
first, then oldest
(`status=resolved|all`, `provider`, `banking_day`, `break_type` filter it). `GET /breaks/{id}`
reads one with its evidence. `POST /breaks/{id}/resolution` resolves it once, by a person
(`{"actor": {"operator_id": …, "proposal_id": …}}`, the Proposal optional) with exactly one
of a `correcting_transaction_id` already in the Ledger or a `reason`; a retry answers 200,
another resolution 409. Nothing resolves a Break on its own. `GET /reconciliations/{provider}/{date}`
says whether the day is reconciled and how many Breaks are open with what exposure (for
Daily Close); `POST` to it, or `make reconcile DAY=2026-09-04`, reconciles the day. A
running service waits `RECONCILIATION_SETTLE_SECONDS` (default 300) after a day's second
report before reconciling it, so writes in flight have committed. A
Scenario run reconciles every Banking Day it covers and prints the Breaks; replaying the
Ledger reproduces them.

## Daily Close

Finance closes a Banking Day once it's reconciled (SPEC §3.4, ADR 0016):

```sh
make close-day DAY=2026-09-09 OPERATOR=op-marisol
make close-day DAY=2026-09-04 OPERATOR=op-marisol OVERRIDE_REASON="Breaks are with the Provider"
```

or `POST /daily-closes/{date}` with `{"actor": {"operator_id": …}, "override": {"reason": …}}`
(the override optional; `GET /daily-closes` and `GET /daily-closes/{date}` read them back). A
day closes once it has ended in New York, by a person, when every Provider has reconciled it
and its open Breaks' total USD exposure is at most `DAILY_CLOSE_THRESHOLD_CENTS` (default 0),
or with an override, which is recorded with its reason and what Reconciliation said. After
that no Entry, Settlement, Hold or end of a Hold may take effect inside the day: the Journal
refuses it (`422`) and a database trigger refuses it again, for any writer, under a lock the
close shares with every write into the day, so the two never race. A **correction** takes
effect at the start of the **next open day**, the first Banking Day after it that isn't closed,
and names the closed day in the Transaction's `relates_to_day`: a Provider Adjustment decided
after its day closed is booked that way (`scenarios/provider-adjustment-on-a-closed-day.yaml`),
and a person posting one sets it on the Transaction or Reversal. A Scenario can close days
(`daily_closes`), and replaying the Ledger records each close at the moment it was recorded.

## The read-only MCP server

An operator, or Claude Desktop or Claude Code, can ask in plain language where a discrepancy
came from: the MCP server (SPEC §7.2, ADR 0001, ADR 0017) offers three tools over stdio, all
read-only, with no free-form SQL:

| Tool | Answers |
|---|---|
| `trace_payment(payment_id)` | the Payment, then its Inbox events (by receipt, with what applying each did), its state changes and the Entries booked for it, in order |
| `explain_balance(account, effective_at, known_at?)` | an Account's Posted, Pending, held and Available balances as known at `known_at` (default now), and every Entry and Hold they're made of |
| `explain_break(break_id)` | a Break's type, exposure, age and status, its facts, every evidence row in full, the Payments it concerns and its related Breaks |

Money is integer Minor Units beside its currency, times are ISO 8601 UTC, Customers appear by
ID, and no bank account number leaves the server: any number of 8 or more digits in any
string (straight, grouped by spaces or dashes, or glued to letters), and any such integer in
a Break's facts, is cut to `****` and its last four, except in Railbench's own IDs and in
dates. The server logs in as `railbench_readonly` (migration 0012), which has `SELECT` on
the Ledger's side and nothing else, no access at all to the Simulator's schema (it holds
the Fault Manifest), and read-only sessions. It connects with its own
`LEDGER_READONLY_DATABASE_URL`, never `DATABASE_URL`, and refuses to start on a user that
could write anything (ADR 0017 lists what it checks).

To try it on a Night, start the stack (which sets the role's development password,
`LEDGER_READONLY_PASSWORD`, default `railbench_readonly`), run a Scenario and keep its
database:

```sh
make dev
make scenario SCENARIO=scenarios/settlement-report-faults.yaml KEEP=1
```

The run's last line names the database it kept, e.g. `Kept database scenario_f654f3fd21`:
that name is `<database>` below (or use `railbench`, `make dev`'s own database). A
balance's default `known_at`, and a Break's age, are measured from the server's "now", the
wall clock unless `--as-of` fixes it; for a Night, give it a moment after the Night
(`--as-of 2026-09-12T00:00:00Z` for this one), or its Breaks read as weeks old.

Claude Code:

```sh
claude mcp add --transport stdio \
  --env LEDGER_READONLY_DATABASE_URL=postgresql+psycopg://railbench_readonly:railbench_readonly@localhost:5432/<database> \
  railbench -- uv --directory /path/to/PaymentRailbench run python -m railbench.mcp_server \
  --as-of 2026-09-12T00:00:00Z
```

Claude Desktop (`claude_desktop_config.json`, under Settings → Developer → Edit Config). It
starts servers without your shell's `PATH`, so give `uv`'s absolute path (`which uv`, e.g.
`/Users/you/.local/bin/uv`) and the repository's:

```json
{
  "mcpServers": {
    "railbench": {
      "command": "/absolute/path/to/uv",
      "args": [
        "--directory", "/absolute/path/to/PaymentRailbench",
        "run", "python", "-m", "railbench.mcp_server", "--as-of", "2026-09-12T00:00:00Z"
      ],
      "env": {
        "LEDGER_READONLY_DATABASE_URL": "postgresql+psycopg://railbench_readonly:railbench_readonly@localhost:5432/<database>"
      }
    }
  }
}
```

Then ask, say, "why is Break brk_… open, and which Payment is it about?". `make mcp
[AS_OF=…]` runs the same server in the foreground (it speaks MCP on stdin and stdout, so
it's for a client, not a person). Outside development, give the role a password of your own
(`ALTER ROLE railbench_readonly PASSWORD …`) and keep it out of the repository, like every
other secret. Drop a kept database when done: `DROP DATABASE "<database>"`.

## The Night and its report

`make night [SEED=n]` runs the headline Night (SPEC §9, ADR 0018) on simulated time and
writes a static HTML report to `build/night/index.html`:

```sh
make dev                 # or just Postgres: docker compose up --detach --wait postgres
make night               # SEED=2026 by default; PAYOUTS=n for a smaller Night; KEEP=1 keeps its database
                         # (kept with synchronous_commit off: fine to look at, not to keep data in)
```

The Night is a Scenario generated from the seed (`railbench.night.generate`;
`python -m railbench.night --dump` prints it as a Scenario file): one Auction Close at 17:00
New York on Thursday 3 September 2026, the Thursday before Labor Day, with 300 Payouts to
fictional sellers, about two in five asking for an Instant Payout over RTP (a few over the
risk limit, a few declined by RTP, and buyer-and-sellers who owe for their own purchases,
all falling back to Standard over ACH) and the rest Standard over ACH; the buyers' ACH
pulls funding it; and the seeded Faults, about one of each per hundred Payouts: Late
Returns (R07, R10, R11) behind Instant Payouts that already went out, early Returns (R01,
R02, R03) before the funds were Available, duplicate, delayed and out-of-order webhooks, a
settlement webhook five days late, and every Settlement Report Fault. It runs through the
following Banking Days until the last pull's R10 Return Window has closed (Wednesday 4
November), with every Settlement Report ingested and reconciled, in a fresh database, then
replays its Inbox into a second one.

The page has three sections:

- **Night summary**: the seed and commit, the Auction Close, Payouts by kind (paid, still
  waiting), Payments by Rail and how they ended, the Banking Days covered, and how many
  Faults of each kind were injected (counts only: which Payment each hit, and its root
  cause, stay in the Fault Manifest, `reports/manifests/night-<seed>.json`, which the
  triage agent is scored against and the page never shows);
- **Ledger checks**: the property tests' own invariants (`railbench.scenarios.checks`, one
  definition for both), each pass or fail with its numbers: every Transaction balances per
  currency; nothing is left in flight and every Clearing Account nets to zero, Payment by
  Payment; no Customer Balance is left short, whatever the cause, but for a buyer's pulls
  still in flight, with Return deficits in Recovery Receivable; and replaying the Inbox
  reproduces the Ledger;
- **Exception Queue**: the open Breaks, largest exposure first, then oldest, with type,
  exposure, age (to the Night's end) and the Payment and Customer each concerns, and the
  return exceptions beside it.

The page is self-contained (inline CSS, no script, nothing fetched), escaped, and free of
bank account numbers. The same seed and commit give a byte-identical page (tested), since
nothing on it reads the wall clock. `make night` exits non-zero if a Ledger check fails;
open Breaks are what a Night is for and don't fail it. It takes about a minute locally;
CI runs it in a job beside the checks and keeps the page as the `night-report` artifact,
and the Fault Manifest apart, as `night-fault-manifest`. The triage agent's ranked list
and the eval table join the report in M2 (#16, #19).

## Scenarios and delivery Faults

A **Scenario** is a named, seeded YAML file of Customers, ACH pulls, Auction Closes and
**Faults** (SPEC §6, ADR 0011, ADR 0012); the committed ones are in `scenarios/`. Each pull has an amount in Minor Units and
an ending, `settle`, `decline` or `cancel` (a decline or cancellation happens when the pull
would have settled). Faults are a `kind` plus the Payment and Provider Event they hit:

```yaml
faults:
  - {id: dup, kind: duplicate, payment: avery-funding, event: submitted, times: 2}
  - {id: late, kind: delay, payment: cleo-top-up, event: settled, by: PT6H}
  - {id: swap, kind: out_of_order, payment: cleo-funding, event: submitted, after: settled}
  - {id: r10, kind: return, payment: cleo-funding, code: R10, at: P30D}
  - {id: again, kind: duplicate, payment: cleo-funding, event: settled, after: returned}
random_faults: {rate: 0.5, kinds: [duplicate, delay, out_of_order], max_delay: PT12H}
```

The Simulator injects them on its outbox, over the normal signed webhooks: a duplicate is
the same event ID and body delivered again, a delay holds the event back on the Clock, and an
out-of-order Fault holds an event until a later one of the same Payment has gone. An Auction Close lists its lots
and, per seller, a Payout's `speed` and how its RTP and ACH Payments end
(`scenarios/auction-close-payouts.yaml`); Faults can name a Payout like a Payment, and land
on whichever of its Payments emits the event. Random Faults are drawn from the seed before
the run (for pulls only); Payment and event IDs are derived from
Idempotency Keys, and the runner jumps the ManualClock from one due moment to the next, so a
Scenario and seed replay exactly in a fresh database (tested: two runs give the same manifest,
ticks, Settlement Reports and Ledger; another seed gives other Faults). The runner refuses a
database that isn't fresh: a Settlement Report covers every Payment settled that day, so a
second run in one database would find its reports already published (ADR 0014). A webhook
that fails or times out (60 s) fails the run rather than being retried off course.

```sh
make dev
make scenario SCENARIO=scenarios/ach-pull-random-faults.yaml SEED=9
```

runs one Scenario in a throwaway database on that Postgres, with both services in-process on
one ManualClock, prints each Payment's states and Inbox outcomes, and writes the **Fault
Manifest** (every run does) to `reports/manifests/<scenario>-<seed>.json`: each Fault's id, kind, Payment,
event, parameters, when it was injected, a cause code and its true root cause. The Ledger
never reads it: it lives in the `simulator` schema, which the Ledger's role can't read, and
the `ledger`, `payments` and `reconciliation` packages can't import `railbench.scenarios`
(both tested).

Under these Faults the Ledger stays correct: a stateful property test
(`tests/integration/test_ach_payment_properties.py`) delivers a Payment's events, Returns
included, in random orders, again, late and contradicting each other, and checks after every step that
Transactions balance, states only move forward, each event applies once, the Clearing
Account nets to zero, stale and impossible events write nothing, and balances match the
Payment's furthest state (the Ledger-wide ones through `railbench.scenarios.checks`, as the
Night's report does); another (`test_return_properties.py`) checks that a Return after
random spending leaves no negative Customer Balance, only the matching Recovery Receivable;
and replaying the Inbox of a run with every Fault kind into an
empty database, from that database alone (the availability job's runs are read from what it
recorded), reproduces the Ledger exactly, Recorded Times included.

### Layout

- `src/railbench/common`: settings, the Clock, the Banking Day calendar, webhook signing,
  JSON logging, the database Engine, `/health`
- `src/railbench/ledger`: the Ledger. `journal.py` posts and reads (the one way in),
  `model.py` holds the validated values, `app.py` is the thin HTTP layer
- `src/railbench/payments`: Payments, the Inbox and the ACH state machine, the Provider
  interface and its Simulator adapter; served by the Ledger API
- `src/railbench/marketplace`: Auction Closes, Payouts and the Payout release job; served by
  the Ledger API
- `src/railbench/reconciliation`: the matching rules (pure), the job, the Exception Queue
  and resolutions; served by the Ledger API
- `src/railbench/daily_close`: closing a Banking Day (the rules are pure) and its CLI; the
  Journal's side, closed days and where a correction goes, is `ledger/closed_days.py`
- `src/railbench/mcp_server`: the read-only MCP server: its tools (`tools.py`, functions
  over a read-only connection), the views they return (`views.py`; account numbers are
  masked by `common/masking.py`, as on the Night's report) and the server (`server.py`);
  the reads it shares with the Ledger are `ledger/reads.py` and `reconciliation/reads.py`
- `src/railbench/simulator`: the Simulator, a separate service (ADR 0005), with ACH and RTP,
  scripted endings, delivery Faults, and Settlement Reports with their Faults
- `src/railbench/scenarios`: Scenario files, the runner and CLI, the Fault Manifest, the
  Inbox replay, the Ledger summary they're compared by and the Ledger checks over it
- `src/railbench/night`: the Night: its generator (pure), the report (built and rendered
  pure, from `templates/report.html.j2`) and `python -m railbench.night`
- `scenarios/`: the committed Scenario files
- `migrations/`: Alembic. The baseline creates the `ledger`, `payments` (Payments and the
  Inbox), `reconciliation` and `simulator` schemas; `0002` adds the Ledger tables, triggers
  and the `railbench_app` role; `0003` adds Transaction status, Settlements and Holds;
  `0004` adds Payments, the Inbox and state changes; `0005` the Simulator's state; `0006`
  its plans, delivery Faults and the Fault Manifest; `0007` pushes and RTP, and the
  `marketplace` schema; `0008` Returns and return exceptions; `0009` Settlement Reports,
  their lines and Provider Adjustments; `0010` Reconciliation runs, Breaks, their evidence
  and resolutions; `0011` Daily Closes, `relates_to_day` and the closed-day triggers;
  `0012` the read-only role `railbench_readonly`.

Nothing reads the system time directly: code takes a `Clock` (`WallClock` by default,
`ManualClock` in tests and Scenarios), and a ruff rule bans `datetime.now()` and friends
everywhere else.
