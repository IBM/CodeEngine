import https from "node:https";
import dns from "node:dns/promises";

// Private Path service endpoint (FQDN) of the dedicated outbound gateway.
// Within the Code Engine project it resolves to the VPE gateway of the Private Path connection.
const PROXY_HOST = process.env.PROXY_HOST;
const PROXY_PORT = Number(process.env.PROXY_PORT || 443);

const TIMEOUT_MS = 10000;

if (!PROXY_HOST) {
  console.error("Environment variable PROXY_HOST is not set");
  process.exit(1);
}

// Returns a short, log-friendly description of an error
function describe(err) {
  return err.name === "TimeoutError" || err.name === "AbortError" ? `timeout after ${TIMEOUT_MS} ms` : err.code || err.message;
}

// Performs a HTTPS GET request, and resolves with some details of the response
function get(options) {
  return new Promise((resolve, reject) => {
    const req = https.request({ method: "GET", path: "/", agent: false, signal: AbortSignal.timeout(TIMEOUT_MS), ...options }, (res) => {
      const cert = res.socket.getPeerCertificate();
      res.resume(); // the response body is not of interest
      res.on("end", () => resolve({ status: res.statusCode, server: res.headers.server, certificateCN: cert?.subject?.CN }));
    });
    req.on("error", reject);
    req.end();
  });
}

let failed = false;

//
// 1. Direct access: Code Engine project blocks all public outbound traffic. The request must fail
console.log("1) Sending a direct request to https://www.google.com. Outbound traffic is blocked, hence this must fail ...");
try {
  const res = await get({ host: "www.google.com", port: 443 });
  console.error(`   UNEXPECTED: The direct request succeeded with HTTP status ${res.status}. The project's outbound traffic is not restricted!`);
  failed = true;
} catch (err) {
  console.log(`   OK: The direct request got blocked (${describe(err)})`);
}

// Resolve the VPE gateway connection FQDN to its assigned IP addresses
let proxyIps = [];
try {
  proxyIps = await dns.resolve4(PROXY_HOST);
  console.log(`\nResolved ${PROXY_HOST} to ${proxyIps.length} VPE gateway IP address(es): [${proxyIps.join(", ")}]`);
} catch (err) {
  console.error(`Failed to resolve ${PROXY_HOST}: ${describe(err)}`);
  failed = true;
}
const PROXY_IP = process.env.PROXY_IP || proxyIps[0];
console.log(`Using VPE gateway IP: ${PROXY_IP}\n`);

//
// 2. Explicit proxy demonstration ('curl --connect-to' style using gateway FQDN)
console.log(`2) Explicit proxy demonstration (using gateway FQDN ${PROXY_HOST}:${PROXY_PORT}) ...`);

// 2a. www.google.com -> pool "google-com"
console.log(`  2a) Request to https://www.google.com through ${PROXY_HOST}:${PROXY_PORT} ...`);
try {
  const res = await get({
    host: PROXY_HOST,
    port: PROXY_PORT,
    servername: "www.google.com",
    headers: { Host: "www.google.com" },
  });
  console.log(`      HTTP status: ${res.status}, server: ${res.server}, server certificate issued for: ${res.certificateCN}`);
  if (res.status >= 500) {
    console.error("      The target responded with a server error");
    failed = true;
  } else {
    console.log("      OK: Request to https://www.google.com was successfully routed through the outbound gateway (FQDN)");
  }
} catch (err) {
  console.error(`      FAILED: Request through the outbound gateway failed (${describe(err)})`);
  failed = true;
}

// 2b. httpbin.org -> pool "httpbin-org"
console.log(`  2b) Request to https://httpbin.org through ${PROXY_HOST}:${PROXY_PORT} ...`);
try {
  const res = await get({
    host: PROXY_HOST,
    port: PROXY_PORT,
    servername: "httpbin.org",
    headers: { Host: "httpbin.org" },
  });
  console.log(`      HTTP status: ${res.status}, server: ${res.server}, server certificate issued for: ${res.certificateCN}`);
  if (res.status >= 500) {
    console.error("      The target responded with a server error");
    failed = true;
  } else {
    console.log("      OK: Request to https://httpbin.org was successfully routed through the outbound gateway (FQDN)");
  }
} catch (err) {
  console.error(`      FAILED: Request through the outbound gateway failed (${describe(err)})`);
  failed = true;
}

// 2c. www.nasa.gov -> unmatched SNI -> pool "none", must fail
console.log(`  2c) Request to https://www.nasa.gov through ${PROXY_HOST}:${PROXY_PORT} (unmatched SNI, must fail) ...`);
try {
  const res = await get({
    host: PROXY_HOST,
    port: PROXY_PORT,
    servername: "www.nasa.gov",
    headers: { Host: "www.nasa.gov" },
  });
  console.error(`      UNEXPECTED: The request succeeded with HTTP status ${res.status}. It should have been rejected!`);
  failed = true;
} catch (err) {
  console.log(`      OK: Request to https://www.nasa.gov failed as expected (${describe(err)})`);
}

//
// 3. Transparent proxy demonstration ('curl --resolve' style using VPE gateway IP)
console.log(`\n3) Transparent proxy demonstration (using gateway IP ${PROXY_IP}:${PROXY_PORT}) ...`);

// 3a. www.google.com -> pool "google-com"
console.log(`  3a) Request to https://www.google.com through ${PROXY_IP}:${PROXY_PORT} ...`);
try {
  const res = await get({
    host: PROXY_IP,
    port: PROXY_PORT,
    servername: "www.google.com",
    headers: { Host: "www.google.com" },
  });
  console.log(`      HTTP status: ${res.status}, server: ${res.server}, server certificate issued for: ${res.certificateCN}`);
  if (res.status >= 500) {
    console.error("      The target responded with a server error");
    failed = true;
  } else {
    console.log("      OK: Request to https://www.google.com was successfully routed through the outbound gateway (IP)");
  }
} catch (err) {
  console.error(`      FAILED: Request through the outbound gateway failed (${describe(err)})`);
  failed = true;
}

// 3b. httpbin.org -> pool "httpbin-org"
console.log(`  3b) Request to https://httpbin.org through ${PROXY_IP}:${PROXY_PORT} ...`);
try {
  const res = await get({
    host: PROXY_IP,
    port: PROXY_PORT,
    servername: "httpbin.org",
    headers: { Host: "httpbin.org" },
  });
  console.log(`      HTTP status: ${res.status}, server: ${res.server}, server certificate issued for: ${res.certificateCN}`);
  if (res.status >= 500) {
    console.error("      The target responded with a server error");
    failed = true;
  } else {
    console.log("      OK: Request to https://httpbin.org was successfully routed through the outbound gateway (IP)");
  }
} catch (err) {
  console.error(`      FAILED: Request through the outbound gateway failed (${describe(err)})`);
  failed = true;
}

// 3c. www.nasa.gov -> unmatched SNI -> pool "none", must fail
console.log(`  3c) Request to https://www.nasa.gov through ${PROXY_IP}:${PROXY_PORT} (unmatched SNI, must fail) ...`);
try {
  const res = await get({
    host: PROXY_IP,
    port: PROXY_PORT,
    servername: "www.nasa.gov",
    headers: { Host: "www.nasa.gov" },
  });
  console.error(`      UNEXPECTED: The request succeeded with HTTP status ${res.status}. It should have been rejected!`);
  failed = true;
} catch (err) {
  console.log(`      OK: Request to https://www.nasa.gov failed as expected (${describe(err)})`);
}

if (failed) {
  console.error("\nJob failed!");
  process.exit(1);
}
console.log("\nDone!");
