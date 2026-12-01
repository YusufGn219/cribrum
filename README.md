# Cribrum

*Turkish version: [README.tr.md](README.tr.md)*

Cribrum (Latin for "sieve") turns scattered operational signals (application logs, status pages,
support forms, issue trackers, vehicle telemetry) into one common schema, groups them into
incidents, and suggests a **priority** and a **runbook card** for each incident, with every step
measured.

It is a small reference implementation, not a product. The goal is to show how to put a language
model into an operations workflow **without letting it make the decisions**, and how to measure
that honestly.

> **Read this first.** Every number below is *agreement with labels written by AI*, not accuracy
> against human ground truth. There are no human labels in this repository. Synthetic data is
> labelled as synthetic everywhere it appears.

## The principle: the model understands text, code decides

| Decision | Who makes it |
|---|---|
| Priority (`bilgi`, `izle`, `mudahale`, `acil`) | **Code**: a table over the signal kind, a short phrase list (disk full, expired certificate), and critical entities |
| Which runbook card fits | The model, but only among candidates a keyword search (BM25) already found, and only by card id and title |
| The suggested action text | **Code**: copied from the chosen card, never from the model |
| The kind of a signal whose source does not say (outage, error, complaint...) | The model, but never below `izle`: the system cannot call an unknown signal "info" |
| "Is this user-written signal urgent right now?" | The model may say yes. When that yes is what makes the incident urgent, code raises the priority to `acil` and sends the incident to a human (reason `model_urgent`). If a code rule already makes it urgent, the evidence rule below applies instead |
| A card or signal the model invents, or an answer it cannot format | Escalated to a human with a stated reason, never silently accepted |

A card the model picks *wrongly* among valid candidates is **not** caught: it is shown to the
operator as a suggestion (the card-accuracy numbers below measure how often that happens).

What is enforced in code and tests:

- Signal text is untrusted data. It is placed in a delimited block of the prompt, control
  characters are stripped, and `<`/`>` are escaped, so a signal cannot imitate the structure of the
  prompt. This does **not** make injection harmless: text can still steer the outcome through the
  model's answers (card, kind, urgent), and a phrase rule can be triggered by words added to the
  text. What the code guarantees is that the model cannot push a priority below what the code rules
  give, and that a raise coming from the model's urgent answer goes to a human. In the synthetic
  set, card-steering attacks worked on 2 of 4 attempts with the local model.
- An urgent priority that comes only from user text (a form saying "everything is down") needs a
  machine report nearby, or the incident is escalated as *unverified urgent*. Urgency is never
  lowered for lack of evidence, it is sent to a person.
- A card the model invents, a signal id it invents, or an unparseable answer escalates the
  incident (`unknown_runbook`, `unknown_signal`, `invalid_output`).
- Every stored result records where the priority came from (`kind`, `phrase`, `entity`,
  `model_urgent`, `model_kind`, `unprompted`), so a wrong priority can be traced.

## Try it quickly (no database, no model)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 1. Search the sample procedures of a pack (BM25, no model needed).
#    The sample cards are written in Turkish: "the car is stuck on the road, hazards on".
cribrum runbooks search --pack fleet "araç yolda kaldı dörtlüler yanıyor"

# 2. Turn one raw record into a common-schema signal
python - <<'EOF'
from datetime import datetime, UTC
from cribrum.adapters import default_adapters
from cribrum.core.adapter import normalize
from cribrum.core.schema import RawRecord

raw = RawRecord(
    source_id="demo",
    content='{"ts":"2026-12-01T08:00:00+03:00","vehicle_id":"AV-1","subsystem":"brakes",'
            '"event":"brake_fault","message":"Brake pressure lost on the front axle","level":"ERROR"}',
    received_at=datetime.now(UTC),
)
result = normalize(raw, default_adapters())
print(result.adapter, result.signal.kind, result.signal.entity, result.signal.title)
EOF
```

The first command prints the best matching cards (at most three) with their scores and suggested
actions: here `FLT-03`, whose Turkish title means "safe stop: vehicle stopped on the road". A text
no card matches prints "no procedure".

The second command prints `vehicle_telemetry outage brakes AV-1 brakes: Brake pressure lost on
the front axle`: the telemetry adapter reads the record, recognises the subsystem, and, because an
`ERROR` in the brakes subsystem means the vehicle cannot do its main job, gives it the kind
`outage`, which the priority table turns into `acil`.

## The full pipeline

```
raw record --> adapter (detect, parse) --> signal --> store (Postgres) --> incident grouping
                                                                              |
        priority (code) <-- candidate cards (BM25) <-- pack routing <---------+
              |                      |
              |                      +--> model picks one card (and answers "urgent?" for user text)
              +--> result: priority, card, action, escalation reason, source of the priority
```

Requirements: Python 3.11+, Docker (for Postgres), and an OpenAI-compatible model server. The
default settings expect a local vLLM server on `localhost:8000`; see `src/cribrum/config.py` for
the `CRIBRUM_*` environment variables.

```bash
docker compose --profile dev up -d db-dev      # Postgres for development and tests
cribrum db migrate                             # apply the schema
cribrum llm check                              # is the model server reachable?
cribrum ingest --source-id demo FILE.jsonl     # load and group a file (.json, .jsonl, .csv)
cribrum triage                                 # suggest priority and card for pending incidents
cribrum feedback list                          # results awaiting an approve / correct
cribrum worker                                 # or run it all continuously from an inbox folder
```

Raw records the adapters cannot read are quarantined with a reason, never dropped. A fallback can
ask the model to pick only the title line of an unreadable record, and its output is never trusted
as a kind.

## Procedure packs and adapters

A **pack** is a small TOML file: the cards (id, title, symptoms, action), a score threshold, and
the source labels the pack owns. All packs are samples.

| Pack | Cards | Notes |
|---|---|---|
| `saas` | 10 | Generic web-service operations. Synthetic. |
| `efatura` | 6 | For public issues of an open-source e-invoicing client library. Not official process knowledge. |
| `fleet` | 6 | A fictional autonomous-vehicle fleet, with 15 sample signals. **Synthetic**, not any real operator's procedures. |

Adapters: `status_page`, `app_log`, `support_form`, `issue_tracker`, and for the fleet
`vehicle_telemetry`, `depot_report` and `fleet_support_form`.

**Extensibility is the point.** The fleet was added afterwards, as two new adapters, one adapter
bound to a source label, a pack, and a separate entity-alias file. A test checks that the core
package (`src/cribrum/core`) contains no fleet knowledge, but it only looks for the words `fleet`,
`depot_report` and `vehicle_telemetry`. Two things were not that clean:

- The core's list of machine-report source types had to learn one new name (`vehicle_telemetry`);
  the test allows it in exactly that file.
- Along the way three generic changes were made outside the core package: when no card is found,
  triage can ask only "is it urgent?" (schema migration 009), adapters can carry an `urgent_note`
  that is added to that question, and the test ceiling on a card's length was raised from 600 to
  900 characters.

## Measurements

Method: blind Claude subagents (Sonnet) wrote exam files without seeing the cards, other blind
subagents answered the exported prompts, and the answers were replayed through the same code
(`python -m cribrum.evaluation cases-prompts`, `cases-replay`, `cases-score`). The product itself
calls no Claude API; the model it uses is a local one, **which was not measured on the fleet and
blind exams**. Every record is scored as a single incident, so grouping and evidence found in
other incidents are not measured. The answer files of these runs are not stored in the repository,
so the numbers can be re-measured but not replayed byte for byte.

### Fleet (three exams of 36 records, written and labelled by AI, 24 ordinary records each)

| Measure | First run | After card and adapter work (exam 1 / 2 / 3) |
|---|---|---|
| Correct card | 12/20 | 17/20, 16/20, **16/20** |
| Missed urgent | 2/6 and 2/8 | 1/6, 1/8, **0/7** |
| Records with no candidate card (went to a human) | 18/36 | 12 to 13/36 |

Exam 3 was scored once, with nothing tuned after seeing it; exams 1 and 2 were used to find
errors. The adapter "urgent hint" was measured on exam 2 (same prompts with and without it): it
did **not help**. Priority agreement was 14/24 with the hint and 16/24 without, and wrongly urgent
records rose from 1 to 3. The cause was one sentence in the depot-report hint, which was then
rewritten and **not re-measured**; the support-form hint showed no effect. A user-text record such
as "I think it hit a pedestrian" is flagged urgent even without any hint.

### Real data (50 public issues of an open-source e-invoicing client, AI labels)

| Priority agreement with | Local model (Qwen 2B) | Claude Sonnet | Claude Sonnet after the urgent fix | Constant guess |
|---|---|---|---|---|
| ChatGPT labels | 16/50 | 18/50 | 17/50 | 27/50 |
| Claude Opus labels | 16/50 | 18/50 | 20/50 | 23/50 |

Card agreement with the ChatGPT labels: 28/49 (local), 30/49 (Claude). The two AI labellers agree
with each other on priority 42/50 and on card 43/50. Keyword search alone gets 28/49 cards, and
the right card is among the candidates in 33/49. After the urgent fix, wrongly urgent records went
from 2 to 4 against the ChatGPT labels, and missed urgent records from 2/4 to 1/4 against the Opus
labels. These numbers are low and they are reported as they are: priority is low by design (an
unknown source cannot be called "info", while 21 of 50 labels were "info") and the card search is
the bottleneck. The Claude run answered the 43 prompts in one context, the JSON schema was not
enforced by the server, and it cannot be repeated through an API. These runs predate the fleet
work and were not re-run after it.

### The "urgent" gap on a blind exam

On a separate blind exam of 30 records (11 urgent ones, 3 of them from machine sources), missed
urgent records went from 8/11 to 2/11 after the model was allowed to flag urgency (always routed to
a human), answered by Claude Sonnet. The cost: incidents escalated as *unverified urgent* rose from
1 to 7 on that exam and from 3 to 13 on the 60-record synthetic set.

## Known limits

- There are no human labels. Agreement with an AI labeller is not accuracy.
- The exam authors and answerers are all from one model family, and the exams are small: a
  difference of one or two records is noise.
- The fleet and blind exams were answered by Claude Sonnet, not by the product's local model.
- Each record is scored as one incident: grouping and cross-incident evidence are not measured.
- Incidents are grouped by dedup key and by entity within 15 minutes. `vehicle_id` is not a
  grouping key, so a telemetry line, a depot report and a passenger complaint about the same
  vehicle often stay separate incidents.
- Complaint-kind signals map to `izle` by rule, so some `mudahale` records of the synthetic exams
  come out as `izle`.
- A wrong card among valid candidates is shown as a suggestion, not escalated.
- Procedure cards are not validated by a domain expert. The fleet cards and samples were written
  by an AI.
- The pipeline was exercised against the development database. The latest schema migration was
  only run against the test database.
- Keyword search is the bottleneck for informal text.

## Repository layout

```
src/cribrum/
  adapters/    one module per source format, plus the fleet support-form adapter
  core/        schema, adapter interface, priority rules, evidence rule, BM25, runbook index
  packs/       saas, efatura, fleet (cards; the fleet pack also has its sample signals)
  triage/      pack routing, prompt, answer parsing, triage run
  grouping/    incident grouping
  ingest/      file loading and splitting, reprocessing (unreadable records go to quarantine)
  store/       Postgres repository and migrations 001-009 (002-009 with a documented rollback)
  llm/         model client
  evaluation/  exam export, replay, scoring, regression gate
  worker/      continuous worker (inbox folder -> load -> group -> triage)
  fallback/    optional model fallback for unreadable records
  fetchers/    downloader for the public issues used as real data
  checks/      personal-data scan
  resources/   entity aliases, priority rules, inbox source map
docker/        init script for the development database
eval/          exam files (synthetic), label files (numbers only), regression baselines
tests/         unit tests; database tests use a separate `_test` database
```

## Tests

```bash
docker compose --profile dev up -d db-dev
python -m pytest            # 1796 tests at the time of writing; database tests need db-dev
ruff check . && ruff format --check .
python -m cribrum.checks.personal_data   # run by hand before every commit
```

## Data and privacy

- Raw real data stays on the local machine (`data/raw/`, not in git). The repository holds no
  original issue text; label files contain only issue numbers and labels.
- The support-form, issue-tracker, depot-report and telemetry adapters mask emails, Turkish phone
  numbers, national ID numbers and tax numbers (in the message or note text only). The app-log and
  status-page adapters do not mask, and person names and paths are not masked by any adapter yet.
- A script scans the repository for personal data. It is run by hand before each commit, not
  enforced by a hook.
- This project was written with an AI coding assistant (Claude Code) under the author's direction.
  A file-by-file record of what the AI wrote is not in this repository yet.

## License

Apache-2.0, see [LICENSE](LICENSE).
