# Webhooks for a private Code Engine project

This sample shows how a network-isolated (private, CBR-restricted) Code Engine project can receive webhooks from the public internet. A sender such as GitHub cannot call a private project directly. Instead, a small public project verifies and stores each delivery, and the private project picks it up from there. GitHub is used as the example sender, but the pattern works for any webhook.

```
sender ──HTTPS──▶ receiver (public project) ──write──▶ COS bucket ──event──▶ consumer (private project, CBR)
```

* **receiver** (public project): a Code Engine function that verifies the HMAC signature and writes the delivery as an object to a Cloud Object Storage (COS) bucket. It only has write access to that bucket, and its project allows no outbound traffic except to IBM Cloud services over their private endpoints.
* **consumer** (private project): triggered by a COS event subscription for every new object, reads it and processes it (the sample logs a summary). It only has read access to that bucket and accepts no inbound traffic at all, because a context-based restriction (CBR) rule denies the public and the private endpoint.

Receiver and consumer authenticate to COS with IAM trusted profiles, so there are no API keys. The sender-specific code (header names, signature scheme) is marked in [`src/receiver/main.js`](src/receiver/main.js). Adapt it to use another sender.

**Payload size limit:** Code Engine functions accept request bodies of up to 5 MB, while GitHub sends up to 25 MB. A delivery above the limit is rejected by Code Engine before the function runs, so it is dropped: nothing is written to the bucket, the consumer never sees it, and the receiver does not log it. The sender is told that the delivery failed (GitHub shows it as failed under *Settings > Webhooks > Recent Deliveries*), and redelivering it fails again. Typical events such as pushes, issues and pull request activity are far smaller, but a push with many commits or a large pull request payload can exceed the limit. If you must receive such payloads, run the receiver as an application instead of a function.


## Prerequisites

[IBM Cloud CLI](https://cloud.ibm.com/docs/cli) with the `code-engine`, `cloud-object-storage` and `cbr` plugins, plus `jq`, `curl`, `openssl` and `uuidgen`.

```
ibmcloud plugin install -f code-engine cloud-object-storage cbr
ibmcloud login
```

## Installing the sample

1. Set the secret that your sender signs its webhooks with (it is not stored in any file), then deploy. The names and the region are documented with their defaults at the top of [`run`](run). Override any of them with an environment variable, for example `REGION=us-south ./run`. The receiver code bundle and the consumer image are pulled from `icr.io/codeengine/webhook-sample` unless you set `REGISTRY`.
    ```
    read -rs WEBHOOK_SECRET && export WEBHOOK_SECRET
    ./run
    ```

2. Configure the webhook of your sender with the URL that `./run` prints, content type `application/json` and the same secret. For GitHub, add it under *Settings > Webhooks* of your repository.

3. Check that it works. The first command sends a signed and several invalid requests to the receiver, the second shows the deliveries that the consumer processed. The logs of the receiver function are available in IBM Cloud Logs.
    ```
    ./test-receiver
    ibmcloud ce project select --name webhook-isolated && ibmcloud ce app logs --name webhook-consumer
    ```

When you do not need the sample anymore, delete everything:

```
./run clean
```

`./run clean` deletes everything that `./run` created, except the resource group, without asking. `./run` itself starts with the same cleanup, so you can run it again at any time, for example after a failed run or to change the `WEBHOOK_SECRET`. A repeated run deletes the previous deployment, including the COS bucket and its objects, and creates a new one with a new webhook URL.

## Using your own images

[`build`](build) builds both components with Code Engine build runs, so you do not need a local Docker setup. The builds run in a Code Engine project of your choice, separate from the two projects of the sample, so that those are not used for building. `build` does not create or select a project: create one and select it before running the script, for example `ibmcloud ce project create --name webhook-build` (or `ibmcloud ce project select --name <project>` for an existing one). `./run clean` does not delete this project. The consumer ([`src/consumer`](src/consumer)) is a regular container image built with its [`Dockerfile`](src/consumer/Dockerfile). The receiver ([`src/receiver`](src/receiver)) is a function, so its image is a code bundle built with the `codebundle-nodejs-24` strategy, which installs the dependencies and packages them with `main.js` for the managed Node.js runtime of Code Engine. Build both images into your own registry and namespace, then deploy with the same registry and namespace. The receiver code bundle is named `<REGISTRY>/receiver` and the consumer image `<REGISTRY>/consumer`.

```
ibmcloud ce project select --name <build-project>
REGISTRY=<registry>/<namespace> ./build
REGISTRY=<registry>/<namespace> ./run
```

With IBM Cloud Container Registry, use the private endpoint of your region, for example `REGISTRY=private.au.icr.io/<namespace>`. If the registry is private, create a registry secret for it in both projects. Add it to the consumer with `ibmcloud ce app update --registry-secret <secret>` and to the receiver with `ibmcloud ce function update --code-bundle-secret <secret>`.

The unit tests of the receiver run with `npm ci && npm test` in [`src/receiver`](src/receiver).
