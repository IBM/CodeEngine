# interactive-docling

An **HTTP API for document conversion** with [Docling](https://docling-project.github.io/docling/)
on IBM Code Engine Fleets. You send a list of PDF URLs, the fleet converts them **in
parallel** to Markdown and to the lossless DoclingDocument JSON, and you fetch the results
by job id.

---
## Architecture

```mermaid
flowchart LR
    Caller -->|"POST /jobs {documents:[urls]}"| Fn["Function<br/>function/__main__.py"]
    Caller -->|"GET /jobs/{id}"| Fn
    Caller -->|"GET /jobs/{id}/documents/{n}"| Fn
    Fn -->|"PUT manifest.json"| COS
    Fn -->|"add_tasks: 1 task per document"| Task
    subgraph Worker["Fleet worker (mx3d-24x240)"]
        Serve["docling-serve :5001<br/>started once by the prehook<br/>models loaded once"]
        Task["Task containers (thin client)<br/>task-container/entrypoint.py"]
        Task -->|"POST /v1/convert/source"| Serve
    end
    Task -->|"download"| Web((PDF URLs))
    Task -->|"COS mount: document.md,<br/>document.json, status.json"| COS[(COS bucket of PDS<br/>fleet-output-store)]
    Fn -.->|"list + get (IAM bearer)"| COS
```

### Heavy service per worker, thin tasks

Docling needs a ~2.3 GB image with PyTorch and its models. Instead of putting that into
every task, the fleet uses a **worker prehook** ([`prehook.sh`](prehook.sh)), the same
pattern as `tutorials/clef-on-fleets` with ollama:

- When a worker starts, the prehook runs **once**: it starts the official
  `docling-serve` image with `podman` on port 5001 and waits until the models are loaded
  (`GET /ready`). The image comes straight from quay.io, not from your registry.
- Each **task** is a ~20 MB distroless Python container: it downloads the document,
  sends it to `http://host.containers.internal:5001` and writes the results to COS.
- All tasks on a worker share the warm models; only the first task on a new worker
  waits for the prehook (image pull + model loading, a few minutes).

The prehook is passed as `__CE_INTERNAL_HOOK_AFTER_STARTUP` (plus `…_RETRY_LIMIT` and
`…_MAX_EXECUTION_TIME`), like in the `run_hook_*` samples. Watch its progress with
`ibmcloud ce fleet worker list --fleet-id <id>`; if tasks stay pending for long, the
prehook is usually still pulling the image or loading the models.
## Files

| File                                           | Purpose                                                                                                    |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| [`deploy`](deploy)                             | Idempotent: builds task image and function, creates the fleet, sets up trusted profile + API token         |
| [`test`](test)                                 | End-to-end check through the function: job with a real PDF and a broken URL, results, error handling       |
| [`test-fleet`](test-fleet)                     | End-to-end check of the fleet alone: submits a task directly, bypassing the function                       |
| [`clean`](clean)                               | Deletes everything `deploy` created                                                                        |
| [`lib.sh`](lib.sh)                             | Helpers and names shared by the scripts. Prints every executed `ibmcloud` call (secret values masked)      |
| [`function/__main__.py`](function/__main__.py) | The Code Engine Function (Python, stdlib only), built by `deploy` into a code bundle image                 |
| [`prehook.sh`](prehook.sh)                     | Worker prehook: starts docling-serve once per worker (placeholders filled in by `deploy`)                  |
| [`task-container/`](task-container)            | Task image: distroless Python + [`entrypoint.py`](task-container/entrypoint.py), a thin docling-serve client |
| [`tests/`](tests)                              | Unit tests for function and worker, run locally without IBM Cloud and without Docling                      |

---

## Prerequisites

- IBM Cloud CLI with the `code-engine` plugin, plus `jq`, `openssl`, `curl`
- A Code Engine project with the fleet sandbox from [`../../init-fleet-sandbox`](../../init-fleet-sandbox):
  persistent data stores `fleet-task-store` and `fleet-output-store`, subnet pool
  `fleet-subnetpool` **with a public gateway** (workers download the PDFs from the internet),
  registry secret `ce-auto-icr-private-eu-de`
- Worker profile `mx3d-24x240` available in your region (or set `FLEET_WORKER_PROFILE`)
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

`deploy` behaves like in `wordcount`: the fleet is named after a hash of the task image,
`prehook.sh` and the Docling settings and is reused while they are unchanged; after a
change a new fleet is created, the function is switched over and old fleets are deleted
(`KEEP_OLD_FLEETS=1` keeps them). The task image is ~20 MB, so the registry's free plan
(512 MB) is enough.

The function is built as well: `deploy` builds `function/` into a code bundle
`<ICR_REGISTRY>/<ICR_NAMESPACE>/interactive-docling-fn:<hash>` (runtime `python-3.13`) and
skips the build while `function/__main__.py` is unchanged.

The trusted profile `interactive-docling-fn-access` gets **Writer** on the Code Engine
project (`add_tasks`) and **Content Reader** + **Object Writer** on the results bucket
(list/read results, write the job manifest).

### Deploy options

| Variable                                  | Default                         | Description                                                                                   |
| ----------------------------------------- | ------------------------------- | --------------------------------------------------------------------------------------------- |
| `ICR_NAMESPACE`                           | **required**                    | Container registry namespace                                                                  |
| `ICR_REGISTRY`                            | `private.de.icr.io`             | Registry host                                                                                 |
| `REGISTRY_SECRET`                         | `ce-auto-icr-private-eu-de`     | Registry secret for build and fleet                                                           |
| `NAME_PREFIX`                             | `interactive-docling`           | Prefix of fleet and buildrun names                                                            |
| `FN_NAME`                                 | `interactive-docling-fn`        | Function name                                                                                 |
| `TRUSTED_PROFILE_NAME`                    | `interactive-docling-fn-access` | IAM trusted profile                                                                           |
| `OUTPUT_STORE`                            | `fleet-output-store`            | PDS mounted into the worker; its bucket is read and written by the function                   |
| `TASKS_STATE_STORE`                       | `fleet-task-store`              | PDS for the fleet task state                                                                  |
| `SUBNETPOOL`                              | `fleet-subnetpool`              | Subnet pool for fleet workers                                                                 |
| `COS_PREFIX`                              | `interactive-docling`           | Folder in the bucket (passed to function **and** worker)                                      |
| `COS_BUCKET`, `COS_ENDPOINT`              | from `OUTPUT_STORE`             | Override bucket discovery                                                                     |
| `COS_INSTANCE_NAME` / `COS_INSTANCE_GUID` | the only COS instance           | COS instance of the bucket (for the IAM policies)                                             |
| `FLEET_WORKER_PROFILE`                    | `mx3d-24x240`                   | Worker profile (24 vCPU / 240 GB)                                                             |
| `FLEET_CPU` / `FLEET_MEMORY`              | `12` / `4G`                     | Slot per task. The task is a thin client; `FLEET_CPU` decides how many tasks share a worker (24 / 12 = 2) |
| `DOCLING_IMAGE`                           | `quay.io/docling-project/docling-serve-cpu:v1.40.0` | Image the prehook runs, see [GPU](#gpu)                                   |
| `DOCLING_WORKERS`                         | `2`                             | Parallel conversions in docling-serve; keep equal to tasks per worker                         |
| `DOCLING_THREADS`                         | `FLEET_CPU`                     | Threads per conversion                                                                        |
| `DOCLING_MAX_SYNC_WAIT`                   | `3600`                          | Max. seconds per document                                                                     |
| `FLEET_MAX_SCALE`                         | `4`                             | Max documents converted in parallel                                                           |
| `FLEET_MIN_SCALE`                         | `0`                             | Warm task slots. `0` = no idle cost, but the first job after idle waits minutes for a worker  |
| `FLEET_SCALE_DOWN_DELAY`                  | `300`                           | Idle seconds before scale-down                                                                |
| `FLEET_RETRYLIMIT`                        | `2`                             | Retries for crashed tasks (OOM, …). Conversion errors are reported, not retried               |
| `FN_RUNTIME`                              | `python-3.13`                   | Function runtime; `ibmcloud ce fn runtimes --all` lists the available ones                    |
| `MAX_EXECUTION_TIME`                      | `120`                           | Function time limit (s)                                                                       |
| `MAX_DOCUMENTS`                           | `100`                           | Max documents per job                                                                         |
| `SKIP_PROFILE`                            | `0`                             | `1` = don't touch the trusted profile                                                         |
| `KEEP_OLD_FLEETS`                         | `0`                             | `1` = don't delete fleets of previous deployments                                             |

---

## API

All requests need `Authorization: Bearer <API_TOKEN>`:

```bash
export FN_URL=$(ibmcloud ce fn get --name interactive-docling-fn --output json | jq -r .endpoint)
export API_TOKEN=$(ibmcloud ce secret get --name interactive-docling-fn-auth --decode --output json | jq -r .data.API_TOKEN)
```

Typical flow:

```bash
JOB=$(curl -s -X POST "$FN_URL/jobs" -H "Authorization: Bearer $API_TOKEN" \
        -H 'Content-Type: application/json' \
        -d '{"documents": ["https://arxiv.org/pdf/2206.01062", "https://arxiv.org/pdf/2305.03393"]}' | jq -r .job_id)

# repeat (e.g. every 15 s) until status != "running"
curl -s "$FN_URL/jobs/$JOB" -H "Authorization: Bearer $API_TOKEN" | jq .

curl -s "$FN_URL/jobs/$JOB/documents/0" -H "Authorization: Bearer $API_TOKEN" > doc0.md
curl -s "$FN_URL/jobs/$JOB/documents/0?format=json" -H "Authorization: Bearer $API_TOKEN" > doc0.json
```

### `POST /jobs` — create a job

Body: `{"documents": ["https://…", …]}` — 1 to `MAX_DOCUMENTS` https URLs (max. 2048
characters each). The worker downloads each URL (max. 100 MB) and converts it.

**202**

```json
{ "job_id": "j-7f3a91c2…", "status": "running", "documents": 2, "status_url": "/jobs/j-7f3a91c2…" }
```

### `GET /jobs/{job_id}` — job status

Returns the current state immediately. Poll it until `status` is no longer `running`.

**200**

```json
{
  "job_id": "j-7f3a91c2…",
  "status": "completed_with_errors",
  "created_at": "2026-12-03T10:15:02.123456+00:00",
  "total": 2, "completed": 1, "failed": 1, "pending": 0,
  "documents": [
    { "doc": 0, "source": "https://arxiv.org/pdf/2206.01062", "status": "completed",
      "result_url": "/jobs/j-7f3a91c2…/documents/0" },
    { "doc": 1, "source": "https://example.com/missing.pdf", "status": "failed",
      "error": "HTTPError: HTTP Error 404: Not Found" }
  ]
}
```

`status` is `running`, `completed` (all documents converted) or `completed_with_errors`
(all finished, at least one failed). Document states: `pending`, `completed`, `failed`.

### `GET /jobs/{job_id}/documents/{n}[?format=md|json]` — result

- **200** — `format=md` (default): Markdown (`text/markdown`).
  `format=json`: the [DoclingDocument](https://docling-project.github.io/docling/concepts/docling_document/)
  — the lossless structure with element types, hierarchy, table cells and page
  positions; use it for RAG chunking with source references or to re-export without
  converting again. It is typically 5–20× larger than the Markdown.
- **404** — `{"status": "pending"}` while the document is not finished; error for an
  unknown job or index
- **422** — `{"status": "failed", "error": "…"}` conversion or download failed

### Errors

Errors always look like `{"status": "error", "error": "<message>"}`:

| Code      | Meaning                                                                                  |
| --------- | ---------------------------------------------------------------------------------------- |
| 400       | Body not a JSON object, invalid `documents`, invalid job id or `format`                  |
| 401       | Missing/wrong API token                                                                  |
| 404 / 405 | Unknown path, job or document / wrong method                                             |
| 413       | More than `MAX_DOCUMENTS` documents                                                      |
| 422       | Document failed (see above)                                                              |
| 500       | Function misconfigured (missing env var)                                                 |
| 502       | IAM, CE API or COS failed (e.g. missing IAM policy). If `add_tasks` fails after the manifest was written, the job stays `running` forever — create a new one |

A task whose worker **crashes** (OOM, image pull error, …) writes no `status.json`; its
document stays `pending`. Check `ibmcloud ce fleet task list --fleet-id <id>` and the
fleet logs. Very large results may exceed the function's response size limit; read them
from COS directly in that case.

---

## Bucket layout

Everything for a job lives under one prefix in the bucket of `fleet-output-store`:

```
<bucket>/interactive-docling/jobs/
└── j-7f3a91c2…/
    ├── manifest.json        ← function: {"job_id", "created_at", "documents": [urls]}
    ├── 0/
    │   ├── document.md      ← worker (success only)
    │   ├── document.json    ← worker (success only)
    │   └── status.json      ← worker, written LAST: {"status": "completed", "pages", "bytes", "duration_s", …}
    ├── 1/
    │   └── status.json      ← {"status": "failed", "error": "…"}
    └── 2/                   ← nothing yet → pending
```

## Contract between function and worker

1. `POST /jobs` writes `manifest.json` (the *should*), then calls `add_tasks` once with
   one task per document: `{"idx": "<job_id>-<n>", "args": ["{\"job_id\", \"doc\": n, \"source\": url}"]}`.
2. The task downloads `source`, has the worker's docling-serve convert it and writes
   `document.md` and `document.json`, then **`status.json` last** (each atomically via
   temp file + rename). On any document error it writes only `status.json` with
   `"status": "failed"` and removes results of an earlier attempt, and exits 0. If
   docling-serve is not reachable, or the task crashes, it exits != 0 without a status
   and the fleet retries it (`FLEET_RETRYLIMIT`).
3. `GET /jobs/{id}` lists the job prefix once: `status.json` present = finished,
   `document.md` present = completed, otherwise failed (only then `status.json` is read
   for the error). Missing `status.json` = pending.

## Testing

```bash
python3 -m unittest discover -s tests   # local unit tests, no cloud, no Docling needed
./test                                  # through the function (job, polling, results, errors)
./test-fleet                            # fleet only: one task via `ibmcloud ce fleet task create`
JOB_ID=<id> ./test                      # show the status of one job
```

Both end-to-end tests convert `https://arxiv.org/pdf/2206.01062` (the DocLayNet paper) and
wait up to 15 minutes (`RESULT_TIMEOUT`) to cover a cold fleet. If `./test` fails but
`./test-fleet` passes, the problem is in the function (trusted profile, token, env).

## GPU

Only docling-serve needs the GPU, not the tasks. Use a GPU worker profile and the CUDA
image; the prehook detects the GPU and passes it to the container:

```bash
FLEET_WORKER_PROFILE=gx3-24x120x1l40s FLEET_CPU=24 DOCLING_WORKERS=1 \
DOCLING_IMAGE=quay.io/docling-project/docling-serve:v1.40.0 ./deploy
```

## Security

- The function is publicly reachable; the API token (secret `interactive-docling-fn-auth`)
  is the only protection. Anyone with the token can start conversions (cost!) and read
  results by job id.
- **Workers fetch caller-supplied URLs from inside the VPC.** The worker only accepts
  `https` URLs whose host resolves to public addresses (also after redirects), which
  blocks access to private networks and the metadata service. Downloads are capped at
  100 MB (`MAX_DOWNLOAD_MB` on the fleet).
- The trusted profile can add tasks to **every** fleet in the project and read/write
  objects in the results bucket (not limited to `interactive-docling/`).

## Result retention

Results stay in the bucket. Add a COS lifecycle rule that expires the prefix
`interactive-docling/` (e.g. after 7 days), or delete old `jobs/<id>/` folders yourself.

## Cleanup

```bash
./clean            # asks before every step
./clean -y         # no questions
ICR_NAMESPACE=<ns> ./clean -y --images   # also delete all task image tags
```
