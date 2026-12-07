# interactive-docling

An HTTP API that converts one PDF at a time with [Docling](https://docling-project.github.io/docling/)
on IBM Code Engine Fleets. You upload a PDF and get the Markdown (or the DoclingDocument
JSON) back in the same request if the conversion finishes within the function's time
limit; otherwise you get a task id and fetch the result later.

```mermaid
flowchart LR
    Caller -->|"POST /tasks<br/>GET /tasks/{task_id}"| Fn["Function<br/>function/__main__.py"]
    Fn -->|"write input.pdf,<br/>read results"| COS[(COS bucket of<br/>fleet-output-store)]
    Fn -->|"add_tasks"| Task["Fleet task<br/>docling CLI"]
    Task <-->|"mounted at /tasks"| COS
```

Like the [Docling tutorial](../../docling), the fleet runs the official
`docling-serve-cpu` image, and every task calls the `docling` CLI for one PDF. The
function is a single Python file without dependencies.

## Files

| File                                           | Purpose                                                |
| ---------------------------------------------- | ------------------------------------------------------ |
| [`deploy`](deploy)                             | Creates fleet, trusted profile, API token and function |
| [`clean`](clean)                               | Deletes everything `deploy` created                    |
| [`function/__main__.py`](function/__main__.py) | The function, deployed as inline code                  |

## Deploy

Prerequisites:

- IBM Cloud CLI with the `code-engine` plugin, `jq`, `openssl`, `curl`
- The fleet sandbox from [`../../../init-fleet-sandbox`](../../../init-fleet-sandbox) (data stores
  `fleet-task-store` and `fleet-output-store`, subnet pool `fleet-subnetpool`)
- A selected project: `ibmcloud ce project select --name <project>`
- Permission to create IAM trusted profiles, or `SKIP_PROFILE=1` after an admin ran `deploy`

```bash
./deploy
```

`deploy` keeps an existing fleet; `./clean` removes it. The trusted profile
`interactive-docling-fn-access` gets **Writer** on the project (`add_tasks`) and
**Content Reader** + **Object Writer** on the bucket.

| Variable                              | Default                                             | Description                                          |
| ------------------------------------- | --------------------------------------------------- | ---------------------------------------------------- |
| `NAME_PREFIX`                         | `interactive-docling`                               | Prefix of all resource names                         |
| `COS_PREFIX`                          | `interactive-docling`                               | Folder in the bucket                                 |
| `COS_INSTANCE_NAME`                   | the only COS instance                               | COS instance of the bucket (IAM policy)              |
| `DOCLING_IMAGE`                       | `quay.io/docling-project/docling-serve-cpu:v1.40.0` | Fleet image                                          |
| `FLEET_WORKER_PROFILE`                | `mx3d-24x240`                                       | Worker profile (24 vCPU, 240 GB)                     |
| `FLEET_CPU` / `FLEET_MEMORY`          | `12` / `120G`                                       | Per task; 2 tasks per worker                         |
| `FLEET_GPU`                           |                                                     | e.g. `l40s`; replaces profile, CPU and memory        |
| `FLEET_MIN_SCALE` / `FLEET_MAX_SCALE` | `0` / `4`                                           | Tasks in parallel; `0` costs nothing when idle       |
| `FLEET_SCALE_DOWN_DELAY`              | `300`                                               | Idle seconds before workers are removed              |
| `FN_RUNTIME`                          | `python-3.15`                                       | Function runtime                                     |
| `MAX_EXECUTION_TIME`                  | `120`                                               | Function time limit in seconds (Code Engine maximum) |
| `SKIP_PROFILE`                        | `0`                                                 | `1`: leave the trusted profile alone                 |

With a GPU, use the CUDA image:

```bash
FLEET_GPU=l40s DOCLING_IMAGE=quay.io/docling-project/docling-serve:v1.40.0 ./deploy
```

## API

```bash
export FN_URL=$(ibmcloud ce fn get --name interactive-docling-fn --output json | jq -r .endpoint)
export API_TOKEN=$(ibmcloud ce secret get --name interactive-docling-fn-auth --decode --output json | jq -r .data.API_TOKEN)

curl -i -X POST "$FN_URL/tasks" -H "Authorization: Bearer $API_TOKEN" -F file=@document.pdf
curl "$FN_URL/tasks/<task_id>?format=json" -H "Authorization: Bearer $API_TOKEN"
```

| Request                                  | Does                                                                    |
| ---------------------------------------- | ----------------------------------------------------------------------- |
| `POST /tasks[?format=md\|json]`          | Takes the PDF from the multipart field `file`, starts the conversion and waits for it |
| `GET /tasks/{task_id}[?format=md\|json]` | Waits for the result of a running task                                  |

Both answer the same, and responses about a task carry `Content-Location: /tasks/{task_id}`:

| Code | Body                                                                                       |
| ---- | ------------------------------------------------------------------------------------------ |
| 200  | Markdown (default) or [DoclingDocument](https://docling-project.github.io/docling/concepts/docling_document/) JSON |
| 202  | `{"task_id"}`: still converting                                                            |
| 400  | `{"error"}`: no multipart body, no field `file`, no PDF, invalid `format` or task id, or the conversion failed (with the end of the docling log) |
| 401  | Missing or wrong API token                                                                 |
| 404  | Unknown task or path                                                                       |
| 405  | Wrong method                                                                               |
| 502  | IAM, Code Engine API or COS failed, or the function is misconfigured                       |

The server sets the wait: `POST` and `GET` poll COS every 2 s until 15 s before the
function's time limit (105 s), then answer 202. With a warm fleet a short PDF comes back
with 200. After a pause (`FLEET_MIN_SCALE=0`) the fleet first boots a worker and pulls
the 2.3 GB image, which takes minutes, so it takes a few `GET`s.

Code Engine itself answers 413 (request over 5 MB), 416 (response over 5 MB, e.g.
`format=json` of a long document), 299 (time limit) and other codes for platform errors;
the function uses none of them except 502.

> The [Code Engine documentation](https://cloud.ibm.com/docs/codeengine?topic=codeengine-fun-work)
> lists `multipart/form-data` as not supported for functions. The function reads the body
> from `__ce_body` (base64 decoded) and the boundary from the `Content-Type` header.

## How it works

```
<bucket>/interactive-docling/tasks/<task_id>/     = /tasks/<task_id>/ in the task
├── input.pdf      ← function
├── input.md       ← docling
├── input.json     ← docling
├── docling.log    ← docling
└── status         ← task, last: completed | failed
```

1. `POST /tasks` writes `input.pdf` and adds one fleet task with index `<task_id>`. The
   task runs `sh -c` with the script `TASK_SCRIPT` in the function: `docling` converts
   `input.pdf`, then `status` says whether `input.md` was written.
2. `status` means finished. Without it, `input.pdf` tells a running task (202) from an
   unknown one (404).

If tasks stay pending, check `ibmcloud ce fleet worker list --fleet-id <id>`.

## Testing

With `FN_URL` and `API_TOKEN` from [API](#api), in this folder:

```bash
PDF=../../../data/input/docling/pdfs/2206.01062.pdf
AUTH="Authorization: Bearer $API_TOKEN"

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -F file=@$PDF       # 200 Markdown, or 202 on a cold fleet
curl -i "$FN_URL/tasks/<task_id>" -H "$AUTH"                     # waits; repeat on 202
curl -s "$FN_URL/tasks/<task_id>?format=json" -H "$AUTH" | jq .schema_name   # "DoclingDocument"

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -F file=@README.md  # 400: no PDF
curl -i "$FN_URL/tasks/00000000-0000-4000-8000-000000000000" -H "$AUTH"   # 404
curl -i "$FN_URL/tasks" -H "Authorization: Bearer wrong"        # 401
```

The fleet and its tasks:

```bash
FLEET_ID=$(ibmcloud ce fleet list --output json | jq -r '.fleets[] | select(.name == "interactive-docling") | .id')
ibmcloud ce fleet get --id "$FLEET_ID"
ibmcloud ce fleet task list --fleet-id "$FLEET_ID"     # task states; the index is the task_id
ibmcloud ce fleet worker list --fleet-id "$FLEET_ID"   # workers; empty while the fleet is idle
```

## Security and retention

- The API token is the only protection of the public function; with it and a task id,
  anyone can read that result.
- The trusted profile may add tasks to every fleet of the project and read and write the
  whole bucket.
- Inputs and results stay in the bucket. Add a COS lifecycle rule for the prefix
  `interactive-docling/` or delete them yourself.

## Cleanup

```bash
./clean      # asks before every step
./clean -y   # no questions
```
