# interactive-docling

Converts PDFs to Markdown or JSON with [Docling](https://docling-project.github.io/docling/)
behind an HTTP API on IBM Code Engine Fleets. Each task runs the `docling` CLI of the
official `docling-serve-cpu` image on one PDF.

```mermaid
flowchart LR
    Caller -->|"POST /tasks<br/>GET /tasks/{task_id}"| Fn["Function<br/>function/__main__.py"]
    Fn -->|"write input/,<br/>read output/"| COS[(COS bucket of<br/>fleet-output-store)]
    Fn -->|"add_tasks"| Task["Fleet task<br/>docling CLI"]
    Task <-->|"mounted at /data"| COS
```

## Deployment

Prerequisites:

- IBM Cloud CLI with the `code-engine` plugin, `jq`, `openssl`, `curl`
- The fleet sandbox from [`../../../init-fleet-sandbox`](../../../init-fleet-sandbox)
- A selected project: `ibmcloud ce project select --name <project>`

```bash
./deploy
```

`deploy` creates the fleet, a trusted profile (**Writer** on the project, **Content
Reader** + **Object Writer** on the bucket), an API token and the function. It keeps an
existing fleet.

| Variable                              | Default                                             | Description                                    |
| ------------------------------------- | --------------------------------------------------- | ---------------------------------------------- |
| `NAME_PREFIX`                         | `interactive-docling`                               | Prefix of all resource names                   |
| `COS_PREFIX`                          | `interactive-docling`                               | Folder in the bucket                           |
| `COS_INSTANCE_NAME`                   | the only COS instance                               | COS instance of the bucket                     |
| `DOCLING_IMAGE`                       | `quay.io/docling-project/docling-serve-cpu:v1.40.0` | Fleet image                                    |
| `FLEET_WORKER_PROFILE`                | `mx3d-24x240`                                       | Worker profile                                 |
| `FLEET_CPU` / `FLEET_MEMORY`          | `12` / `120G`                                       | Per task; 2 tasks per worker                   |
| `FLEET_GPU`                           |                                                     | e.g. `l40s`; replaces profile, CPU and memory  |
| `FLEET_MIN_SCALE` / `FLEET_MAX_SCALE` | `0` / `4`                                           | Tasks in parallel; `0` costs nothing when idle |
| `FLEET_SCALE_DOWN_DELAY`              | `300`                                               | Idle seconds before workers are removed        |

With a GPU, use the CUDA image:

```bash
FLEET_GPU=l40s DOCLING_IMAGE=quay.io/docling-project/docling-serve:v1.40.0 ./deploy
```

## API

Run in this folder:

```bash
FN_URL=$(ibmcloud ce fn get --name interactive-docling-fn --output json | jq -r .endpoint)
API_TOKEN=$(ibmcloud ce secret get --name interactive-docling-fn-auth --decode --output json | jq -r .data.API_TOKEN)
AUTH="Authorization: Bearer $API_TOKEN"
PDF=../../../data/input/docling/pdfs/2206.01062.pdf

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -F file=@$PDF      # 200 with the Markdown, or 202 {"task_id"}
curl -i "$FN_URL/tasks/<task_id>" -H "$AUTH"                    # waits again; repeat on 202
```

| Request                                  | Does                                                                                  |
| ---------------------------------------- | ------------------------------------------------------------------------------------- |
| `POST /tasks[?format=md\|json]`          | Takes the PDF from the multipart field `file`, starts the conversion and waits for it |
| `GET /tasks/{task_id}[?format=md\|json]` | Waits for the result of a running task                                                |

`?format=json` returns the DoclingDocument instead of the Markdown, e.g.
`curl "$FN_URL/tasks/<task_id>?format=json" -H "$AUTH"`.

Both answer the same, and responses about a task carry `Content-Location: /tasks/{task_id}`:

| Code | Body                                                                                                    |
| ---- | ------------------------------------------------------------------------------------------------------- |
| 200  | Markdown or [DoclingDocument](https://docling-project.github.io/docling/concepts/docling_document/) JSON |
| 202  | `{"task_id"}`: still converting                                                                         |
| 400  | `{"error"}`: invalid request, or the conversion failed (with the end of the docling log)                |
| 401  | Missing or wrong API token                                                                              |
| 404  | Unknown task or path                                                                                    |
| 405  | Wrong method                                                                                            |
| 502  | IAM, Code Engine API or COS failed                                                                      |

`POST` and `GET` poll COS every 2 s until 15 s before the function's time limit of
120 s, then answer 202. If the fleet was idle for longer than `FLEET_SCALE_DOWN_DELAY`,
it has no worker left: the first request starts one and pulls the 2.3 GB image, which
takes a moment. 

Note: PDFs and results can be at most 5 MB.

## How it works

```
<bucket>/interactive-docling/          = /data in the task
├── input/<task_id>/<name>.pdf         ← function
└── output/<task_id>/
    ├── output.md, output.json         ← docling
    ├── docling.log                    ← docling
    └── status                         ← task, last: completed | failed
```

1. `POST /tasks` writes the PDF to `input/<task_id>/` and adds one fleet task with index
   `<task_id>`. The task runs `TASK_SCRIPT` from the function: `docling` converts the PDF
   into `output/<task_id>/`, then `status` says whether `output.md` was written.
2. `status` means finished. Without it, `input/<task_id>/` tells a running task (202)
   from an unknown one (404).

The fleet also works without the function: put a PDF into the bucket and add a task that
runs `docling` on it 

```bash
FLEET_ID=$(ibmcloud ce fleet list --output json | jq -r '.fleets[] | select(.name == "interactive-docling") | .id')
PDS=$(ibmcloud ce pds get --name fleet-output-store --output json)
COS_URL="https://s3.$(jq -r .data.bucket_location <<<"$PDS").cloud-object-storage.appdomain.cloud/$(jq -r .data.bucket_name <<<"$PDS")"
IAM_TOKEN=$(ibmcloud iam oauth-tokens --output json | jq -r .iam_token)
TASK_ID=$(uuidgen | tr A-Z a-z)

NAME=$(basename "$PDF" .pdf)

curl -X PUT "$COS_URL/interactive-docling/input/$TASK_ID/$NAME.pdf" -H "Authorization: $IAM_TOKEN" --data-binary @$PDF
jq -cn --arg id "$TASK_ID" --arg name "$NAME" \
   '{idx: $id, cmds: ["docling"], args: ["--to", "md", "--output", "/data/output/\($id)", "/data/input/\($id)/\($name).pdf"]}' > task.jsonl
ibmcloud ce fleet task create --fleet-id "$FLEET_ID" --tasks-from-local-file task.jsonl

ibmcloud ce fleet task list --fleet-id "$FLEET_ID"     # task states; the index is the task_id
ibmcloud ce fleet worker list --fleet-id "$FLEET_ID"   # workers; empty while the fleet is idle
curl "$COS_URL/interactive-docling/output/$TASK_ID/$NAME.md" -H "Authorization: $IAM_TOKEN"   # once the task completed
```

## Security and retention

- The API token is the only protection of the public function.
- The trusted profile may add tasks to every fleet of the project and read and write the
  whole bucket.
- Inputs and results stay in the bucket; add a COS lifecycle rule for
  `interactive-docling/` or delete them yourself.

## Cleanup

`clean` deletes everything `deploy` created (function, API token secret, fleet and trusted profile); the bucket content stays.

```bash
./clean      # asks before every step
./clean -y   # no questions
```
