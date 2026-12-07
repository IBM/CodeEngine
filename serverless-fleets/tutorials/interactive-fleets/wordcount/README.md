# interactive-wordcount

A simple example of an HTTP API on IBM Code Engine Fleets: a fleet task counts the words
and characters of a JSON object.

```mermaid
flowchart LR
    Caller -->|"POST /tasks<br/>GET /tasks/{task_id}"| Fn["Function<br/>function/__main__.py"]
    Fn -->|"add_tasks<br/>args = [JSON input]"| Task["Fleet task<br/>task-container/entrypoint.py"]
    Task -->|"COS mount:<br/>&lt;task_id&gt;.json"| COS[(COS bucket of<br/>fleet-output-store)]
    Fn -->|"read result"| COS
```

## Deployment

Prerequisites:

- IBM Cloud CLI with the `code-engine` plugin, `jq`, `openssl`, `curl`
- The fleet sandbox from [`../../../init-fleet-sandbox`](../../../init-fleet-sandbox)
- A selected project: `ibmcloud ce project select --name <project>`

```bash
export ICR_NAMESPACE=<namespace>
./deploy
```

`deploy` builds the task image and creates the fleet, a trusted profile (**Writer** on
the project, **Object Reader** on the bucket), an API token and the function. It keeps an
existing fleet.

| Variable                              | Default                     | Description                                    |
| ------------------------------------- | --------------------------- | ---------------------------------------------- |
| `ICR_NAMESPACE`                       | **required**                | Container registry namespace                   |
| `ICR_REGISTRY`                        | `private.de.icr.io`         | Registry host                                  |
| `REGISTRY_SECRET`                     | `ce-auto-icr-private-eu-de` | Registry secret for build and fleet            |
| `NAME_PREFIX`                         | `interactive-wordcount`     | Prefix of all resource names                   |
| `COS_PREFIX`                          | `interactive-wordcount`     | Folder for results in the bucket               |
| `COS_INSTANCE_NAME`                   | the only COS instance       | COS instance of the bucket                     |
| `FLEET_CPU` / `FLEET_MEMORY`          | `1` / `2G`                  | Per task                                       |
| `FLEET_MIN_SCALE` / `FLEET_MAX_SCALE` | `0` / `2`                   | Tasks in parallel; `0` costs nothing when idle |
| `FLEET_SCALE_DOWN_DELAY`              | `300`                       | Idle seconds before workers are removed        |

## API

```bash
FN_URL=$(ibmcloud ce fn get --name interactive-wordcount-fn --output json | jq -r .endpoint)
API_TOKEN=$(ibmcloud ce secret get --name interactive-wordcount-fn-auth --decode --output json | jq -r .data.API_TOKEN)
AUTH="Authorization: Bearer $API_TOKEN"

curl -i -X POST "$FN_URL/tasks" -H "$AUTH" -H 'Content-Type: application/json' \
     -d '{"name": "Alice", "city": "Berlin"}'                # 200 with word_count 2, or 202 {"task_id"}
curl -i "$FN_URL/tasks/<task_id>" -H "$AUTH"                 # waits again; repeat on 202
```

| Request                | Does                                                                      |
| ---------------------- | ------------------------------------------------------------------------- |
| `POST /tasks`          | Passes the JSON object (max. 64 KiB) to a new fleet task and waits for it |
| `GET /tasks/{task_id}` | Waits for the result of a running task                                    |

Both answer the same, and responses about a task carry `Content-Location: /tasks/{task_id}`:

| Code | Body                                                                             |
| ---- | -------------------------------------------------------------------------------- |
| 200  | `{"task_id", "status": "completed", "result", "finished_at", "processing_node"}` |
| 202  | `{"task_id"}`: still running, or an unknown task id                              |
| 400  | `{"error"}`: invalid request, or the task failed                                 |
| 401  | Missing or wrong API token                                                       |
| 404  | Unknown path                                                                     |
| 405  | Wrong method                                                                     |
| 502  | IAM, Code Engine API or COS failed                                               |

`POST` and `GET` poll COS every 2 s until 15 s before the function's time limit of
120 s, then answer 202. If the fleet was idle for longer than `FLEET_SCALE_DOWN_DELAY`,
it has no worker left: the first request starts one, which takes a few minutes.

## How it works

1. `POST /tasks` adds one fleet task with index `<task_id>` and the input plus `task_id`
   as JSON in `argv[1]`.
2. The task counts the words and writes `<COS_PREFIX>/<task_id>.json` to the COS mount:
   `"status": "completed"` with `result`, or `"failed"` with `error`. If the task
   crashes, nothing is written and the request stays at 202.
3. The function reads that file; a partly written file counts as still running.

The fleet also works without the function: add a task directly, and the task writes its
result to the bucket as usual:

```bash
FLEET_ID=$(ibmcloud ce fleet list --output json | jq -r '.fleets[] | select(.name == "interactive-wordcount") | .id')
TASK_ID=$(uuidgen | tr A-Z a-z)

jq -cn --arg id "$TASK_ID" '{idx: $id, args: [{name: "Carol", city: "Munich", task_id: $id} | tojson]}' > task.jsonl
ibmcloud ce fleet task create --fleet-id "$FLEET_ID" --tasks-from-local-file task.jsonl

ibmcloud ce fleet task list --fleet-id "$FLEET_ID"     # task states; the index is the task_id
ibmcloud ce fleet worker list --fleet-id "$FLEET_ID"   # workers; empty while the fleet is idle
curl "$FN_URL/tasks/$TASK_ID" -H "$AUTH"                # the result, read by the function like any other
```

## Security and retention

- The API token is the only protection of the public function.
- The trusted profile may add tasks to every fleet of the project and read the bucket.
- Results stay in the bucket; add a COS lifecycle rule for `interactive-wordcount/` or
  delete them yourself.

## Cleanup

`clean` deletes everything `deploy` created (function, API token secret, fleet, buildruns and trusted profile); the bucket content stays.

```bash
./clean                                  # asks before every step
./clean -y                               # no questions
ICR_NAMESPACE=<ns> ./clean -y --images   # also delete the task images
```
