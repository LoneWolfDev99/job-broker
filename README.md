# Job Broker

A small service that accepts GPU jobs from teams, places them on rented nodes, starts and stops
nodes to control cost, and reports cost per team. Built for the Northwind Labs take-home exercise.

**Stack:** Python 3.10+, FastAPI, SQLAlchemy 2, SQLite. Time is simulated (no real sleeps), so the
whole week-long trace replays in about 10 seconds.

The project uses [uv](https://docs.astral.sh/uv/); `make help` lists every command.

```bash
make install   # uv sync: creates .venv from uv.lock
make test      # 37 tests, ~7 s
make replay    # replay the trace, compare fair vs fifo
make run       # API on http://localhost:8000, docs at /docs
```

Running, releasing, backups and alerts are in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Code map

| File | Job |
|---|---|
| `catalog.py`, `config.py` | node types/prices/statuses; settings (env vars `BROKER_*`) |
| `models.py`, `database.py`, `state.py` | SQLAlchemy tables, engine setup, the clock row |
| `provider.py` | fake cloud: launch/terminate, startup delay, failed launches, capacity outages, spot reclaim |
| `policies.py` | queue-ordering policies (`fair`, `fifo`): one small function each |
| `scheduler.py` | placement: reuse a node, else launch one |
| `reaper.py` | idle-node reaper |
| `jobs.py` | job lifecycle operations (create/start/finish/requeue) |
| `engine.py` | moves simulated time event by event and runs the rules at each event |
| `costs.py` | cost report and attribution |
| `api.py`, `schemas.py`, `main.py` | HTTP layer |
| `replay.py` | trace cleaning, replay, wait-time and cost summary |

How it works: all state is in SQLite. `Engine.advance_to(t)` finds the next thing that happens (a job
ends, a node becomes ready, a spot node is reclaimed, an idle deadline passes) and runs one step at
that moment: finish jobs → apply provider events → schedule → start jobs on ready nodes → reap idle
nodes → commit. The HTTP API and the trace replay use the same code path.

## HTTP API

Interactive docs at `/docs`. Times are ISO-8601 UTC.

| Method & path | What it does |
|---|---|
| `POST /jobs` | Submit `{team, gpus (1/2/4/8), estimated_minutes, priority, client_key?}`. `201` new job, `200` if `client_key` was already used by that team (same job returned, `created:false`), `409` if the key is reused with a different body. |
| `GET /jobs/{id}` | Read one job |
| `POST /jobs/{id}/cancel` | Cancel while queued or running (`409` if already finished) |
| `GET /queue` | Queued jobs in the order the scheduler will consider them |
| `GET /nodes?all=` | Live nodes (or all ever launched) with used GPUs and the teams on them |
| `GET /costs?start=&end=` | GPU-hours and cost per team for a window, incl. idle and stranded cost |
| `POST /clock/advance {minutes}` | Move the simulated clock forward: jobs finish, nodes start/stop, the queue is served. Time only moves when you call this |

Optional simulation hints on `POST /jobs`: `sim_duration_minutes` and `sim_outcome` say when and how
the simulated clock ends the job. Without them a job succeeds after its estimate.

The API is the exercise's list (submit, get, cancel, list queue/nodes, cost report) plus
`POST /clock/advance`, because the clock is simulated and something has to move it. There is no
real-time mode yet (see "next"), so a running service only progresses when this is called.

## Decisions (and why)

**Whose opinion counts.** I treated the four voices as pressure on different parts of the design,
not as equals:

- *Security* asked that one team's data never sit on a machine with another team's job. **Current
  setting: teams may share a node if their jobs fit** (`share_nodes_across_teams=true`, the default),
  which trades that isolation for fewer nodes, less waste and shorter waits. Set
  `BROKER_SHARE_NODES_ACROSS_TEAMS=false` to restore strict isolation: a node then hosts one team at a
  time, and an empty node can be taken by any team (assumption: the provider wipes it between
  tenants). Both modes are tested over the whole trace. If Security's rule is a real requirement,
  turn sharing off or share only between teams they approve (not built).
- *ML engineers'* 10-minute goal is a target, not a promise: startup alone is 4–8 minutes, so the
  best case is ~8. I measure "% started within 10 min" and keep warm nodes (idle limit) to help.
- *Finance* gets accountability: every billed second lands on exactly one team or on
  "unattributed" (see cost attribution), and waste is reported as a number.
- *Platform team*: the system heals itself (retries after provider outages, replaces failed nodes,
  reaps idle ones, re-queues jobs from reclaimed nodes) so the few alerts are about real problems.

**Scheduling.** Queued jobs are taken one at a time in policy order. Each goes on the best-fitting
node that has room (and, with sharing off, no other team's jobs; ready nodes preferred; nodes still starting count, so
a burst of jobs shares one launch). If nothing fits, launch the smallest node type that fits (see
sizing below). A job that cannot be placed stays queued and smaller jobs behind it may still be
placed (backfill). Capacity outages (`CapacityUnavailable`) pause launches for 2 minutes, then retry.
At the 10-node limit an *empty* node that cannot serve the waiting job is given back to make room.

**Fairness (`fair`, the default).** Priority first, but waiting jobs age (+1 level per hour, capped
at high) so nothing starves; within a level the team with the fewest GPU-hours in the last 24 hours
goes first; then first come first served. Fair share is updated as jobs are placed within one pass.
Alternative for the comparison: plain `fifo` (ignores priority and team).

**High priority** means "earlier in the queue and never on interruptible nodes". It does **not**
preempt running jobs: jobs run for hours or days and killing one wastes all its work.

**Idle reaper.** A node with no running *or reserved* jobs is terminated after `idle_minutes`
(default 10). It is never terminated before it has been up 10 minutes, because that time is already
paid for. (Spec says "more than N"; I reap at ≥ N.)

**Spot (interruptible) nodes.** 65% cheaper, so used by default, but only for jobs that are
*low/normal priority*, *estimated ≤ 60 minutes* and *never reclaimed before*. Reclaims are a Poisson
process, 0.05 per node-hour, with a 2-minute warning (node stops taking jobs; jobs that finish in time
live). Jobs still running when the node goes are re-queued **from scratch** (no checkpoints), keep
their original queue position, and retry on-demand. Estimates are unreliable in the trace (one job
estimated at 60 minutes ran 2,880 minutes), which is why a reclaimed job is not trusted to spot again.

**Node sizing.** Node *slots* (max 10) are scarcer than GPUs. By default (`size_for_team_load`) a new
node is sized for the job + the queued jobs that could share it + what is already running there. This
gives much better waits but more stranded GPUs; `--lean-nodes` sizes for the job only (see results).

**Cost attribution.** Every billed second goes to exactly one bucket, so parts add up to the bill
(tested):

- Node running jobs → the teams running them (**busy**), split in proportion to the GPUs each has on
  the node at that moment. GPUs nobody uses on a busy node are split the same way and reported
  separately as **stranded**. A team alone on a node pays all of it.
- Node empty → the team that held most of it last (**idle**), or, before its first job, the team whose job
  caused the launch (warm-up). The 10-minute minimum top-up is idle.
- Node that never became ready → **unattributed** (provider fault, nobody's decision).

"Idle + stranded" is the true waste; Finance's "a third was idle" is probably mostly the second part.

**Restart safety.** Nodes, jobs, runs, the clock and the provider's random-number counter are all in
SQLite and committed every step. Tested: restart the app on the same file and state, idempotency and
costs carry on. The clock is simulated, so time stands still while the service is down and resumes
where it stopped after restart; nodes stay alive and billing as the exercise asks.

**Concurrency.** One writer at a time (a lock), one uvicorn worker, SQLite in WAL mode.

## Trace replay: data problems found and how they were handled

`python -m broker.replay data/01a_trace.csv` prints this list. Of 494 rows, 479 were used:

| Problem | Count | Handling |
|---|---|---|
| Exact duplicate rows | 13 | Treated as client retries: same idempotency key, so one job |
| `gpus` = 3 and 16 | 2 | Rejected (not 1/2/4/8; 16 exceeds the biggest node). Alternative: round 3 up to 4 |
| Timestamps with `+01:00`/`-07:00` offsets | 15 | Converted to UTC |
| Rows not in time order | yes | Sorted |
| Estimates far from reality (e.g. 60 → 2,880 min) | many | Scheduler uses estimates only for spot eligibility and queue order; the simulator ends jobs at `actual_minutes` |

`failed`/`cancelled` rows run for `actual_minutes` and end with that status.

## Results (seed 42, idle 10 min, teams may share nodes)

Wait = submission → first start, in minutes.

| | p50 | p90 | p99 | max | within 10 min | cost |
|---|---|---|---|---|---|---|
| **fair** (all teams) | 3.0 | 51.1 | 61.7 | 63.0 | 73% | $2,965 |
| fifo (alternative) | 4.0 | 51.0 | 61.6 | 62.4 | 73% | $2,939 |

Per team p90 (fair / fifo): forecast 4.4 / 4.4 · nlp 6.8 / 6.8 · platform 3.1 / 5.9 · speech 7.5 / 7.5 ·
**vision 56.0 / 55.8**. Platform p99: 37.5 (fair) vs 30.0 (fifo).

What this says:

1. **The two policies are nearly the same.** Once teams can share nodes, the one team with a real
   backlog (vision) is limited by the 10-node cap, not by queue order. Fair helps platform's typical
   wait (p90 3.1 vs 5.9) but its worst jobs wait a little longer (p99 37.5 vs 30.0): with this
   trace the difference is within what a different provider seed changes. I keep `fair` because its
   guarantees (aging, fair share) matter when load is heavier than this week, but this trace does
   not prove it is better.
2. **Vision is the real problem** (p90 56 min, 53% within 10 min). More nodes would fix it; the cap says
   no. This is a capacity conversation, not a tuning one.

**Sharing nodes vs strict isolation (fair policy):**

| | p50 | p90 | max | within 10 min | cost | waste (idle + stranded) | nodes launched |
|---|---|---|---|---|---|---|---|
| teams share nodes (default) | 3.0 | 51.1 | 63.0 | 73% | $2,965 | 32% | 94 |
| one team per node | 5.5 | 57.6 | 72.9 | 72% | $2,909 | 45% | 137 |

Sharing launches a third fewer nodes, cuts waste from 45% to 32% and trims waits by about 10%. Total
cost is about the same, because bigger shared nodes are bought to cut waits. This is the price of the
shared-node choice for Security: a team's jobs can now sit next to another team's.

Other runs (fair policy, teams sharing):

| Variant | p90 (all) | max | cost | waste |
|---|---|---|---|---|
| default | 51.1 | 63.0 | $2,965 | 32% |
| `--lean-nodes` (size node for job only) | 115.9 | 153.7 | $2,632 | 21% |
| `--no-spot` | 48.4 | 64.2 | $3,261 | 32% |
| seed 7 (different provider luck) | 50.7 | 63.0 | $2,910 | 34% |

- **Spot saves roughly $300–850** depending on the run, with almost no effect on waits (earlier runs
  with one team per node showed ~$850; with sharing there are fewer nodes to put on spot).
- **Idle limit:** in the one-team-per-node runs, 3 min / 10 min / 30 min cost $3,172 / $2,909 / $3,231:
  too short loses warm nodes, too long pays for empty ones. I did not re-run this sweep after
  enabling sharing; `--idle-minutes N` does it in seconds.
- **Waste is mostly stranded GPUs, not idle nodes** (~$815 vs ~$140). A 2-GPU job on a 4-GPU node
  wastes half of it by construction. This is the main cost lever left.
- Run-to-run noise from the fake provider is a few percent on cost; don't read much into small gaps.

## What I cut, and what I would do next

Cut: requirement 5 is deliberately simple (one policy plus aging), and policy comparison covers only
two policies. Not done: real-time clock mode, Alembic migrations, authentication, pagination.

Next, in order of value:

1. **Cut stranded GPUs:** pack jobs by estimated end time so nodes empty together, and let Security
   name which teams may share (today it is all teams or none).
2. **Wall-clock mode:** a background loop calling `advance_to(time.time())` so the service runs for real.
3. **Checkpoint-aware spot** and trusting per-team estimate accuracy (speech underestimates badly).
4. **Reserve capacity** for a team that is starving at the node cap (the head-of-queue job that needs
   a whole free node can still wait behind small jobs; aging helps ordering but not capacity).
5. Alembic migrations, API auth, and Postgres if more than one replica is ever needed.

## AI use, time

- AI used: **Claude (Claude Code)** wrote the first version of the code and tests from my spec, and I
  reviewed the output. Replace this paragraph with what you actually did before you submit.
- Started: _fill in_. Finished: _fill in_. Hours worked including AI: _fill in_.
- Not committed: this repo has no git history yet; commit in small steps before submitting.
