# Dedicated outbound gateway for Code Engine workloads

Code Engine is a multi-tenant serverless platform. Outbound traffic of your workload to the public internet leaves the platform through **shared egress infrastructure**, which means that the source IP addresses seen by an external service are shared with other tenants. Allowlisting those IP addresses at the external service (database, SaaS API, payment provider, ...) therefore also admits traffic of other workloads.

The script provided in this folder installs an end-to-end working solution, which routes the outbound traffic of a Code Engine project through a **gateway that lives in your own VPC** and uses the **public gateway of your VPC** to leave towards the public internet. External services see stable, customer-owned source IP addresses, which can be safely allowlisted. The connection between Code Engine and your VPC is established using [IBM Cloud Private Path](https://cloud.ibm.com/docs/vpc?topic=vpc-private-path-service-intro), hence it never traverses the public internet.

The Application Load Balancer in the VPC uses **Front-End Listener Policies** with SNI (`sni_hostname`) matching to route multiple allowed domains to dedicated backend pools (e.g. `www.google.com` and `httpbin.org`), while sending any unauthorized domain to an empty default pool (`none`) to drop the connection.

To make the setup tamper-proof, the Code Engine project is configured to **disallow all other outbound traffic**: the only way to reach external services is through the gateway.

This sample builds on [private-path-to-vpc-vsi](../../private-path-to-vpc-vsi), which explains the Private Path basics in more detail.

## Architecture

```mermaid
flowchart LR
    subgraph CE["Code Engine (managed)"]
        job["Job<br/>(project with all outbound<br/>traffic disallowed)"]
        vpe["VPE gateway<br/>(Private Path connection<br/>3 multi-zone IPs)"]
        job -->|"proxy.ce-&lt;id&gt;.intra:443<br/>or VPE IP :443"| vpe
    end

    subgraph VPC["Your VPC, single zone, subnet /28"]
        pps["Private Path service<br/>default policy: deny<br/>Code Engine account: review"]
        ppnlb["Private Path NLB<br/>TCP :443"]
        alb["Private application load balancer<br/>TCP :443 (TLS passthrough)<br/>SNI listener policies:<br/>• www.google.com -> pool google-com<br/>• httpbin.org -> pool httpbin-org<br/>• default -> pool none (empty)"]
        pgw["Public gateway<br/>(stable floating IP)"]
        pps --> ppnlb --> alb --> pgw
    end

    vpe -->|"Private Path"| pps
    pgw -->|"allowlisted source IP"| ext1["www.google.com"]
    pgw -->|"allowlisted source IP"| ext2["httpbin.org"]
    alb -. "unmatched SNI (pool none)" .-x ext3["www.nasa.gov<br/>(connection reset)"]
    job -. "direct request (blocked)" .-x ext1
```

| Component | Purpose |
|---|---|
| VPC, subnet (`/28`, single zone) | Hosts the gateway components |
| Public gateway | Provides the stable, customer-owned source IP address for traffic towards the public internet |
| Application load balancer (private) | Acts as the gateway. Uses front-end listener policies to route TCP traffic on port 443 based on SNI (`sni_hostname`): `www.google.com` routes to pool `google-com`, `httpbin.org` routes to pool `httpbin-org`, and unmatched SNIs route to default pool `none` (no active members, causing requests to fail). Target FQDNs are resolved via DNS |
| Private Path network load balancer | Exposes the application load balancer to the Private Path service |
| Private Path service | Entry point to your VPC. Default access policy is `deny`, the Code Engine account is set to `review` and each connection request has to be permitted explicitly |
| Code Engine project | Allowed outbound destinations: **only** the Private Path connection. The default `allow-all` destination is removed |
| Code Engine job | Verifies that direct access is blocked, permitted external services are reachable through the gateway, and unlisted domains fail |

### How the traffic flows

1. **TLS Passthrough with SNI Routing:** The application load balancer operates on TCP level and does not terminate TLS. It inspects the `Server Name Indication` (SNI) in the client's TLS `ClientHello` handshake, evaluates the front-end listener policies, and forwards the TCP stream to the appropriate backend pool:
   * SNI `www.google.com` $\rightarrow$ pool `google-com` (`www.google.com:443`)
   * SNI `httpbin.org` $\rightarrow$ pool `httpbin-org` (`httpbin.org:443`)
   * Any other SNI (e.g. `www.nasa.gov`) $\rightarrow$ default pool `none` (no active members $\rightarrow$ connection reset/rejected)

   Because TLS is not terminated on the ALB, the TLS session is established end-to-end between the Code Engine workload and the external service. The gateway cannot inspect or tamper with encrypted payloads.

2. **Client Connection Patterns:** As the workload directs its TCP connection to the Private Path gateway rather than resolving the public IP of the target service, the source code directs the TCP socket to the gateway while setting the TLS SNI, certificate validation hostname, and HTTP `Host` header to the actual destination (see [`ce-job/job.mjs`](./ce-job/job.mjs)).

   This can be achieved using either of two client patterns:

   * **Explicit proxy (`curl --connect-to` style)** — connect using the Private Path service endpoint FQDN (`proxy.ce-<id>.intra:443`):
     ```js
     https.request({
       host: process.env.PROXY_HOST,       // TCP connection -> Private Path service endpoint FQDN
       servername: "www.google.com",       // TLS SNI + certificate validation -> real target
       headers: { Host: "www.google.com" } // HTTP host -> real target
     });
     ```
     Equivalent `curl` command:
     ```bash
     curl --connect-to www.google.com:443:$PROXY_HOST:443 https://www.google.com
     ```

   * **Transparent proxy (`curl --resolve` style)** — connect directly using one of the VPE gateway IP addresses (`10.x.x.x:443`):
     ```js
     https.request({
       host: PROXY_IP,                     // TCP connection -> VPE gateway IP address
       servername: "www.google.com",       // TLS SNI + certificate validation -> real target
       headers: { Host: "www.google.com" } // HTTP host -> real target
     });
     ```
     Equivalent `curl` command:
     ```bash
     curl --resolve www.google.com:443:$PROXY_IP https://www.google.com
     ```

### Account policies of the Private Path service

The account ID of Code Engine is only known once a connection request has been made. Therefore, the script

1. creates the Private Path service with the default policy `review`,
2. creates the Code Engine connection, which shows up as a pending connection request,
3. creates the account policy `review` for the Code Engine account ID found in this request,
4. switches the default policy of the Private Path service to `deny`, and
5. permits the pending connection request.

Afterwards, all accounts except Code Engine are denied, and any further connection request of Code Engine (e.g. from another project) needs to be reviewed.

## Let's get started

To run this end-to-end sample, open a terminal, [login into your IBM Cloud account using the IBM Cloud CLI](https://cloud.ibm.com/docs/codeengine?topic=codeengine-install-cli) and execute the following command. The setup takes about 15 minutes, mainly due to the provisioning of the load balancers.

```
./run
```

Prerequisites: [IBM Cloud CLI](https://cloud.ibm.com/docs/cli), [`jq`](https://jqlang.org/) and `openssl`. The script installs the required plugins (`code-engine`, `vpc-infrastructure`).

The script keeps all created resources after the scenario has been verified, so that you can play around with the setup. To tear everything down right after the verification, use the environment variable `CLEANUP_ON_SUCCESS`:
```
CLEANUP_ON_SUCCESS=true ./run
```

Per default, the script will tear up all resources in the IBM Cloud location Madrid (`eu-es`). To change the region, utilize the environment variable `REGION`
```
REGION=eu-de ./run
```

To adjust naming of all IBM Cloud resources, the environment variable `NAME_PREFIX` can be overridden (default: `ce-outbound-gateway`):
```
NAME_PREFIX=my-prefix ./run
```

To delete all created IBM Cloud resources after an error, set the environment variable `CLEANUP_ON_ERROR` to `true` (default: `false`, which keeps the resources for analysis):
```
CLEANUP_ON_ERROR=true ./run
```

To clean up all IBM Cloud resources, that have been created as part of the provided script, run:
```
./run clean
```

## What you will see

The job prints the result of its requests verifying direct access blocking, SNI-based routing, and default pool rejection:

```
1) Sending a direct request to https://www.google.com. Outbound traffic is blocked, hence this must fail ...
   OK: The direct request got blocked (timeout after 10000 ms)

Resolved proxy.ce-xxxxxx.intra to 3 VPE gateway IP address(es): [10.240.0.4, 10.240.64.4, 10.240.128.4]
Using VPE gateway IP: 10.240.0.4

2) Explicit proxy demonstration (using gateway FQDN proxy.ce-xxxxxx.intra:443) ...
  2a) Request to https://www.google.com through proxy.ce-xxxxxx.intra:443 ...
      HTTP status: 200, server: gws, server certificate issued for: www.google.com
      OK: Request to https://www.google.com was successfully routed through the outbound gateway (FQDN)
  2b) Request to https://httpbin.org through proxy.ce-xxxxxx.intra:443 ...
      HTTP status: 200, server: gunicorn/19.9.0, server certificate issued for: httpbin.org
      OK: Request to https://httpbin.org was successfully routed through the outbound gateway (FQDN)
  2c) Request to https://www.nasa.gov through proxy.ce-xxxxxx.intra:443 (unmatched SNI, must fail) ...
      OK: Request to https://www.nasa.gov failed as expected (ECONNRESET)

3) Transparent proxy demonstration (using gateway IP 10.240.0.4:443) ...
  3a) Request to https://www.google.com through 10.240.0.4:443 ...
      HTTP status: 200, server: gws, server certificate issued for: www.google.com
      OK: Request to https://www.google.com was successfully routed through the outbound gateway (IP)
  3b) Request to https://httpbin.org through 10.240.0.4:443 ...
      HTTP status: 200, server: gunicorn/19.9.0, server certificate issued for: httpbin.org
      OK: Request to https://httpbin.org was successfully routed through the outbound gateway (IP)
  3c) Request to https://www.nasa.gov through 10.240.0.4:443 (unmatched SNI, must fail) ...
      OK: Request to https://www.nasa.gov failed as expected (ECONNRESET)

Done!
```

At the end, the script prints the floating IP address of the public gateway. This is the source IP address the external service sees, and the one to put on its allowlist.

## Noteworthy

* **Allowed outbound destinations:** Project-internal communication and Private Path connections are always allowed, regardless of the configured CIDR ranges. Once `allow-all` is removed, steps that require public internet access in the project (e.g. builds from source) fail. That is why the script builds the job image *before* the outbound traffic is restricted.
* **Dedicated connection:** The Private Path connection is created with the isolation policy `dedicated`, which restricts its usage to exactly one Code Engine project.
* **Multiple targets via SNI listener policies:** The application load balancer uses Layer 7 front-end listener policies with rule type `sni_hostname` on its TCP:443 listener. This enables routing multiple allowed external domains (like `www.google.com` and `httpbin.org`) to their respective backend pools on the same port, while catching all unapproved hostnames in an empty default pool (`none`) with no active members to deny access.
* **VPE Gateway IP addresses:** In Code Engine, a Private Path connection provisions a Virtual Private Endpoint (VPE) in the project network with 3 IP addresses (one per zone). The Private Path service endpoint FQDN resolves to all three IP addresses via project-internal DNS, enabling client connections by either FQDN or direct IP.
* **High availability:** The sample deliberately uses a single zone and a `/28` subnet to keep costs low. For production, spread the subnets across multiple zones, each with its own public gateway.
* **Security group:** The Private Path NLB does not support security groups. The security group of the application load balancer only permits inbound TCP/443 from the subnet and outbound TCP/443 plus DNS resolution.
* **Costs:** The sample creates billable resources (load balancers, public gateway). Run `./run clean` once you are done.
