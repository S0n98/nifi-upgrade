# Load balancing the NiFi UI/API with Apache APISIX (3 nodes)

Users open one name, `https://nifi.example.com`, instead of a node address. APISIX terminates TLS, picks a healthy
node and forwards the request over HTTPS. Any node can serve the whole cluster, because NiFi replicates UI/API
requests to all nodes. The load balancer is for availability and a stable URL, not for throughput.

```
browser ──HTTPS 443──> APISIX (cert for nifi.example.com) ──HTTPS 8443──> nifi-1 / nifi-2 / nifi-3
                         │  sticky by client IP, health checks          (node certs, verified with the NiFi CA)
                         └─ sets X-ProxyScheme/Host/Port so NiFi builds correct links and OIDC redirects
```

**Only the UI/REST API goes through APISIX.** These stay direct between nodes. Never point them at the LB:

| Traffic | Port (default) | Why not through the LB |
|---|---|---|
| Cluster protocol | `nifi.cluster.node.protocol.port` (11443) | node-to-node, mutual TLS with node certificates |
| Load-balanced connections | `nifi.cluster.load.balance.port` (6342) | node-to-node data transfer |
| Site-to-site (raw) | `nifi.remote.input.socket.port` | node-to-node or remote NiFi, mutual TLS |
| ZooKeeper | 2181 | cluster coordination |
| `nifi-upgrade.sh` / scripts with the admin client certificate | 8443 | see "Client certificates" below; use a node URL directly |

Files: [`apisix-nifi.py`](apisix-nifi.py) creates or updates the APISIX objects through the Admin API (stdlib
Python; safe to re-run).

---

## 1. What gets configured

| APISIX object | Setting | Why |
|---|---|---|
| ssl `nifi` | certificate for `nifi.example.com` | TLS terminates on APISIX |
| upstream `nifi` | `scheme: https`, nodes `nifi-N.example.com:8443` | re-encrypts to the nodes |
| | `pass_host: node` | Host header and SNI = the node's own name, which is in its certificate. NiFi 2.x (Jetty 12) rejects requests whose SNI/Host doesn't match its certificate (`400 Invalid SNI`) |
| | `tls.verify: true` | APISIX checks the node certificates against the NiFi CA |
| | `type: chash` on `remote_addr` | each client stays on one node: the OIDC login round trip (authorize → GitLab → callback) and the UI's polling stay on the same node |
| | active check `GET /nifi-api/flow/about` | `200/401/403` = node up (the check has no credentials, so 401 is normal); `409/503` = still initializing → not used yet |
| | passive check | takes a node out after repeated 502/503/504 or connection failures |
| | timeouts 5 s connect, 300 s send/read | long requests: content download, provenance, large flow definitions |
| route `nifi` | `/nifi`, `/nifi-api/*`, `/nifi-docs/*`, `/nifi-content-viewer/*` on host `nifi.example.com` | the NiFi web paths |
| | `proxy-rewrite` sets `X-ProxyScheme/Host/Port` + `X-Forwarded-*` | NiFi builds URLs (links, OIDC `redirect_uri`) with the public name |
| | `proxy-rewrite` removes `X-ProxiedEntitiesChain` etc. from clients | a client must never send proxy identity headers |
| | `redirect` `http_to_https` | plain HTTP → HTTPS |
| route `nifi-root` | `/` → `302 https://nifi.example.com/nifi/` | convenience |

---

## 2. NiFi side (all 3 nodes)

### 2.1 Allow the public name

NiFi only accepts Host/`X-ProxyHost` values it knows. In `conf/nifi.properties` on **every** node:

```properties
nifi.web.proxy.host=nifi.example.com,nifi.example.com:443
```

Keep `nifi.web.proxy.context.path` empty, because NiFi is published at the root path. Restart the nodes **one at a
time**, waiting until each shows as connected again (same version, so a rolling restart is fine):

```bash
sudo systemctl restart nifi
grep -i "connected" /data/soft/nifi/nifi-data/logs/nifi-app.log | tail -2
```

During the 2.12.0 upgrade, set this in the 2.0.0-M4 config before `stage`. `stage` carries it over.

### 2.2 OIDC (GitLab): add the public callback

In GitLab → the NiFi application → **Callback URL**, add one line and keep the per-node URLs for direct access:

```
https://nifi.example.com/nifi-api/access/oidc/callback
```

NiFi builds the `redirect_uri` from the `X-Proxy*` headers. Without this line GitLab answers
`The redirect URI included is not valid`.

### 2.3 Nothing else changes

The node certificates, `authorizers.xml` and the policies stay as they are. APISIX does **not** present a client
certificate to NiFi, so NiFi sees no proxy and authenticates the user from the OIDC session (bearer cookie), as it
does for direct access.

---

## 3. Certificate for `nifi.example.com`

Use your corporate CA if browsers already trust it. Otherwise issue one with the NiFi CA from
[`../certs/gen-nifi-certs.sh`](../certs/gen-nifi-certs.sh), and import `ca/ca.crt` into the browsers:

```bash
cd nifi-certs        # the gen-nifi-certs.sh output directory, where ca/ca.key is available
openssl req -newkey rsa:2048 -nodes -subj "/C=VN/O=Example/CN=nifi.example.com" -keyout lb.key -out lb.csr
openssl x509 -req -sha256 -days 825 -in lb.csr -CA ca/ca.crt -CAkey ca/ca.key -CAcreateserial -out lb.crt \
  -extfile <(printf 'subjectAltName=DNS:nifi.example.com\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n')
cat lb.crt ca/ca.crt > lb-chain.crt          # serve the chain
openssl verify -CAfile ca/ca.crt lb.crt      # -> lb.crt: OK
```

Copy `lb-chain.crt` and `lb.key` to the APISIX host with mode 600. Never commit them (`.gitignore` covers
`*.key`).

---

## 4. APISIX side

### 4.1 Trust the NiFi CA for the upstream connections (`conf/config.yaml`)

```yaml
apisix:
  ssl:
    ssl_trusted_certificate: /usr/local/apisix/conf/cert/nifi-ca.crt   # = nifi-certs/ca/ca.crt
```

Then `apisix reload`, or restart the container. If your APISIX rejects the `tls.verify` field in the upstream
(older 3.x), run step 4.3 with `--no-verify-upstream`: traffic is still encrypted, but node certificates are not
checked. Upgrade APISIX rather than keep that.

The APISIX host must resolve `nifi-1/2/3.example.com`, either through DNS or `/etc/hosts`. Upstream nodes must be the
**names in the node certificates**, not IPs (SNI, see §1).

### 4.2 Upload limit

Uploading a flow definition or a large file through the UI needs a body limit above the default. Check
`nginx_config.http.client_max_body_size` in `config.yaml`: `0` means unlimited, otherwise set e.g. `1024m`.

### 4.3 Create the objects

From any host that reaches the Admin API (default `http://127.0.0.1:9180`). Keep the admin key in a root-only file:

```bash
cd runbook/apisix
# review first (no network):
./apisix-nifi.py render --host nifi.example.com \
  --node nifi-1.example.com --node nifi-2.example.com --node nifi-3.example.com

# apply:
./apisix-nifi.py apply --host nifi.example.com \
  --node nifi-1.example.com --node nifi-2.example.com --node nifi-3.example.com \
  --cert /etc/apisix/nifi/lb-chain.crt --key /etc/apisix/nifi/lb.key \
  --admin-url http://127.0.0.1:9180 --admin-key-file /root/.apisix-admin-key
```

Expected:

```
ok   apply ssls/nifi -> 201
ok   apply upstreams/nifi -> 201
ok   apply routes/nifi -> 201
ok   apply routes/nifi-root -> 201
```

Re-running gives `200` (updated). `show` prints the current objects, and `delete` removes them. Options:
`--node HOST:PORT` for another port, `--public-port` if APISIX listens on something other than 443, `--timeout`
for long downloads, and `--id` to keep several NiFi clusters apart.

**APISIX in standalone (YAML) mode, without etcd/Admin API?** `render` prints the same objects. Put them under
`ssls:`, `upstreams:` and `routes:` in `apisix.yaml`, with `id:` fields, and end the file with `#END`.

---

## 5. Check it

```bash
# 1. TLS + routing (expect 401 without a login: NiFi answered through APISIX)
curl -s -o /dev/null -w '%{http_code}\n' --cacert ca.crt https://nifi.example.com/nifi-api/flow/about
# 2. root redirect
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' --cacert ca.crt https://nifi.example.com/
# 3. node health as APISIX sees it (Control API on the APISIX host, default port 9090)
curl -s http://127.0.0.1:9090/v1/healthcheck/upstreams/nifi | python3 -m json.tool
```

Then in a browser: open `https://nifi.example.com/nifi/`, log in through GitLab, and check that you come back to
`nifi.example.com`, not to a node address. In the cluster dialog all 3 nodes should be connected.

**Failover test** (outside business hours): `systemctl stop nifi` on the node that serves you. That node appears as
`unhealthy` in the health check. The next requests go to another node, and you may have to log in again. Start the
node again.

---

## 6. Client certificates and scripts

With TLS terminated on APISIX, a client certificate from the browser or `curl` **doesn't reach NiFi**. So:

- people use OIDC through `https://nifi.example.com`;
- scripts with the admin client certificate (`nifi-upgrade.sh`, `migrate-registry-to-gitlab.py`, monitoring) keep
  using a node URL directly, e.g. `NIFI_API_URL=https://nifi-1.example.com:8443/nifi-api`.

If certificate users must go through the LB too, add a separate **TCP passthrough** (APISIX `stream_routes`, e.g.
port 9443 → nodes 8443). The TLS session then ends on NiFi and the certificate works, but there are no HTTP features
(no headers, no HTTP health check), and `nifi.example.com` must also be in every node certificate's SAN.

---

## 7. High availability of APISIX itself

One APISIX instance is a single point of failure for the UI, though not for the data flows: the nodes keep
running. For HA, run two APISIX instances that share the same etcd, with a virtual IP (keepalived) or DNS pointing
`nifi.example.com` at both. The configuration in etcd is shared, so `apply` once is enough.

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `The request contained an invalid host header [nifi.example.com]` | public name not in `nifi.web.proxy.host` | §2.1 on every node, rolling restart |
| `400 Invalid SNI` | upstream nodes given as IPs, or `pass_host: pass` | node hostnames from the certificates, `pass_host: node` (the script does this) |
| `502` and in the APISIX error log `upstream SSL certificate verify error` | APISIX doesn't trust the NiFi CA | §4.1 `ssl_trusted_certificate`, reload |
| `502`, `could not resolve host` | APISIX can't resolve `nifi-N.example.com` | DNS or `/etc/hosts` on the APISIX host |
| GitLab: `The redirect URI included is not valid` | public callback missing | §2.2 |
| After login you land on `https://nifi-2.example.com:8443/...` | `X-Proxy*` headers not set | route `nifi` must have the `proxy-rewrite` plugin (`show`) |
| Login loop / `Authorization Request not found` | the OIDC round trip changed node | keep `chash` on `remote_addr`. Behind a NAT, all users share one node, which is fine |
| A node is never used | health check sees `409` (still initializing) or the node is down | `healthcheck` output (§5); check the node's `nifi-app.log` |
| `413 Request Entity Too Large` on upload | APISIX body limit | §4.2 |
| `504` on large downloads | read timeout | `apply` again with `--timeout 900` |
| Untrusted proxy / 403 `X-ProxiedEntitiesChain` | a client certificate or proxy header reached NiFi through some other proxy | APISIX removes these headers; check for another proxy in the path |
