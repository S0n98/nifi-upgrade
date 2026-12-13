# Step-by-step: offline upgrade of a 3-node NiFi cluster on RHEL 9 (2.12.0 → 2.13.0)

This is the operator checklist for the next upgrade of the cluster that went from 2.0.0-M4 to 2.12.0 with
[`../nifi-2.12/`](../nifi-2.12/UPGRADE-GUIDE-RHEL9.md). The scripts are the same design, with the 2.13 checks added;
what each step does internally is in [RUNBOOK.md](RUNBOOK.md). The docs use **example addresses** — put your real
ones in `nifi-upgrade.conf`, which git ignores.

| | Example used in this guide | The cluster today (after the 2.12.0 project) |
|---|---|---|
| Nodes | `nifi-01` `10.0.10.11`, `nifi-02` `10.0.10.12`, `nifi-03` `10.0.10.13` | RHEL 9, ~16 GB RAM, **no internet access** |
| Node addresses | the IP | `nifi.web.https.host`, `nifi.cluster.node.address` = IP; node certificates carry the IP as `IP:` **and** `DNS:` SAN (load balancing) |
| Ports | HTTPS `8001`, cluster `11443`, load balancing `6342`, site-to-site `8021` | |
| NiFi | 2.12.0 → 2.13.0, systemd `nifi`, `/data/soft/nifi/current` → `nifi-2.12.0` | data in `/data/soft/nifi/nifi-data`, limits drop-in, tuned timeouts |
| ZooKeeper | 3 members on the NiFi nodes, under systemd, `server.N` by IP | root from `nifi.zookeeper.root.node` (example `/nifi-prod`) |
| Users | GitLab OIDC, admin client certificate for the scripts | |
| Flow | ~25,800 processors, 272 MB | each node start takes 2–3 minutes |

Same as last time, two steps are **optional** and can be skipped: the release SHA-512 check (2.2) and the ZooKeeper
backup (3.3).

**Why full stop again:** NiFi does not support nodes of different versions in one cluster, so all nodes stop,
switch and start together. The window is shorter than for 2.12 (no milestone → GA jump, the cluster is already
tuned), but the large flow still dominates: **budget 1.5 hours.**

---

## What 2.13.0 changes for this cluster

From the Apache NiFi migration guidance and release notes for 2.13.0 (released 2026-11-26):

| Change | Affects you if | Action | Checked by |
|---|---|---|---|
| **Local state uses a newer write-ahead log format** that 2.12 cannot read | always | a downgrade only works by restoring `state/local` from the backup → **the node backup is not optional** | preflight: `ok local state ... is in the node backup` |
| `StandardPrivateKeyService` accepts only **PKCS8** PEM keys (PKCS1 and old OpenSSL encryption removed) | the flow uses it | convert keys before the upgrade (1.3) | preflight `WARN flow uses StandardPrivateKeyService` |
| `RedisDistributedMapCacheClientService` uses Lua scripts | the flow uses it | grant the Redis ACL user `EVAL`, `GET`, `SET` on the cache keys (1.3) | preflight `WARN flow uses RedisDistributedMapCacheClientService` |
| New Prometheus metrics `cluster_is_primary_node`, `cluster_is_cluster_coordinator` | you scrape NiFi | optional: use them in dashboards | — |
| New: Protobuf record writer, Gitea Flow Registry Client, virtual-thread scheduling strategy, in-memory content for stateless groups | — | nothing to do; available after the upgrade | — |

Still valid from 2.12.0: with TLS, `nifi.cluster.node.address` / `nifi.cluster.load.balance.host` are meant to be
DNS host names. This cluster uses IPs and works because the certificates also carry `DNS:<ip>`; `preflight` checks
that (`ok node address ... has DNS:...`). Moving to host names is a separate change — **not** in this window.

Java 21 and Python 3.10–3.12 (for Python processors) are unchanged.

---

## Phase 0 — The state the 2.12.0 project left (check, don't redo)

Everything below was set up during the 2.12.0 project ([`../nifi-2.12/UPGRADE-GUIDE-RHEL9.md`](../nifi-2.12/UPGRADE-GUIDE-RHEL9.md)
Phase 0 and 3.7). Check it on every node; `preflight` checks most of it again.

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  echo "== $n"; ssh nifi@$n '
    readlink -f /data/soft/nifi/current                                   # .../nifi-2.12.0
    systemctl show nifi -p LimitNPROC -p TasksMax -p LimitNOFILE          # infinity / infinity / 1048576
    sysctl -n vm.max_map_count                                            # 1048576
    grep -E "^nifi\.(cluster\.node\.(connection|read)\.timeout|cluster\.flow\.election\.max\.candidates|components\.status\.repository\.buffer\.size|python\.command)=" /data/soft/nifi/current/conf/nifi.properties
    systemctl is-active zookeeper nifi
    ls -dZ /data/soft/nifi/current | grep -o bin_t                        # SELinux label (enforcing only)
    df -h /data /data/backups | tail -n +2'
done
```

Expected: timeouts `30 secs`, election candidates `3`, buffer `240`, `python.command` set if you have Python
processors, both services `active`. The SELinux rule from 2.12 (`/data/soft/nifi/nifi-[^/]+/bin(/.*)?`) already
covers `nifi-2.13.0`.

**Free the disk first.** The 2.12 project left the old release and its backups behind. Once 2.12.0 has run
stable for a while, remove them on every node — the 2.13 backup needs the space:

```bash
sudo rm -rf /data/soft/nifi/nifi-2.0.0-M4 /data/soft/nifi/.staging
ls -lh /data/backups/nifi/            # delete the nifi-*-2.0.0-M4-*.tar.gz backups you no longer need
```

---

## Phase 1 — Facts to collect (one node, read-only)

### 1.1 Extra NARs in 2.12.0

```bash
ls /data/soft/nifi/nifi-2.12.0/extensions/
```

Anything there besides the README (in production: the Hadoop/Parquet NARs added in 2.12 step 4.3) is **not in
the 2.13.0 zip**, and `stage` does not copy it (`COPY_CUSTOM_NARS=no`: never run 2.12.0 NARs on 2.13.0). Get
the same artifacts in version **2.13.0** (2.3) — `preflight` lists them as `WARN custom NARs`.

### 1.2 Assets and uploaded NARs inside the install directory

2.12 introduced three directories that default to **inside** the install directory. Anything stored there stays
behind in `nifi-2.12.0/` when the link switches:

```bash
cd /data/soft/nifi/nifi-2.12.0 && sudo du -sh nar_repository assets connector_assets 2>/dev/null
grep -E '^nifi\.(nar\.persistence\.provider\.properties\.directory|asset\.manager\.properties\.directory|connector\.asset\.manager\.properties\.directory)=' conf/nifi.properties
```

Empty or missing → nothing to do. Otherwise, before the window, with NiFi stopped on that node (one node at a
time), move them to `/data/soft/nifi/nifi-data/<name>` and point the property there; `stage` then carries the
setting.

### 1.3 Components named in the 2.13 notes

```bash
F=/data/soft/nifi/nifi-data/flow/flow.json.gz
sudo zcat $F | grep -oE '"type":"[A-Za-z0-9_.]*(StandardPrivateKeyService|RedisDistributedMapCacheClientService)"' | sort | uniq -c
```

- **StandardPrivateKeyService:** each key file it reads must start with `-----BEGIN PRIVATE KEY-----` or
  `-----BEGIN ENCRYPTED PRIVATE KEY-----`. `BEGIN RSA PRIVATE KEY` (PKCS1) or a `Proc-Type: 4,ENCRYPTED` header must
  be converted — 2.12 reads the converted key as well, so do it before the window:
  ```bash
  head -2 /path/to/key.pem
  openssl pkcs8 -topk8 -nocrypt -in key.pem -out key-pkcs8.pem          # unencrypted
  openssl pkcs8 -topk8 -v2 aes-256-cbc -in key.pem -out key-pkcs8.pem   # encrypted (asks for passwords)
  ```
  Keys pasted into the service's *Key* property: paste the PKCS8 version.
- **RedisDistributedMapCacheClientService:** with Redis ACLs, the user needs `EVAL`, `GET` and `SET` on the cache
  keys (e.g. `ACL SETUSER <user> +eval +get +set ~<prefix>*`). Without ACLs nothing to do.

### 1.4 Hand-made settings

```bash
grep -nE '^java\.arg\.' /data/soft/nifi/current/conf/bootstrap.conf
diff <(unzip -p /data/docs/nifi-dist/nifi-2.12.0-bin.zip nifi-2.12.0/conf/logback.xml 2>/dev/null) /data/soft/nifi/current/conf/logback.xml
```

`stage` carries heap and every `java.arg` key; keys you added yourself (for example a `java.arg.tls12=...` from
the load-balancing troubleshooting) are now carried too and listed in the stage report. Custom `logback.xml`
changes are only reported: re-apply them by hand after `stage`.

---

## Phase 2 — Bring the release zip and the project into the network

### 2.1 What goes to the admin host

```
/data/docs/nifi-upgrade/                  this repository (git pull); run everything from nifi-2.13/
/data/docs/nifi-dist/nifi-2.13.0-bin.zip  the release zip
/data/docs/nifi-dist/nars-2.13.0/         only if step 1.1 found extra NARs (2.3)
```

`../offline/prepare-offline-bundle.sh -v 2.13.0` builds the same as an offline bundle (zip, checks, Python RPMs or
wheels if needed).

### 2.2 (optional) Check the zip against Apache

```bash
curl -fsSLO https://downloads.apache.org/nifi/2.13.0/nifi-2.13.0-bin.zip.sha512
sha512sum nifi-2.13.0-bin.zip | awk '{print $1}' | diff - <(awk '{print $1}' nifi-2.13.0-bin.zip.sha512) && echo SHA-512 OK
```

Put the `.sha512` next to the zip on the admin host (checked automatically) or paste it into `DIST_SHA512`.
Skipped (empty, no file): the script logs `release checksum check skipped` and only checks the copies on the nodes.

### 2.3 Extra NARs in 2.13.0 (only if step 1.1 found any)

On a machine with internet, the same artifacts as in 1.1, version 2.13.0:

```bash
mkdir -p nars-2.13.0 && cd nars-2.13.0
for a in nifi-hadoop-libraries-nar nifi-hadoop-nar nifi-parquet-nar; do   # = what 1.1 listed
  u=https://repo1.maven.org/maven2/org/apache/nifi/$a/2.13.0/$a-2.13.0.nar
  curl -fLO "$u" && curl -fsL "$u.sha1" | awk -v f="$a-2.13.0.nar" '{print $1"  "f}' | sha1sum -c - || echo "FAILED: $a"
done
sha256sum *.nar > SHA256SUMS
```

---

## Phase 3 — Prepare the admin host (no downtime)

### 3.1 Get the scripts

```bash
cd /data/docs/nifi-upgrade && git pull          # or copy the repository in
cd nifi-2.13
sed -i 's/\r$//' nifi-upgrade.sh lib/*.sh lib/*.py   # only if the files went through Windows (bash: "pipefail\r")
```

### 3.2 Configuration: start from the 2.12 one

The 2.12 config has your real nodes, certificates and backup paths. Copy it and change only the versions and the zip:

```bash
cp ../nifi-2.12/nifi-upgrade.conf nifi-upgrade.conf     # or: cp nifi-upgrade.conf.example nifi-upgrade.conf
sed -i -E 's/^OLD_VERSION=.*/OLD_VERSION=2.12.0/; s/^NEW_VERSION=.*/NEW_VERSION=2.13.0/;
           s#^DIST_ZIP=.*#DIST_ZIP=/data/docs/nifi-dist/nifi-2.13.0-bin.zip#; s/^DIST_SHA512=.*/DIST_SHA512=/' nifi-upgrade.conf
grep -E '^(NODES|NIFI_API_URL|OLD_VERSION|NEW_VERSION|DIST_ZIP|DIST_SHA512|BACKUP_DIR|BACKUP_COMPRESS|ZK_BACKUP_CMD|NIFI_C)' nifi-upgrade.conf
```

`COPY_CUSTOM_NARS` must stay `no`.

### 3.3 ZooKeeper backup (optional)

Unchanged from 2.12: cluster-scope state (List*/Query* positions in cluster scope) and election entries live in
ZooKeeper under the root node, not in the node backups. Empty `ZK_BACKUP_CMD` = skipped (the 2.12 run skipped it).
A copy of one member's data, taken while NiFi is stopped, is enough:

```bash
ZK_BACKUP_CMD='ssh nifi@10.0.10.11 "sudo tar -czf /data/backups/zk-pre-nifi-2.13.0.tgz -C /data/soft/zookeeper/zk-data data datalog"'
```

### 3.4 API credentials

Same admin client certificate as in 2.12:

```bash
curl -s --cacert ca.crt --cert admin.crt --key admin.key https://10.0.10.11:8001/nifi-api/flow/about | grep -o '"version":"[^"]*"'   # 2.12.0
```

---

## Phase 4 — Preflight and stage (the day before, no downtime)

### 4.1 Preflight

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf preflight
```

Must end with `PREFLIGHT PASSED`; details in `runs/<date>-2.12.0-to-2.13.0/<node>.preflight.log`.

| Line | Meaning / action |
|---|---|
| `cluster healthy: 2.12.0, 3 nodes connected` | — |
| `ok   local state ... is in the node backup` | required for a rollback to 2.12 |
| `ok   node address 10.0.10.11 is an IP and the certificate has DNS:10.0.10.11` | load balancing works |
| `WARN ... is an IP but the certificate SAN (...) has no DNS:...` | re-issue the certificate first ([`../certs/gen-nifi-certs.sh`](../certs/gen-nifi-certs.sh) `-r`, [NIFI-TLS.md](../certs/NIFI-TLS.md)) |
| `WARN flow uses StandardPrivateKeyService` / `RedisDistributedMapCacheClientService` | 1.3 done? |
| `WARN custom NARs in .../nifi-2.12.0/extensions` | expected if 1.1 found NARs: install the 2.13.0 ones in 4.3 |
| `WARN LimitNPROC` / `vm.max_map_count` / `read.timeout` / `max.candidates` | something from the 2.12 project was undone: fix before the window |
| `INFO ZK roots: ...` | equal on all nodes |
| `release checksum check skipped` / `SHA-512 matches` | 2.2 |

### 4.2 Stage

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf stage
```

Unpacks `/data/soft/nifi/nifi-2.13.0` next to 2.12.0 and carries the configuration (properties, heap and
`java.arg` keys, XML providers, keystores and truststores). The running cluster is not touched.

### 4.3 Extra NARs into 2.13.0 (only if 1.1 found any)

```bash
cd /data/docs/nifi-dist/nars-2.13.0 && sha256sum -c SHA256SUMS
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  scp *.nar SHA256SUMS nifi@$n:/tmp/ &&
  ssh nifi@$n 'cd /tmp && sha256sum -c --quiet SHA256SUMS &&
    sudo install -o nifi -g nifi -m 644 /tmp/nifi-*-2.13.0.nar /data/soft/nifi/nifi-2.13.0/extensions/ &&
    rm -f /tmp/nifi-*-2.13.0.nar /tmp/SHA256SUMS && ls -l /data/soft/nifi/nifi-2.13.0/extensions/'
done
```

Repeat after a re-stage (`FORCE_RESTAGE=yes`).

### 4.4 Review the report and the staged config

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  echo "== $n"; ssh nifi@$n 'grep -E "^(REVIEW|bootstrap|INFO keys new)" /data/soft/nifi/upgrade-report-2.12.0-to-2.13.0.txt
    grep -nE "^nifi\.(cluster\.node\.(address|connection\.timeout|read\.timeout)|cluster\.flow\.election\.max\.candidates|python\.command|zookeeper\.root\.node|web\.https\.(host|port))=" /data/soft/nifi/nifi-2.13.0/conf/nifi.properties'
done
```

`INFO keys new in this version` lists the properties 2.13 added (defaults kept). If one of them is a directory
**inside** the install dir that you plan to use, point it to `nifi-data` (as in 1.2). The staged values must match
Phase 0.

### 4.5 SELinux (enforcing only)

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do ssh nifi@$n 'sudo restorecon -R /data/soft/nifi/nifi-2.13.0; ls -Z /data/soft/nifi/nifi-2.13.0/bin/nifi.sh'; done
```

---

## Phase 5 — The maintenance window (budget 1.5 h)

| # | Do | Command | Continue only if |
|---|---|---|---|
| 5.1 | Re-run preflight | `./nifi-upgrade.sh -c nifi-upgrade.conf preflight` | `PREFLIGHT PASSED`, no new `WARN` |
| 5.2 | Upgrade (type `yes`) | `./nifi-upgrade.sh -c nifi-upgrade.conf upgrade` | `VERIFY PASSED` |
| 5.3 | Smoke test, components stopped | one UI tab: log in, process groups, bulletins, a queue, Help → About = 2.13.0 | no errors |
| 5.4 | Resume | `./nifi-upgrade.sh -c nifi-upgrade.conf resume` | `not running: none` |
| 5.5 | Watch 30 min | queues, load-balanced queues spreading, bulletins, heap, `top -H`, `nifi-app.log` | normal |
| 5.6 | Finalize | `./nifi-upgrade.sh -c nifi-upgrade.conf finalize` | `finalize ok` ×3 |

The upgrade prints the same steps as in 2.12: record (slow answers are retried) → quiesce → stop → ZooKeeper backup
or `skipped` → backup → patch-flow (nothing to rename from 2.12) → switch → start → verify.

**Interrupted after the switch?** Fix the cause, wait until all 3 nodes are `CONNECTED`, then continue in the same
run directory:

```bash
export RUN_DIR=$PWD/runs/<date>-2.12.0-to-2.13.0
./nifi-upgrade.sh -c nifi-upgrade.conf verify      # then resume, finalize with the same RUN_DIR
```

---

## Phase 6 — After the upgrade

1. **Load balancing:** `Peer Certificate Identities ... not authorized` must not come back (5.5). If it does, a node
   certificate lacks `DNS:<ip>` — Phase 8.
2. **Monitoring:** add `cluster_is_primary_node` / `cluster_is_cluster_coordinator` if you scrape Prometheus.
3. **Logging:** re-apply custom `logback.xml` changes (1.4).
4. **Clean up after 1–2 weeks** (as long as a rollback may still be wanted, keep them):
   `sudo rm -rf /data/soft/nifi/nifi-2.12.0 /data/soft/nifi/.staging` and the 2.12.0 backups.
5. **Later, as separate changes:** host names as node addresses (the setup the 2.12.0 notes ask for), Registry →
   GitLab if not done yet ([`../nifi-2.12/RUNBOOK.md` §6](../nifi-2.12/RUNBOOK.md#6-nifi-registry--gitlab-flow-registry-client-after-the-upgrade)).

## Phase 7 — Rollback

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf rollback        # type 'yes'; same RUN_DIR as the upgrade
```

Per node: stop, move what 2.13 wrote to `*.failed-2.13.0-<time>`, restore the backup (checksum verified) — this
includes `state/local`, which 2.12 could not read after 2.13 rewrote it — link back to `nifi-2.12.0`, start, then
the components that ran before are restarted.

**Never** just switch the link back to 2.12.0 by hand after 2.13 has run: 2.12 cannot read the new local state
format. Use `rollback`, or restore the state directory from the backup yourself.

Not undone: data already delivered, and cluster-scope state in ZooKeeper if its backup was skipped.

## Phase 8 — Troubleshooting

Everything in the [2.12 troubleshooting table](../nifi-2.12/UPGRADE-GUIDE-RHEL9.md#phase-8--troubleshooting-everything-seen-in-the-production-run)
still applies (SELinux, CRLF, timeouts, thread limits, election wait, renames, slow UI, provenance cleanup). New or
most likely here:

| Symptom | Cause | Fix |
|---|---|---|
| Sender `EOFException ... Protocol Version Acknowledgment`; receiver `Peer Certificate Identities [...] not authorized for Load Balancing` | node certificate without `DNS:<ip>` while node addresses are IPs | `../certs/gen-nifi-certs.sh -r` with the same `-s` and `-n` values, new keystore + password, restart one node at a time |
| Receiver `ConnectionLoadBalanceServer ... peer not authenticated` | the sender presented no client certificate | check the keystore has exactly one key entry with `clientAuth`; compare `openssl s_client` on 6342 and 11443 |
| Service invalid after the upgrade: private key cannot be read | `StandardPrivateKeyService` with a PKCS1 / legacy-encrypted key | 1.3: convert to PKCS8 |
| Redis cache errors `NOPERM ... eval` | Redis ACL without `EVAL` | 1.3 |
| 2.12 fails to start after a manual switch back: local state unreadable | 2.13 rewrote `state/local` | `rollback`, or restore `state/local` from the backup |
| Ghost Hadoop/Parquet components | 2.13.0 NARs not installed | 4.3 |

| Where | What |
|---|---|
| `runs/<date>-2.12.0-to-2.13.0/upgrade.log` | everything the orchestrator did |
| `runs/.../<node>.<step>.log`, `baseline.json`, `baseline.post.json` | node output, recorded before / found after |
| node: `/data/soft/nifi/upgrade-report-2.12.0-to-2.13.0.txt` | configuration carry-over |
| node: `/data/soft/nifi/nifi-data/logs/nifi-app.log`, `journalctl -u nifi` | startup, cluster join |
