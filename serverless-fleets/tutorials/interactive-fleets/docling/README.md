# interactive-docling

An HTTP API that converts documents with [Docling](https://docling-project.github.io/docling/)
on IBM Code Engine Fleets. You send PDF URLs and/or PDFs uploaded to COS, the fleet
converts them in parallel to Markdown and to DoclingDocument JSON, and you fetch the
results by batch id. Every API batch is a fleet batch of the same name; the task index
is the document number.

## Architecture

```mermaid
flowchart LR
    Caller -->|"./upload (rclone)"| COS
    Caller -->|"POST /batches<br/>GET /batches/{id}<br/>GET /batches/{id}/documents/{n}"| Fn["Function<br/>function/__main__.py"]
    Fn -->|"write manifest,<br/>read results"| COS
    Fn -->|"add_tasks: fleet batch {id},<br/>one task per document"| Task
    subgraph Worker["Fleet worker (mx3d-24x240)"]
        Serve["docling-serve :5001<br/>started once by the prehook"]
        Task["Task containers<br/>task-container/entrypoint.py"]
        Task -->|"POST /v1/convert/source"| Serve
    end
    Task -->|"download"| Web((PDF URLs))
    Task <-->|"COS mount: read uploads,<br/>write results"| COS[(COS bucket of<br/>fleet-output-store)]
```

Docling needs a 2.3 GB image with PyTorch and its models. A **worker prehook**
([`prehook.sh`](prehook.sh)) therefore starts the official `docling-serve` image once per
worker with `podman` and waits until the models are loaded. The tasks are ~20 MB
distroless Python containers: they fetch the document, send it to
`http://host.containers.internal:5001` and write the results to the COS mount. All tasks on
a worker share the loaded models; only the first one on a new worker waits a few minutes
for the prehook.

`deploy` passes the prehook as `__CE_INTERNAL_HOOK_AFTER_STARTUP` (plus `…_RETRY_LIMIT` and
`…_MAX_EXECUTION_TIME`). If tasks stay pending, check `ibmcloud ce fleet worker list
--fleet-id <id>`: the prehook is usually still pulling the image or loading the models.

## Files

| File                                           | Purpose                                                                            |
| ---------------------------------------------- | ---------------------------------------------------------------------------------- |
| [`deploy`](deploy)                             | Builds the task image, creates fleet, trusted profile, API token and function       |
| [`upload`](upload)                             | Copies local files with rclone to `uploads/` and prints the `documents_cos` body   |
| [`test`](test)                                 | End-to-end check through the function                                               |
| [`test-fleet`](test-fleet)                     | End-to-end check of the fleet alone                                                 |
| [`clean`](clean)                               | Deletes everything `deploy` created                                                 |
| [`lib.sh`](lib.sh)                             | Shared names and helpers; prints every `ibmcloud` call                              |
| [`function/__main__.py`](function/__main__.py) | The function (Python standard library only), deployed as inline code               |
| [`prehook.sh`](prehook.sh)                     | Worker prehook that starts docling-serve                                            |
| [`task-container/`](task-container)            | Task image with [`entrypoint.py`](task-container/entrypoint.py)                     |
| [`tests/`](tests)                              | Unit tests for function and task; no cloud, no Docling needed                       |

## Prerequisites

- IBM Cloud CLI with the `code-engine` plugin, `jq`, `openssl`, `curl`, `rclone`
- The fleet sandbox from [`../../../init-fleet-sandbox`](../../../init-fleet-sandbox): persistent
  data stores `fleet-task-store` and `fleet-output-store`, subnet pool `fleet-subnetpool`
  with a public gateway, registry secret `ce-auto-icr-private-eu-de` and the rclone config
  `.rclone_<resource-group>.conf`
- Worker profile `mx3d-24x240` in your region (or set `FLEET_WORKER_PROFILE`)
- A selected project: `ibmcloud ce project select --name <project>`
- Permission to create IAM trusted profiles and policies (or an admin runs `deploy` once,
  then use `SKIP_PROFILE=1`)

## Deploy

```bash
export ICR_NAMESPACE=<namespace>
./deploy
./test
```

The fleet is named after a hash of task image, `prehook.sh` and Docling settings. `deploy`
reuses it while these are unchanged; otherwise it creates a new fleet, points the function
to it and deletes the old one. The function is a single file and needs no build: `deploy`
passes it as inline code.

The trusted profile `interactive-docling-fn-access` gets **Writer** on the project
(`add_tasks`) and **Content Reader** + **Object Writer** on the bucket.

### Deploy options

| Variable                                  | Default                                             | Description                                                         |
| ----------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------------- |
| `ICR_NAMESPACE`                           | **required**                                        | Container registry namespace                                        |
| `ICR_REGISTRY`                            | `private.de.icr.io`                                 | Registry host                                                       |
| `REGISTRY_SECRET`                         | `ce-auto-icr-private-eu-de`                         | Registry secret for build and fleet                                 |
| `NAME_PREFIX`                             | `interactive-docling`                               | Prefix of fleet and buildrun names                                  |
| `FN_NAME`                                 | `interactive-docling-fn`                            | Function name                                                       |
| `FN_RUNTIME`                              | `python-3.15`                                       | Function runtime (`ibmcloud ce fn runtimes --all`)                  |
| `TRUSTED_PROFILE_NAME`                    | `interactive-docling-fn-access`                     | IAM trusted profile                                                 |
| `OUTPUT_STORE`                            | `fleet-output-store`                                | PDS of the bucket; mounted into the tasks                           |
| `TASKS_STATE_STORE`                       | `fleet-task-store`                                  | PDS for the fleet task state                                        |
| `SUBNETPOOL`                              | `fleet-subnetpool`                                  | Subnet pool of the workers                                          |
| `COS_PREFIX`                              | `interactive-docling`                               | Folder in the bucket                                                |
| `COS_BUCKET`, `COS_ENDPOINT`              | from `OUTPUT_STORE`                                 | Bucket and endpoint                                                 |
| `COS_INSTANCE_NAME` / `COS_INSTANCE_GUID` | the only COS instance                               | COS instance of the bucket (for the IAM policy)                     |
| `FLEET_WORKER_PROFILE`                    | `mx3d-24x240`                                       | Worker profile (24 vCPU, 240 GB)                                    |
| `FLEET_CPU` / `FLEET_MEMORY`              | `12` / `4G`                                         | Slot per task; 24 / 12 = 2 tasks per worker                         |
| `FLEET_MAX_SCALE`                         | `4`                                                 | Max documents converted in parallel                                 |
| `FLEET_MIN_SCALE`                         | `0`                                                 | Warm task slots; `0` costs nothing when idle, but cold starts take minutes |
| `FLEET_SCALE_DOWN_DELAY`                  | `300`                                               | Idle seconds before scale-down                                      |
| `FLEET_RETRYLIMIT`                        | `2`                                                 | Retries of crashed tasks                                            |
| `DOCLING_IMAGE`                           | `quay.io/docling-project/docling-serve-cpu:v1.40.0` | Image the prehook starts ([GPU](#gpu))                              |
| `DOCLING_WORKERS`                         | `2`                                                 | Parallel conversions per worker; equal to tasks per worker          |
| `DOCLING_THREADS`                         | `FLEET_CPU`                                         | Threads per conversion                                              |
| `DOCLING_MAX_SYNC_WAIT`                   | `3600`                                              | Max seconds per document                                            |
| `MAX_EXECUTION_TIME`                      | `120`                                               | Function time limit (s)                                             |
| `MAX_DOCUMENTS`                           | `100`                                               | Max documents per batch; at most 330 (one COS listing page)         |
| `SKIP_PROFILE`                            | `0`                                                 | `1`: leave the trusted profile alone                                |
| `KEEP_OLD_FLEETS`                         | `0`                                                 | `1`: keep fleets of earlier deployments                             |

## API

Every request needs `Authorization: Bearer <API_TOKEN>`:

```bash
export FN_URL=$(ibmcloud ce fn get --name interactive-docling-fn --output json | jq -r .endpoint)
export API_TOKEN=$(ibmcloud ce secret get --name interactive-docling-fn-auth --decode --output json | jq -r .data.API_TOKEN)

BATCH=$(curl -s -X POST "$FN_URL/batches" -H "Authorization: Bearer $API_TOKEN" \
          -H 'Content-Type: application/json' \
          -d '{"documents_url": ["https://arxiv.org/pdf/2206.01062"]}' | jq -r .batch_id)

curl -s "$FN_URL/batches/$BATCH" -H "Authorization: Bearer $API_TOKEN" | jq .   # until status != running
curl -s "$FN_URL/batches/$BATCH/documents/0" -H "Authorization: Bearer $API_TOKEN" > doc0.md
```

### Local files: `./upload`

Local files do not go through the API. `./upload` copies them with rclone to
`<COS_PREFIX>/uploads/` in the bucket and prints the request body:

```bash
./upload --folder reports a.pdf b.pdf
# {"documents_cos":["reports/a.pdf","reports/b.pdf"]}

./upload ../../../data/input/docling/pdfs \
  | curl -s -X POST "$FN_URL/batches" -H "Authorization: Bearer $API_TOKEN" \
         -H 'Content-Type: application/json' -d @- | jq .
```

A directory uploads its files (not recursively). The key is `[<folder>/]<file name>`; an
existing object with that key is overwritten.

### `POST /batches`

| Field           | Content                                                                                       |
| --------------- | --------------------------------------------------------------------------------------------- |
| `documents_url` | https URLs (max 2048 characters). The task downloads each one (max 100 MB).                   |
| `documents_cos` | Keys below `<COS_PREFIX>/uploads/`, e.g. from `./upload`. A missing object fails the document. |

At least one and at most `MAX_DOCUMENTS` documents. They are numbered `documents_url` first,
then `documents_cos`.

**202** `{"batch_id": "b-7f3a91c2…", "status": "running", "documents": 3}`

### `GET /batches/{batch_id}`

**200**

```json
{
  "batch_id": "b-7f3a91c2…",
  "status": "completed_with_errors",
  "created_at": "2026-12-03T10:15:02.123456+00:00",
  "total": 3, "completed": 2, "failed": 1, "pending": 0,
  "documents": [
    { "doc": 0, "url": "https://arxiv.org/pdf/2206.01062", "status": "completed",
      "result_url": "/batches/b-7f3a91c2…/documents/0" },
    { "doc": 1, "url": "https://example.com/missing.pdf", "status": "failed",
      "error": "HTTPError: HTTP Error 404: Not Found" },
    { "doc": 2, "cos": "reports/a.pdf", "status": "completed",
      "result_url": "/batches/b-7f3a91c2…/documents/2" }
  ]
}
```

Batch status: `running`, `completed` or `completed_with_errors`. Document status: `pending`,
`completed` or `failed`.

### `GET /batches/{batch_id}/documents/{n}[?format=md|json]`

- **200**: Markdown, or with `format=json` the
  [DoclingDocument](https://docling-project.github.io/docling/concepts/docling_document/): the
  full structure with element types, hierarchy, table cells and page positions, e.g. for
  RAG chunking with source references. Typically 5–20× larger than the Markdown.
- **404**: `{"status": "pending"}`, or unknown batch or document
- **422**: `{"status": "failed", "error": "…"}`

### Errors

`{"status": "error", "error": "<message>"}` with:

| Code | Meaning                                                                             |
| ---- | ----------------------------------------------------------------------------------- |
| 400  | Invalid body, document list, upload key, batch id or `format`                       |
| 401  | Missing or wrong API token                                                          |
| 404  | Unknown path, batch or document                                                     |
| 405  | Wrong method                                                                        |
| 413  | More than `MAX_DOCUMENTS` documents                                                 |
| 500  | Function misconfigured                                                              |
| 502  | IAM, Code Engine API or COS failed, e.g. a missing IAM policy                       |

If `add_tasks` fails after the manifest was written, the batch stays `running`. If a task
crashes (OOM, image pull error), its document stays `pending`; see
`ibmcloud ce fleet task list --fleet-id <id>` and the fleet logs.

## Bucket layout

```
<bucket>/interactive-docling/
├── uploads/                 ← ./upload
│   └── reports/a.pdf
└── batches/
    └── b-7f3a91c2…/
        ├── manifest.json    ← function: {"batch_id", "created_at", "documents": [{"url"} | {"cos"}]}
        ├── 0/
        │   ├── document.md
        │   ├── document.json
        │   └── status.json  ← written last: {"status": "completed", "pages", "bytes", "duration_s", …}
        ├── 1/
        │   └── status.json  ← {"status": "failed", "error": "…"}
        └── 2/               ← empty: pending
```

## Function and task

1. `POST /batches` writes `manifest.json` and adds all tasks with one
   `add_tasks` call:
   `{"batch_name": "<batch_id>", "tasks_specification": {"json": [{"idx": "<n>", "args": ["<task JSON>"]}, …]}}`.
   The task JSON is `{"batch_id", "doc": n, "url" | "cos"}`.
2. The task downloads `url` or opens `cos` on the mount, converts it and writes
   `document.md`, `document.json` and then `status.json`. A document error, including a
   missing upload, only produces `status.json` with `"status": "failed"` and exit code 0.
   If docling-serve is not reachable or the task crashes, the fleet retries it
   (`FLEET_RETRYLIMIT`).
3. `GET /batches/{id}` lists the batch folder: `status.json` means finished, `document.md`
   means completed.

## Testing

```bash
python3 -m unittest discover -s tests   # unit tests
./test                                  # through the function, incl. ./upload
SKIP_UPLOAD=1 ./test                    # without ./upload
./test-fleet                            # fleet only
```

`./test` and `./test-fleet` convert the DocLayNet paper (`https://arxiv.org/pdf/2206.01062`)
and wait up to 15 minutes (`RESULT_TIMEOUT`) for a cold fleet. If `./test` fails and
`./test-fleet` passes, look at the function (trusted profile, token, environment).

## GPU

Only docling-serve needs the GPU. Use a GPU profile and the CUDA image; the prehook passes
the GPU into the container:

```bash
FLEET_WORKER_PROFILE=gx3-24x120x1l40s FLEET_CPU=24 DOCLING_WORKERS=1 \
DOCLING_IMAGE=quay.io/docling-project/docling-serve:v1.40.0 ./deploy
```

## Security

- The function is public; the API token is the only protection. Whoever has it can start
  conversions and read results.
- `documents_cos` can reference every object below `uploads/`, including other callers'
  uploads. Keys that leave `uploads/` are rejected.
- Tasks download URLs from inside the VPC. Only https URLs resolving to public addresses
  are allowed (also after redirects), max 100 MB (`MAX_DOWNLOAD_MB`).
- The trusted profile may add tasks to every fleet of the project and read and write the
  whole bucket.

## Retention

Uploads and results stay in the bucket. Add a COS lifecycle rule for the prefix
`interactive-docling/` (e.g. 7 days) or delete them yourself.

## Cleanup

```bash
./clean                                  # asks before every step
./clean -y                               # no questions
ICR_NAMESPACE=<ns> ./clean -y --images   # also delete the task images
```
