# nifi-upgrade

Automation and runbooks for upgrading an Apache NiFi cluster with no data loss — one folder per upgrade, plus the
shared tooling (certificates, systemd units, offline bundle) at the top.

| Folder | Upgrade | State |
|---|---|---|
| **[nifi-2.12/](nifi-2.12/)** | **2.0.0-M4 → 2.12.0**, and NiFi Registry → GitLab Flow Registry Client with full history | done in production (December 2026); its problems and fixes are in [RUNBOOK §7](nifi-2.12/RUNBOOK.md#7-problems-found) |
| **[nifi-2.13/](nifi-2.13/)** | **2.12.0 → 2.13.0** | prepared; test in the test environment first |

Each folder is self-contained: run its `nifi-upgrade.sh` with its own `nifi-upgrade.conf`, and its run logs go to
its own `runs/`. Start with the folder's **UPGRADE-GUIDE-RHEL9.md** (operator checklist, every command) and
**RUNBOOK.md** (design, rollback, problems found, evidence).

The docs use **example addresses** (`10.0.10.11`–`13`, `nifi.example.com`). Put real addresses only in
`nifi-upgrade.conf`, which git ignores; this repository is public.

## What the scripts do

`nifi-upgrade.sh` runs from an admin host (node 1 works) and drives every node over SSH:

| Step | Downtime | What happens |
|---|---|---|
| `preflight` | no | Read-only checks on every node: Java 21, disk, sensitive key, data outside the install directory, backup space, SELinux, systemd thread limits, `vm.max_map_count`, cluster timeouts, flow election, ZooKeeper roots, NARs, Python; for 2.13 also PKCS8 keys, Redis ACL, local state in the backup, `DNS:<ip>` in node certificates. Cluster: all nodes connected, no ghost components. |
| `stage` | no | Copies the release zip to every node, checks it, unpacks it next to the old version and carries the configuration over. Writes a report of anything that needs a human decision. |
| `upgrade` | **yes** | Records what is running, drains the queues, stops all nodes, optional ZooKeeper backup, backs each node up, patches the flow, switches the symlink and starts all nodes with nothing running. Verifies that queued data, components, services, users, parameters and version control survived. |
| `verify` / `resume` / `finalize` | – | Re-check (same `RUN_DIR` after an interruption) / restart what ran before / restore auto-resume. |
| `rollback` | **yes** | Restores every node from its backup, switches back to the old version and restarts what was running. |
| `status` | – | Symlink target, service state and auto-resume setting on each node. |

Both upgrades are **full stop**: NiFi does not support nodes of different versions in one cluster. The release
SHA-512 check and the ZooKeeper backup are optional (skipped in the 2.12.0 production run) and logged as skipped.

## Layout

```
nifi-2.12/                       2.0.0-M4 -> 2.12.0 (as run in production)
  UPGRADE-GUIDE-RHEL9.md         operator checklist, tuning for a large flow, troubleshooting of the production run
  RUNBOOK.md                     design, procedure, rollback, Registry -> GitLab, problems found, evidence
  nifi-upgrade.sh, lib/          orchestrator and node agent / REST helper
  nifi-upgrade.conf.example      configuration template;  local-test.conf: single-host test
  migrate-registry-to-gitlab.py  NiFi Registry -> GitLab Flow Registry Client, with history
nifi-2.13/                       2.12.0 -> 2.13.0
  UPGRADE-GUIDE-RHEL9.md         operator checklist (starts from the state 2.12 left), 2.13 changes, rollback
  RUNBOOK.md                     what changed in the scripts, prerequisites, problems found / evidence (to fill)
  nifi-upgrade.sh, lib/, nifi-upgrade.conf.example, local-test.conf
certs/gen-nifi-certs.sh          private CA, node keystores (SAN = name + IP + DNS:<ip> [+ shared names]), truststore, admin cert
certs/NIFI-TLS.md                TLS in a NiFi cluster; certificate setup, rotation, troubleshooting
systemd/nifi.service             NiFi unit for the /data layout, with the thread limits a large flow needs
systemd/zookeeper.service        ZooKeeper member on each NiFi node
systemd/ZOOKEEPER-SYSTEMD.md     move a running ZooKeeper ensemble under systemd, one node at a time
offline/prepare-offline-bundle.sh  optional offline bundle (zip + checks, Python RPMs/wheels): -v 2.12.0 or -v 2.13.0
```

## Production setup this was built for

3 RHEL 9 nodes (~16 GB RAM, no internet) running NiFi and a ZooKeeper member each. Nodes advertise their **IP**
(`nifi.web.https.host`, `nifi.cluster.node.address`), HTTPS on `8001`, cluster protocol `11443`, load balancing
`6342`, site-to-site `8021`. People log in with GitLab OIDC through a load balancer name; the scripts use an admin
client certificate. The flow is large — ~25,800 processors, ~4,300 process groups, 272 MB — which is what most of
the 2.12.0 problems came from:

- `LimitNPROC=10000` crashed every node at startup (`unable to create native thread`) → `LimitNPROC=infinity`,
  `vm.max_map_count=1048576`;
- the 5 s cluster read timeout broke `record` and the UI → `30 secs`;
- an empty `flow.election.max.candidates` added 5 minutes to every start → `3`;
- renaming the hosts during the window broke the heartbeats → keep addresses stable, ZooKeeper by IP;
- load balancing refused the other nodes (`not authorized for Load Balancing`) because node addresses are IPs →
  node certificates carry the IP also as `DNS:<ip>`.

## TLS certificates

NiFi 2.x no longer ships the TLS Toolkit. [`certs/gen-nifi-certs.sh`](certs/gen-nifi-certs.sh) creates a private CA,
one keystore per node (SAN = hostname, IP, and the IP again as a DNS name for load balancing; serverAuth +
clientAuth), a shared truststore and an admin client certificate. `-n` adds a shared name (e.g. the load balancer
name) to every node certificate; `-r` re-issues existing node certificates with the same CA.

```bash
NIFI_HTTPS_PORT=8001 certs/gen-nifi-certs.sh -o ./nifi-certs -s "/C=VN/O=Example" -n nifi.example.com \
    nifi-01.example.com:10.0.10.11 nifi-02.example.com:10.0.10.12 nifi-03.example.com:10.0.10.13
```

The output directory is ignored by git — never commit keys or passwords.

## Quick start (2.12.0 → 2.13.0)

```bash
cd nifi-2.13
cp ../nifi-2.12/nifi-upgrade.conf nifi-upgrade.conf   # or the .example; set OLD/NEW_VERSION and DIST_ZIP
./nifi-upgrade.sh -c nifi-upgrade.conf preflight      # fix every WARN before the window
./nifi-upgrade.sh -c nifi-upgrade.conf stage          # then review the upgrade report on every node

# maintenance window
./nifi-upgrade.sh -c nifi-upgrade.conf upgrade        # stops at VERIFY PASSED, with everything still stopped
./nifi-upgrade.sh -c nifi-upgrade.conf resume
./nifi-upgrade.sh -c nifi-upgrade.conf finalize

# interrupted after the switch: fix, then continue in the same run directory
RUN_DIR=$PWD/runs/<date>-2.12.0-to-2.13.0 ./nifi-upgrade.sh -c nifi-upgrade.conf verify

# if needed
./nifi-upgrade.sh -c nifi-upgrade.conf rollback
```

No internet access is needed on the nodes or the admin host: the release zip (and any extra NARs) is brought in
once; the admin-host scripts use the Python standard library only.

## Safety notes

- The scripts never `kill -9` NiFi. Each backup is verified with a checksum before a rollback uses it.
- A failed first `record` changes nothing; it is safe to re-run `upgrade`.
- Rollback moves the data the new version touched to `*.failed-<version>-<timestamp>` instead of deleting it.
- 2.13 rewrites local state in a format 2.12 cannot read: go back only with `rollback` (it restores the state).
- Keep secrets and real addresses out of this repository. `.gitignore` excludes `nifi-upgrade.conf`, `*.env`,
  token files and generated certificates.
