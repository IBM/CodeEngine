# interactive-fleets

A **submit-and-wait** HTTP endpoint in front of IBM Code Engine Fleets.
A Code Engine **Function** accepts a JSON object, runs it as a fleet task, waits a
bounded time for the result in COS and returns it — or returns a `task_id` you can
poll later.

The sample worker does a trivial "enrichment" (word/char counts, reversed keys).
Replace `process()` in [`task-container/entrypoint.py`](task-container/entrypoint.py)
with your own workload (inference, document processing, …).

This sample is intentionally minimal. It is meant as a foundation for later, more advanced interactive-fleet scenarios that build on it.

---

## Architecture

```mermaid
flowchart LR
    Caller -->|"POST /  (Bearer token)"| Fn["Function<br/>function/__main__.py"]
    Caller -->|"GET /result/{task_id}"| Fn
    Fn -->|"CE API add_tasks<br/>args = [json input]"| Fleet["Fleet<br/>task-container/entrypoint.py"]
    Fleet -->|"write via COS mount<br/>/data/results/&lt;prefix&gt;/&lt;task_id&gt;.json"| COS[(COS bucket of PDS<br/>fleet-output-store)]
    Fn -.->|"poll GET (IAM bearer)"| COS
```

The function authenticates to the CE API and COS with an **IAM trusted profile**
(compute resource token → IAM token). No API keys are stored anywhere.

## Files

| File                                           | Purpose                                                                                                                                            |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`deploy`](deploy)                             | Idempotent: builds the image, creates the fleet, sets up trusted profile + API token, deploys the function, removes fleets of previous deployments |
| [`test`](test)                                 | End-to-end check against the deployed function (exit code ≠ 0 on failure)                                                                          |
| [`test-fleet`](test-fleet)                     | End-to-end check of the fleet alone: submits a task directly, bypassing the function                                                               |
| [`clean`](clean)                               | Deletes everything `deploy` created                                                                                                                |
| [`lib.sh`](lib.sh)                             | Helpers and names shared by the scripts.    Wraps `ibmcloud` so every executed CLI call is printed exactly (secret values masked)                  |
| [`function/__main__.py`](function/__main__.py) | The Code Engine Function (Python, stdlib only), built by `deploy` into a code bundle image                                                         |
| [`task-container/`](task-container)            | Worker image (Distroless Python)                                                                                                                   |
| [`tests/`](tests)                              | Unit tests for function and worker, run locally without IBM Cloud                                                                                  |

---

## Prerequisites

- IBM Cloud CLI with the `code-engine` plugin, plus `jq`, `openssl`, `curl`
- A Code Engine project with the fleet sandbox from [`../init-fleet-sandbox`](../init-fleet-sandbox):
  persistent data stores `fleet-task-store` and `fleet-output-store`, subnet pool
  `fleet-subnetpool`, registry secret `ce-auto-icr-private-eu-de`
- `ibmcloud ce project select --name <project>`
- Permission to create IAM trusted profiles and policies (or an admin runs `deploy` once;
  afterwards use `SKIP_PROFILE=1`)
- Your IBM Container Registry namespace: `export ICR_NAMESPACE=<namespace>`

## Deploy

```bash
export ICR_NAMESPACE=<namespace>
./deploy
./test
```

`deploy` is safe to re-run:

- The image tag and fleet name are derived from a hash of `task-container/`
  (`interactive-fleets-<hash>`). Without changes, image and fleet are reused.
- After a worker change a new image + fleet are created, the function is switched to
  the new fleet and fleets of previous deployments are deleted (`KEEP_OLD_FLEETS=1` keeps them).
- Trusted profile, link and policies are only created if missing. The policies are
  **Writer** on the Code Engine project and **Object Reader** on the results bucket.
- A random API token is created once in the secret `interactive-fleet-fn-auth`.
- The function is built from `function/` into a code bundle
  `<ICR_REGISTRY>/<ICR_NAMESPACE>/interactive-fleet-fn:<hash>` (runtime `python-3.13`);
  the build is skipped while `function/__main__.py` is unchanged.

### Deploy options

| Variable                                  | Default                     | Description                                                                                                             |
| ----------------------------------------- | --------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `ICR_NAMESPACE`                           | **required**                | Container registry namespace                                                                                            |
| `ICR_REGISTRY`                            | `private.de.icr.io`         | Registry host                                                                                                           |
| `REGISTRY_SECRET`                         | `ce-auto-icr-private-eu-de` | Registry secret for build and fleet                                                                                     |
| `NAME_PREFIX`                             | `interactive-fleets`        | Prefix of fleet and buildrun names                                                                                      |
| `FN_NAME`                                 | `interactive-fleet-fn`      | Function name                                                                                                           |
| `TRUSTED_PROFILE_NAME`                    | `interactive-fn-access`     | IAM trusted profile                                                                                                     |
| `OUTPUT_STORE`                            | `fleet-output-store`        | PDS mounted into the worker; its bucket is read by the function                                                         |
| `TASKS_STATE_STORE`                       | `fleet-task-store`          | PDS for the fleet task state                                                                                            |
| `SUBNETPOOL`                              | `fleet-subnetpool`          | Subnet pool for fleet workers                                                                                           |
| `COS_PREFIX`                              | `interactive-fleet-result`  | Folder for results in the bucket (passed to function **and** worker)                                                    |
| `COS_BUCKET`, `COS_ENDPOINT`              | from `OUTPUT_STORE`         | Override bucket discovery                                                                                               |
| `COS_INSTANCE_NAME` / `COS_INSTANCE_GUID` | the only COS instance       | COS instance of the bucket (for the IAM policy)                                                                         |
| `FLEET_MIN_SCALE`                         | `0`                         | Warm workers. `0` = no idle cost, but the first request after idle waits for a worker to boot (usually minutes → `202`) |
| `FLEET_MAX_SCALE`                         | `2`                         | Max parallel tasks                                                                                                      |
| `FLEET_SCALE_DOWN_DELAY`                  | `300`                       | Idle seconds before scale-down                                                                                          |
| `FLEET_RETRYLIMIT`                        | `2`                         | Retries for crashed tasks                                                                                               |
| `FLEET_CPU` / `FLEET_MEMORY`              | `1` / `2G`                  | Resources per task                                                                                                      |
| `FN_RUNTIME` | `python-3.13` | Function runtime; `ibmcloud ce fn runtimes --all` lists the available ones |
| `MAX_EXECUTION_TIME`                      | `120`                       | Function time limit (s)                                                                                                 |
| `POLL_TIMEOUT`                            | `90`                        | Default wait for a result (s); must be ≤ `MAX_EXECUTION_TIME - 20`                                                      |
| `SKIP_PROFILE`                            | `0`                         | `1` = don't touch the trusted profile                                                                                   |
| `KEEP_OLD_FLEETS`                         | `0`                         | `1` = don't delete fleets of previous deployments                                                                       |

---

## API

All requests need `Authorization: Bearer <API_TOKEN>`:

```bash
export FN_URL=$(ibmcloud ce fn get --name interactive-fleet-fn --output json | jq -r .endpoint)
export API_TOKEN=$(ibmcloud ce secret get --name interactive-fleet-fn-auth --decode --output json | jq -r .data.API_TOKEN)
```

### `POST /` — submit

Body: a JSON object (max. 64 KiB). Every field is passed to the worker, except
`poll_timeout` (seconds to wait for the result; default `POLL_TIMEOUT`, capped at
`MAX_EXECUTION_TIME - 20`; `0` = return immediately).

```bash
curl -s -X POST "$FN_URL" -H "Authorization: Bearer $API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name": "Alice", "city": "Berlin"}' | jq .
```

**200** — finished within the wait time:

```json
{
  "task_id": "a3f5b8c2-4d1e-4b5a-9c3f-1e2d3c4b5a6f",
  "status": "completed",
  "result": {
    "word_count": 2,
    "char_count": 12,
    "reversed_keys": ["name", "city"],
    "summary": "Enriched 2 field(s) from input."
  },
  "finished_at": "2026-12-02T12:00:00.123456+00:00",
  "processing_node": "worker-abc123"
}
```

Note: Code Engine does not preserve the order of the JSON fields (they arrive sorted
by key), so the worker must not depend on field order.

If the worker's `process()` raised an exception: also **200**, with
`"status": "failed"` and `"error": "<ExceptionType>: <message>"` instead of `result`.

**202** — still running:

```json
{ "task_id": "b4e6…", "status": "pending", "retrieve_path": "/result/b4e6…" }
```

### `GET /result/{task_id}` — retrieve

```bash
curl -s "$FN_URL/result/<task_id>" -H "Authorization: Bearer $API_TOKEN" | jq .
```

- **200** — same body as the 200 above (`completed` or `failed`)
- **404** — `{"task_id": …, "status": "pending_or_unknown"}`: still running, or the id does not exist

> **Which id?** Every fleet task has two UUIDs. Use the `task_id` returned by `POST /`;
> it is shown as **Task index** in `ibmcloud ce fleet task list` and the console.
> The column **ID** is Code Engine's internal task id — `/result/<ID>` always returns 404.

### Errors

Errors always look like `{"status": "error", "error": "<message>"}`:

| Code      | Meaning                                                                                   |
| --------- | ----------------------------------------------------------------------------------------- |
| 400       | Body not a JSON object, invalid `poll_timeout`, invalid task id                           |
| 401       | Missing/wrong API token                                                                   |
| 404 / 405 | Unknown path / wrong method (only `POST /` and `GET /result/{id}` exist)                  |
| 413       | Input larger than 64 KiB — put large data in COS and pass a reference                     |
| 500       | Function misconfigured (missing env var)                                                  |
| 502       | IAM, CE API or COS failed (e.g. missing IAM policy, wrong bucket). Not retried by waiting |

A task whose worker **crashes** (OOM, image pull error, …) writes no result; it stays
`pending_or_unknown`. Check `ibmcloud ce fleet task list --fleet-id <id>` and the fleet logs.

---

## Contract between function and worker

1. The function generates `task_id` (UUID) and calls `add_tasks` with
   `{"idx": "<task_id>", "args": ["<json input incl. task_id>"]}`.
2. The worker reads `sys.argv[1]`, calls `process(input_without_task_id)` and writes
   `${RESULTS_DIR}/${COS_PREFIX}/<task_id>.json` (atomically via temp file + rename):
   `{"task_id", "status": "completed", "result", "finished_at", "processing_node"}` or
   `{"task_id", "status": "failed", "error", …}`.
   `RESULTS_DIR=/data/results` is the mount of `OUTPUT_STORE`; `COS_PREFIX` is set on
   the fleet by `deploy`.
3. The function returns that document (as is) to the caller.

## Customising the workload

Edit `process()` in [`task-container/entrypoint.py`](task-container/entrypoint.py),
then `./deploy` — it builds a new image, creates a new fleet and switches the function over.

## Testing

```bash
python3 -m unittest discover -s tests   # local unit tests, no cloud needed
./test                            # against the deployment
TASK_ID=<id> ./test               # fetch a single result
./test-fleet                      # fleet only: submit a task directly, bypassing the function
```

`./test-fleet` adds a task with `ibmcloud ce fleet task create` and reads the result
from COS with your own IAM token (public COS endpoint). If `./test` fails but
`./test-fleet` passes, the problem is in the function (trusted profile, token, env).

## Security

- The function is publicly reachable; the API token (secret `interactive-fleet-fn-auth`)
  is the only protection. Rotate it by deleting the secret and running `./deploy`
  (then `ibmcloud ce fn update --name interactive-fleet-fn` to pick up the new value if needed).
- Anyone with the token can start tasks (cost!) and read results by `task_id`.
- The trusted profile can add tasks to **every** fleet in the project and read the results bucket.

## Result retention

Results stay in the bucket. [`../init-fleet-sandbox`](../init-fleet-sandbox) creates a
lifecycle rule that expires `interactive-fleet-result/` after 1 day for newly created
sandboxes. For existing buckets, add such a rule yourself or delete the folder.

## Cleanup

```bash
./clean            # asks before every step
./clean -y         # no questions
ICR_NAMESPACE=<ns> ./clean -y --images   # also delete all task image and function code bundle tags
```
