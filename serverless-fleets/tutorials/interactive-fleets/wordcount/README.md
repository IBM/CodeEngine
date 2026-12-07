# interactive-wordcount

An HTTP API in front of IBM Code Engine Fleets: you send a JSON object, a fleet task
processes it, and you get the result back in the same request if it finishes within the
function's time limit; otherwise you get a task id and fetch the result later.

The task does a trivial "enrichment" (word and character counts, reversed keys). Replace
`process()` in [`task-container/entrypoint.py`](task-container/entrypoint.py) with your
own workload. [`../docling`](../docling) uses the same structure to convert PDFs.

```mermaid
flowchart LR
    Caller -->|"POST /tasks<br/>GET /tasks/{task_id}"| Fn["Function<br/>function/__main__.py"]
    Fn -->|"add_tasks<br/>args = [JSON input]"| Task["Fleet task<br/>task-container/entrypoint.py"]
    Task -->|"COS mount:<br/>&lt;task_id&gt;.json"| COS[(COS bucket of<br/>fleet-output-store)]
    Fn -->|"read result"| COS
```

## Files

| File                                           | Purpose                                                       |
| ---------------------------------------------- | ------------------------------------------------------------- |
| [`deploy`](deploy)                             | Builds the task image, creates fleet, trusted profile, API token and function |
| [`clean`](clean)                               | Deletes everything `deploy` created                           |
| [`function/__main__.py`](function/__main__.py) | The function, deployed as inline code                         |
| [`task-container/`](task-container)            | Task image (distroless Python) with `process()`               |

## Deploy

Prerequisites:

- IBM Cloud CLI with the `code-engine` plugin, `jq`, `openssl`, `curl`
- The fleet sandbox from [`../../../init-fleet-sandbox`](../../../init-fleet-sandbox) (data stores
  `fleet-task-store` and `fleet-output-store`, subnet pool `fleet-subnetpool`, registry
  secret `ce-auto-icr-private-eu-de`)
- A selected project: `ibmcloud ce project select --name <project>`
- Permission to create IAM trusted profiles, or `SKIP_PROFILE=1` after an admin ran `deploy`

```bash
export ICR_NAMESPACE=<namespace>
./deploy
```

`deploy` keeps an existing fleet; after changing `process()`, run `./clean` and
`./deploy`. The trusted profile `interactive-wordcount-fn-access` gets **Writer** on the
project (`add_tasks`) and **Object Reader** on the bucket.

| Variable                              | Default                     | Description                                        |
| ------------------------------------- | --------------------------- | -------------------------------------------------- |
| `ICR_NAMESPACE`                       | **required**                | Container registry namespace                       |
| `ICR_REGISTRY`                        | `private.de.icr.io`         | Registry host                                      |
| `REGISTRY_SECRET`                     | `ce-auto-icr-private-eu-de` | Registry secret for build and fleet                |
| `NAME_PREFIX`                         | `interactive-wordcount`     | Prefix of all resource names                       |
| `COS_PREFIX`                          | `interactive-wordcount`     | Folder for results in the bucket                   |
| `COS_INSTANCE_NAME`                   | the only COS instance       | COS instance of the bucket (IAM policy)            |
| `FLEET_CPU` / `FLEET_MEMORY`          | `1` / `2G`                  | Per task                                           |
| `FLEET_MIN_SCALE` / `FLEET_MAX_SCALE` | `0` / `2`                   | Tasks in parallel; `0` costs nothing when idle     |
| `FLEET_SCALE_DOWN_DELAY`              | `300`                       | Idle seconds before workers are removed            |
| `FN_RUNTIME`                          | `python-3.15`               | Function runtime                                   |
| `MAX_EXECUTION_TIME`                  | `120`                       | Function time limit in seconds (Code Engine maximum) |
| `SKIP_PROFILE`                        | `0`                         | `1`: leave the trusted profile alone               |

## API

```bash
export FN_URL=$(ibmcloud ce fn get --name interactive-wordcount-fn --output json | jq -r .endpoint)
export API_TOKEN=$(ibmcloud ce secret get --name interactive-wordcount-fn-auth --decode --output json | jq -r .data.API_TOKEN)

curl -i -X POST "$FN_URL/tasks" -H "Authorization: Bearer $API_TOKEN" \
     -H 'Content-Type: application/json' -d '{"name": "Alice", "city": "Berlin"}'
curl "$FN_URL/tasks/<task_id>" -H "Authorization: Bearer $API_TOKEN"
```

| Request                 | Does                                                                     |
| ----------------------- | ------------------------------------------------------------------------ |
| `POST /tasks`           | Passes the JSON object (max. 64 KiB) to a new fleet task and waits for it |
| `GET /tasks/{task_id}`  | Looks once whether the result is there                                   |

Both answer the same, and responses about a task carry `Content-Location: /tasks/{task_id}`:

| Code | Body                                                                                        |
| ---- | ------------------------------------------------------------------------------------------- |
| 200  | The task's result: `{"task_id", "status": "completed", "result", "finished_at", "processing_node"}` |
| 202  | `{"task_id"}`: still running. An unknown task id looks the same, since nothing exists for it before the result |
| 400  | `{"error"}`: no or too large JSON object, invalid task id, or `process()` failed            |
| 401  | Missing or wrong API token                                                                  |
| 404  | Unknown path                                                                                |
| 405  | Wrong method                                                                                |
| 502  | IAM, Code Engine API or COS failed, or the function is misconfigured                        |

The server sets the wait: `POST` polls COS every 2 s until 15 s before the function's
time limit (105 s). After a pause (`FLEET_MIN_SCALE=0`) the fleet first boots a worker,
which takes minutes, so `POST` answers 202. Code Engine itself answers 413, 416, 299
and other codes for platform errors; the function uses none of them except 502.

Code Engine does not keep the order of the JSON fields, so `process()` must not depend
on it.

## How it works

1. `POST /tasks` adds one fleet task with index `<task_id>` and the input plus `task_id`
   as JSON in `argv[1]`.
2. The task runs `process()` and writes `<COS_PREFIX>/<task_id>.json` to the COS mount
   (via a temporary file and rename): `"status": "completed"` with `result`, or
   `"failed"` with `error`. If the task crashes, nothing is written and the request
   stays at 202; see `ibmcloud ce fleet task list --fleet-id <id>` and the fleet logs.
3. The function reads that file; a partly written file counts as still running.

## Testing

With `FN_URL` and `API_TOKEN` from [API](#api):

```bash
AUTH="Authorization: Bearer $API_TOKEN"

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"name": "Alice", "city": "Berlin"}'                 # 200 with word_count 2, or 202 on a cold fleet
curl -i "$FN_URL/tasks/<task_id>" -H "$AUTH"                  # repeat until 200

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -H 'Content-Type: application/json' -d '{}'   # 400
curl -i "$FN_URL/tasks" -H "Authorization: Bearer wrong"     # 401
```

The fleet and its tasks:

```bash
FLEET_ID=$(ibmcloud ce fleet list --output json | jq -r '.fleets[] | select(.name == "interactive-wordcount") | .id')
ibmcloud ce fleet get --id "$FLEET_ID"
ibmcloud ce fleet task list --fleet-id "$FLEET_ID"     # task states; the index is the task_id
ibmcloud ce fleet worker list --fleet-id "$FLEET_ID"   # workers; empty while the fleet is idle
```

## Security and retention

- The API token is the only protection of the public function; with it and a task id,
  anyone can read that result.
- The trusted profile may add tasks to every fleet of the project and read the bucket.
- Results stay in the bucket. Add a COS lifecycle rule for the prefix
  `interactive-wordcount/` or delete them yourself.

## Cleanup

```bash
./clean                                  # asks before every step
./clean -y                               # no questions
ICR_NAMESPACE=<ns> ./clean -y --images   # also delete the task images
```
