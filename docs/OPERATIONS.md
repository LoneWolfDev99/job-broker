# Operating the Job Broker

Goal: a small platform team can run this without being paged every week. The service heals itself
from the common failures; the few alerts below are for things only a person can fix.

## Run locally

Requires [uv](https://docs.astral.sh/uv/). No other setup.

```bash
make install   # uv sync: creates .venv from uv.lock
make run       # http://localhost:8000  (API docs at /docs)
curl localhost:8000/queue
```

- State is one SQLite file, `data/broker.db`, created on first start. Delete it to start fresh.
- Config is environment variables only (`BROKER_*`, see `broker/config.py`), for example
  `BROKER_IDLE_MINUTES=5 make run`. No secrets exist today; real provider credentials would come from
  the environment or a secret store, never the repo.
- To keep it running in the background on a server: `uv run uvicorn broker.main:app --host 0.0.0.0
  --port 8000 --workers 1` under a process supervisor (systemd, launchd) with restart-on-failure.
  Keep **one worker**: the simulated clock is a single timeline and SQLite has one writer.

## Ship

There is no automated pipeline. Before releasing, run the same checks by hand:

```bash
make lint && make test && make replay
```

Deploy a tagged version only (`git checkout vX.Y.Z && uv sync --frozen`, then restart the service),
never an untagged branch.

## Deploy and roll back

One instance, one worker, so a deploy is stop → update → start (a few seconds of downtime). That is
fine because submits are idempotent (`client_key`): clients retry and nothing is lost. Before
upgrading: `make backup`.

- **Roll back:** check out the previous tag, `uv sync --frozen`, restart. If a release changed the
  schema, also restore the backup taken before it. Schema changes are additive until Alembic is added
  (known gap).
- **Backup:** `make backup` uses SQLite's online `.backup` (safe while running). Schedule it daily and
  copy off the host. **Restore:** stop, replace `data/broker.db`, start; the service resumes from the
  stored clock, nodes and jobs. Test a restore once a quarter.

## Observe

The API is deliberately small (no health or metrics endpoints), so monitoring uses what is there:
`GET /queue` (oldest queued job and its age), `GET /nodes` (nodes alive), `GET /costs` (spend and
waste). A probe that polls `/queue` doubles as the liveness check. Logs go to stdout (the supervisor
or a log agent collects them). A Prometheus `/metrics` endpoint would be the first thing to add if
this were run for real.

## Alerts: page only for these

| Alert | Condition (checked by polling the API) | Page? | First action |
|---|---|---|---|
| Service down | `GET /queue` fails for 3 min | **Page** | Check the service logs; disk full? DB file locked or corrupt? restore latest backup |
| Queue stuck | oldest job in `/queue` waiting > 30 min for 15 min **and** fewer than 10 nodes in `/nodes` | **Page** | Provider outage longer than the broker's retries, or a scheduler bug. Look for repeated `CapacityUnavailable` |
| Spend runaway | `/costs` total grows per day > 2× the 14-day median | Ticket (next business day) | `GET /costs`: which team? Forgotten long job or a retry loop? |
| Queue slow | oldest wait > 30 min for 1 h while 10 nodes are alive | Ticket | The 10-node limit is the bottleneck: a capacity decision, not an incident |
| Waste high | `(idle + stranded) / total` > 50% weekly (from `/costs`) | Weekly report | Review node sizing and idle limit |

What does **not** page, because the service handles it: one failed launch (replaced automatically),
a provider capacity outage (retried every 2 minutes), a spot reclaim (job re-queued), an idle node.

## Day-to-day

- **Cost question from Finance:** `GET /costs?start=...&end=...` per team, with idle and stranded cost.
- **Tune:** `BROKER_IDLE_MINUTES`, `BROKER_POLICY`, `BROKER_USE_SPOT`. Test a change offline first:
  `uv run python -m broker.replay data/01a_trace.csv --idle-minutes 5`.
- **Stuck job:** `POST /jobs/{id}/cancel`.

## Known gaps (honest list)

- No wall-clock mode: time moves only via `POST /clock/advance` (or `Engine.advance_to` in replay and tests). A real
  deployment needs a loop that advances to the current time, and a real provider adapter behind `FakeProvider`'s interface.
- Single instance. Going to several replicas means Postgres and a leader election for the engine.
- No authentication or rate limits on the API; put it behind the internal gateway.
- No migrations tool yet (`create_all` only).
