# Load test (Locust)

`locustfile.py` simulates two kinds of caller against a running kb-service instance:

- **AgentUser**: signed `POST /api/read` with the fixed questions of `eval/regression/questions.json`. A response is a failure unless it is HTTP 200 and an answerable question returns the expected page.
- **MapUser**: a person on the graph map (`/map/api/graph`, `search`, `node`, `repos`).

## How to run

Start an instance (see `docs/HOW_TO_USE.md`, part C) with `KB_AGENT_PRINCIPALS='{"load-sp":"<an agent name>"}'`, and for a capacity run turn the request limits off (`KB_RATE_AGENT_PER_MIN=0 KB_RATE_USER_PER_MIN=0`). Then, with Locust installed in its own environment:

```sh
KB_SIGNING_KEY=<the server's key> locust -f eval/load/locustfile.py AgentUser \
  --host http://127.0.0.1:8796 --headless -u 25 -r 25 -t 30s --csv out/read-25
```

Use `MapUser` in place of `AgentUser` for the map.

## Recorded run, 2026-12-08

**Conditions. Read these before quoting a number.**

- One service process (one uvicorn worker) on a developer laptop (10 cores, 16 GB), Locust on the same machine.
- Pages read from the sample file (`KB_DEMO_PAGES`), so no Confluence call. No answer model. Hash embeddings.
- The local re-ranking model was held to 2 CPU threads at low priority by the wrapper that guards model runs on that machine, and other local programs were running. On Databricks the re-ranker is a hosted model, so read latency there is a different question that this run does not answer.
- Each step ran 20 to 30 seconds. At 50 and 100 simulated agents the queue was longer than the step, so the request counts are low and the upper percentiles are cut off by the step length.
- "Users" is the number of simulated callers active at once (the concurrency).

### Agent reads, limits off

| Concurrent agents | Requests | HTTP errors | Wrong page for an answerable question | Requests/s | Median | 95th percentile |
|---|---|---|---|---|---|---|
| 1 | 117 | 0 | 0 | 3.9 | 0.24 s | 0.44 s |
| 10 | 120 | 0 | 0 | 4.1 | 2.3 s | 2.8 s |
| 25 | 111 | 0 | 0 | 3.8 | 6.4 s | 8.2 s |
| 50 | 94 | 0 | 0 | 3.2 | 8.9 s | 25 s |
| 100 | 75 | 0 | 0 | 2.6 | 11 s | 28 s |

One process serves about 4 reads a second under these conditions. More callers do not raise that: requests queue, and latency grows roughly in step with the number of callers. Nothing errored and no answerable question got the wrong page at any level. (A run on 2026-12-07 under lighter conditions measured about 8 a second.)

Server memory after the read steps: about 770 MB.

**Unanswerable questions at the read step.** Of the five unanswerable questions in the set, the real re-ranking model refused two at `/api/read` and returned related passages for three (best relevance 0.34, 0.78 and 0.96; the bar is 0.30). For those three the refusal has to come from the answer step: the model is told to refuse when the sources do not hold the answer, and the guard removes unsupported sentences. The CI regression check uses a word-overlap stand-in for the re-ranker and refuses all five, so it does not show this.

### Agent reads, limits on (120 a minute per agent)

| Concurrent agents | Duration | Requests | Accepted | Refused with 429 | Median |
|---|---|---|---|---|---|
| 10 | 60 s | 3,785 | 120 | 3,665 | 48 ms |

The limit held under load, and refusals are cheap.

### Map, small graph (121 items, 259 links)

| Concurrent viewers | Requests | Errors | Requests/s | Median | 95th percentile |
|---|---|---|---|---|---|
| 10 | 333 | 0 | 17.6 | 3 ms | 8 ms |
| 50 | 1,276 | 0 | 64.4 | 3 ms | 11 ms |
| 100 | 3,438 | 0 | 173.2 | 2 ms | 12 ms |
| 200 | 5,500 | 39 | 277.6 | 2 ms | 12 ms |

The 39 errors at 200 were connections reset while all 200 viewers connected in the same second; none came later. Viewers pause 0.2 to 1 second between clicks, so requests per second here is set by the number of viewers, not by a ceiling. The 50-viewer step ran straight after the read steps and its 99th percentile (5.1 s) reflects that leftover queue.

### Map, large graph (11,352 items, 42,641 links)

| Concurrent viewers | Requests | Errors | Requests/s | Median | 95th percentile |
|---|---|---|---|---|---|
| 10 | 304 | 0 | 15.4 | 5 ms | 0.22 s |
| 50 | 1,100 | 0 | 55.6 | 0.10 s | 1.1 s |
| 100 | 1,086 | 0 | 56.3 | 0.68 s | 6.1 s |

About 56 requests a second is the ceiling for one process on a graph this size. The request that returns the whole graph is the slow one: at 100 viewers its median was 1.3 s and its 95th percentile 14 s, while search and single-item requests had a median near 0.65 s.

## Recorded run, 2026-12-13

**Conditions.** One service process on a developer laptop, Locust on the same machine. Sample pages (`KB_DEMO_PAGES`), no answer model, hash embeddings. The local re-ranking model ran under the same guard wrapper as the 2026-12-08 run. Request limits off, 30 s per step, small sample graph. Not run this time: 50 and 100 agents, limits on, the large graph.

### Agent reads, limits off

| Concurrent agents | Requests | HTTP errors | Requests/s | Median | 95th percentile |
|---|---|---|---|---|---|
| 1 | 91 | 0 | 3.1 | 0.28 s | 0.47 s |
| 10 | 171 | 0 | 6.0 | 1.6 s | 2.4 s |
| 25 | 161 | 0 | 5.6 | 4.2 s | 5.5 s |

No answerable question got the wrong page. Server memory after the run: about 470 MB.

### Map, small graph

| Concurrent viewers | Requests | Errors | Requests/s | Median | 95th percentile |
|---|---|---|---|---|---|
| 10 | 480 | 0 | 16.8 | 3 ms | 9 ms |
| 50 | 2,541 | 0 | 85.5 | 3 ms | 9 ms |
| 100 | 5,065 | 0 | 169.9 | 3 ms | 10 ms |

## What this does not show

- Anything on Databricks, with live Confluence reads, a hosted re-ranker or an answer model.
- More than one process. Request limits, replay memory and caches are per process.
- `/api/guard`, the console, or a build running at the same time.
