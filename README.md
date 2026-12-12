# nifi-upgrade

Automation and runbook for upgrading an Apache NiFi cluster from **2.0.0-M4** to **2.12.0** with no data loss, and for
moving versioned flows from **NiFi Registry** to the **GitLab Flow Registry Client** with their full version history.

- **[UPGRADE-GUIDE-RHEL9.md](UPGRADE-GUIDE-RHEL9.md)** — the operator checklist for an air-gapped 3-node RHEL 9
  cluster, with every command, the cluster tuning a large flow needs, and a troubleshooting table of everything the
  production run hit.
- **[RUNBOOK.md](RUNBOOK.md)** — design, prerequisites, rollback, Registry → GitLab, problems found, test evidence.

The docs use **example addresses** (`10.0.10.11`–`13`, `nifi.example.com`). Put real addresses only in
`nifi-upgrade.conf`, which git ignores; this repository is public.

## What it does

`nifi-upgrade.sh` runs from an admin host (node 1 works) and drives every node over SSH:

| Step | Downtime | What happens |
|---|---|---|
| `preflight` | no | Read-only checks on every node: Java 21 of the service, disk, sensitive key, data outside the install directory, backup space, SELinux labels, systemd thread limits, `vm.max_map_count`, cluster timeouts, flow election, ZooKeeper roots, NARs, Python processors. Cluster: all nodes connected, no ghost components. |
| `stage` | no | Copies the release zip to every node (or downloads it), checks it, unpacks it next to the old version and carries the configuration over. Writes a report of anything that needs a human decision. |
| `upgrade` | **yes** | Records what is running, drains the queues, stops all nodes, optional ZooKeeper backup, backs each node up. Patches the flow for 2.12, switches the symlink and starts all nodes with nothing running. Then verifies that queued data, components, services, users, parameters and version control survived. |
| `verify` | – | Re-runs the post-start verification (use the same `RUN_DIR` after an interrupted upgrade). |
| `resume` | – | Restarts exactly the components that were running before the upgrade. |
| `finalize` | – | Restores normal auto-resume behaviour on every node. |
| `rollback` | **yes** | Restores every node from its backup, switches back to the old version and restarts what was running. |
| `status` | – | Symlink target, service state and auto-resume setting on each node. |
| `all` | **yes** | `preflight` → `stage` → `upgrade` → `resume` → `finalize`. |

Two steps are optional and were skipped in the production run: the release SHA-512 check (leave `DIST_SHA512`
empty, no `.sha512` file) and the ZooKeeper backup (leave `ZK_BACKUP_CMD` empty). Both are logged as skipped.

`migrate-registry-to-gitlab.py` runs after the upgrade, with no downtime: every NiFi Registry version becomes one git
commit with its original comment, author and date, and the live process group switches to the GitLab client.

## Layout

```
nifi-upgrade.sh                 orchestrator (run on the admin host)
lib/nifi-node.sh                node agent, copied to each node over SSH
lib/nifi_api.py                 NiFi REST helper: record, quiesce, wait-up, verify, resume
migrate-registry-to-gitlab.py   NiFi Registry -> GitLab Flow Registry Client, with history
nifi-upgrade.conf.example       configuration template (example addresses, production layout)
local-test.conf                 configuration used to test on a single host (NODES=local)
RUNBOOK.md                      design, procedure, rollback, problems found, test evidence
UPGRADE-GUIDE-RHEL9.md          step-by-step offline upgrade of a 3-node RHEL 9 cluster (operator checklist)
systemd/nifi.service            NiFi unit for the /data layout, with the thread limits a large flow needs
systemd/zookeeper.service       ZooKeeper member on each NiFi node
systemd/ZOOKEEPER-SYSTEMD.md    move a running ZooKeeper ensemble under systemd, one node at a time
offline/prepare-offline-bundle.sh  optional: offline bundle (zip + checks, Python RPMs/wheels) built with internet
certs/gen-nifi-certs.sh         private CA, node keystores (SAN = name + IP [+ shared names]), truststore, admin cert
certs/NIFI-TLS.md               TLS in a NiFi cluster; certificate setup, rotation, troubleshooting
```

## Production setup this was built for

3 RHEL 9 nodes (~16 GB RAM, no internet) running NiFi and a ZooKeeper member each. Nodes advertise their **IP**
(`nifi.web.https.host`, `nifi.cluster.node.address`), HTTPS on `8001`, cluster protocol `11443`, load balancing
`6342`, site-to-site `8021`. People log in with GitLab OIDC through a load balancer name; the scripts use an admin
client certificate. The flow is large — ~25,800 processors, ~4,300 process groups, 272 MB — which is what most of
the production problems came from:

- `LimitNPROC=10000` crashed every 2.12.0 node at startup (`unable to create native thread`) → `LimitNPROC=infinity`,
  `vm.max_map_count=1048576`;
- the 5 s cluster read timeout broke `record` and the UI → `30 secs`;
- an empty `flow.election.max.candidates` added 5 minutes to every start → `3`;
- renaming the hosts during the window broke the heartbeats → keep addresses stable, ZooKeeper by IP.

Details and fixes: [RUNBOOK.md §7](RUNBOOK.md#7-problems-found), [guide Phase 3.7 and Phase 8](UPGRADE-GUIDE-RHEL9.md).

## TLS certificates

NiFi 2.x no longer ships the TLS Toolkit. [`certs/gen-nifi-certs.sh`](certs/gen-nifi-certs.sh) creates a private CA,
one keystore per node (SAN = hostname + IP, serverAuth + clientAuth), a shared truststore and an admin client
certificate. `-n` adds a shared name (e.g. the load balancer name) to every node certificate; `-r` re-issues
existing node certificates with the same CA.

```bash
certs/gen-nifi-certs.sh -o ./nifi-certs -s "/C=VN/O=Example" -n nifi.example.com \
    nifi-01.example.com:10.0.10.11 nifi-02.example.com:10.0.10.12 nifi-03.example.com:10.0.10.13
```

The output directory is ignored by git — never commit keys or passwords.

## Does it need internet access?

No. Each item that would reach out has an offline alternative:

| What reaches out | When | Offline alternative |
|---|---|---|
| NiFi 2.12.0 release zip | `stage` | `-z /path/nifi-2.12.0-bin.zip` or `DIST_ZIP`: copied from the admin host to every node |
| Release checksum / signature | before the change | on any connected machine (optional) |
| Extra NARs (Hadoop, Parquet) | after `stage` | download from Maven Central elsewhere, copy into `nifi-2.12.0/extensions/` |
| `pip install` for Python processor dependencies | first start of 2.12.0 | local wheel directory via `/etc/pip.conf`, or externalized `nifi.python.working.directory` |
| OS packages (Java 21, python3.12, unzip) | before the change | internal mirror or the offline bundle |
| OIDC identity provider | every start and login | internal GitLab |

The admin-host scripts use the Python standard library only.

## Quick start

```bash
cp nifi-upgrade.conf.example nifi-upgrade.conf     # NODES, NIFI_API_URL, DIST_ZIP, certificates, backup dir
./nifi-upgrade.sh -c nifi-upgrade.conf preflight   # fix every limit / timeout WARN before the window
./nifi-upgrade.sh -c nifi-upgrade.conf stage       # then review the upgrade report on every node

# maintenance window
./nifi-upgrade.sh -c nifi-upgrade.conf upgrade     # stops at VERIFY PASSED, with everything still stopped
./nifi-upgrade.sh -c nifi-upgrade.conf resume
./nifi-upgrade.sh -c nifi-upgrade.conf finalize

# interrupted after the switch: fix, then continue in the same run directory
RUN_DIR=$PWD/runs/<date>-2.0.0-M4-to-2.12.0 ./nifi-upgrade.sh -c nifi-upgrade.conf verify

# if needed
./nifi-upgrade.sh -c nifi-upgrade.conf rollback
```

Run logs and the recorded baseline are written to `runs/<date>-<old>-to-<new>/`, which git ignores.

## Safety notes

- The scripts never `kill -9` NiFi. Each backup is verified with a checksum before a rollback uses it.
- A failed first `record` changes nothing; it is safe to re-run `upgrade`.
- Rollback moves the data the new version touched to `*.failed-<version>-<timestamp>` instead of deleting it.
- Keep secrets and real addresses out of this repository. `.gitignore` excludes `nifi-upgrade.conf`, `*.env`,
  token files and generated certificates.
