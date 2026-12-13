# Runbook — NiFi cluster upgrade 2.0.0-M4 → 2.12.0 (+ NiFi Registry → GitLab)

Target: 3-node NiFi cluster on RHEL 9, ZooKeeper ensemble on the same nodes, systemd, layout
`/data/soft/nifi/nifi-<version>` + symlink `/data/soft/nifi/current`, all data in `/data/soft/nifi/nifi-data`.
Automation: `nifi-upgrade.sh`, run from an admin host (or node 1) over SSH. The operator checklist with every command
is [UPGRADE-GUIDE-RHEL9.md](UPGRADE-GUIDE-RHEL9.md); this document explains the design, the decisions and what
was learned in the production run.

> **Why a full-stop upgrade:** nodes of different versions cannot form one cluster, and 2.0.0-M4 → 2.12.0 is a
> milestone → GA jump. All nodes stop together, are upgraded, and start together.
> **Downtime:** ~2 minutes on the small test system; plan **2 hours** for a large flow. In production
> (~25,800 processors, 272 MB flow) each cluster start took 2–3 minutes, and the problems in §7 cost several hours.

## 1. Files

| File | Purpose |
|---|---|
| `nifi-upgrade.sh` | Orchestrator: `preflight`, `stage`, `upgrade`, `verify`, `resume`, `finalize`, `rollback`, `status`, `all` |
| `lib/nifi-node.sh` | Node agent, copied to each node (preflight, stage, stop, backup, patch-flow, switch, start, finalize, rollback) |
| `lib/nifi_api.py` | Cluster-level REST work: record, quiesce, wait for nodes, verify, resume |
| `migrate-registry-to-gitlab.py` | NiFi Registry → GitLab Flow Registry Client **with full version history** |
| `nifi-upgrade.conf.example` | Config template (example addresses) — copy to `nifi-upgrade.conf` (git-ignored) |
| `../systemd/nifi.service` | NiFi unit for the `/data` layout, with the thread limits a large flow needs |
| `../systemd/zookeeper.service`, `../systemd/ZOOKEEPER-SYSTEMD.md` | ZooKeeper member on each NiFi node under systemd |
| `../certs/gen-nifi-certs.sh`, `../certs/NIFI-TLS.md` | private CA, node and admin certificates; TLS in a NiFi cluster |

## 2. What the automation does

```
preflight  read-only: Java 21 of the service, python3/unzip, disk, sensitive key set, every data path outside the
           install dir, backup space, SELinux labels, systemd thread/file limits, vm.max_map_count, cluster
           timeouts, flow election candidates, ZooKeeper roots, custom NARs, Python processors and pip needs,
           release zip source; cluster: all nodes CONNECTED, no ghost components
stage      no downtime: release zip pushed from the admin host (or downloaded), optional release SHA-512 check,
           copy check on each node, unzip next to the old version, carry configuration:
             nifi.properties   OLD values for every key present in both versions (incl. keys the new file ships
                               commented out); removed keys -> REVIEW list
             bootstrap.conf    heap / java.arg values; removed keys -> REVIEW list
             authorizers.xml, login-identity-providers.xml, state-management.xml, zookeeper.properties: copied
             keystores/truststores and anything else in conf/ the distribution does not ship: copied
             logback.xml       not copied, flagged if customised
           report: /data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt on every node
upgrade    DOWNTIME
  record     what runs (processors, ports, reporting tasks), enabled services, queue totals, versioning
             (large flows: services are listed per process group; slow answers are retried)
  quiesce    stop source processors, wait until queues drain or stop changing, stop the root group
  stop       systemctl stop on all nodes in parallel, waits for the JVM to exit (never kill -9)
  ZK backup  ZK_BACKUP_CMD if set; empty = skipped and logged
  backup     tar of flow dir, repositories, state, python extensions, users/authorizations, old conf/,
             systemd unit -> BACKUP_DIR (sha256 alongside)
  patch-flow "python.<Name>" (2.0.0-M4) -> "<Name>" (2.12) in flow.json.gz
  switch     /data/soft/nifi/current -> nifi-2.12.0 (SELinux label restored), autoResumeState=false
  start      all nodes together (flow election), wait until all are CONNECTED (retries "initializing")
  verify     enable the services that were enabled before, then compare with the baseline: queued FlowFiles and
             bytes, processor count, no ghost / newly invalid components, registry clients, parameter contexts,
             users, version-control state of every versioned group
resume     restart exactly what was running before (services first, sources last)
finalize   restore autoResumeState on every node (no restart)
rollback   restore every node from its backup, point the symlink back, start the old version, resume baseline
```

## 3. Prerequisites (well before the window)

1. **Rehearse** on a copy of the production flow and config if at all possible; the test system (§8) was small.
2. **Data outside the install directory** (`preflight` enforces it) — guide Phase 0.3.
3. **Admin host:** bash, python3 (standard library only), SSH to every node as a user with passwordless sudo.
   Node 1 itself works as the admin host.
4. **Nodes:** Java 21 in the unit's `JAVA_HOME`, python3, unzip, `MIN_FREE_GB` free, space for the backup.
5. **Thread limits** — the most important lesson of the production run: `LimitNPROC=infinity`, `TasksMax=infinity`,
   `LimitNOFILE=1048576` for the `nifi` service (systemd ignores `limits.conf`) and `vm.max_map_count=1048576`.
   With `LimitNPROC=10000` every 2.12.0 node crashed at the end of startup. Guide 0.5.
6. **Cluster settings for a large flow** in the running 2.0.0-M4 config, rolling restart, so `stage` carries them
   (guide 3.7): cluster connection/read timeouts `30 secs`, `flow.election.max.candidates=3`, status-history buffer
   `240`, `nifi.python.command` if Python processors exist.
7. **Stable addresses.** Don't rename hosts or change IPs during the project. Nodes advertise their IP in the
   production setup (`nifi.web.https.host`, `nifi.cluster.node.address`), so certificates must contain the IP;
   ZooKeeper's `server.N` lines should use IPs too.
8. **ZooKeeper healthy** (one leader, two followers) and run under systemd —
   [systemd/ZOOKEEPER-SYSTEMD.md](../systemd/ZOOKEEPER-SYSTEMD.md). Know your ZooKeeper root
   (`nifi.zookeeper.root.node`); it is the same in `state-management.xml`.
9. **API credentials:** an admin client certificate (`NIFI_CLIENT_CERT/KEY`) with the admin's policies; OIDC
   logins cannot be scripted. [certs/NIFI-TLS.md](../certs/NIFI-TLS.md).
10. **Back up separately:** `nifi.sensitive.props.key`, keystores and their passwords.
11. **NARs:** the Hadoop group (Hadoop, Hadoop libraries, Parquet, Hadoop DBCP) is not in the 2.12.0 zip: copy the
    2.12.0 builds into `nifi-2.12.0/extensions/` after `stage`. Kudu has no 2.x build — replace it first. Guide 1.4.
12. **Python processors:** Python 3.10–3.12 and `nifi.python.command` set; pip packages from a local source. Guide 1.1, 3.3, 3.4.
13. **API clients and monitoring:** 2.12 renames legacy property keys; `/nifi-api/access/config` returns 401.

### Optional steps (skipped in the production run)

| Step | How to do it | If skipped |
|---|---|---|
| Check the release zip against Apache's SHA-512 | `.sha512` file next to the zip, or `DIST_SHA512` | only the copy to each node is checked (`release checksum check skipped`), not the authenticity of the zip |
| ZooKeeper backup | `ZK_BACKUP_CMD` (copy of one member's data dir while NiFi is stopped) | logged as skipped; a rollback restores node data only, not cluster-scope state in ZooKeeper |

## 4. Procedure

### T-1 day (no downtime)

```bash
cp nifi-upgrade.conf.example nifi-upgrade.conf && vi nifi-upgrade.conf
./nifi-upgrade.sh -c nifi-upgrade.conf preflight      # PREFLIGHT PASSED, no limit/timeout WARN
./nifi-upgrade.sh -c nifi-upgrade.conf stage          # unpacks + configures 2.12.0 next to 2.0.0-M4
```

Review `/data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt` on every node; copy extra NARs (guide 4.3).

### T-0 — the window

| # | Step | Command | Go / No-go |
|---|---|---|---|
| 1 | Announce, pause upstream producers if they can buffer | — | |
| 2 | Re-run preflight | `preflight` | PASSED, all nodes CONNECTED |
| 3 | Upgrade | `upgrade` (asks for `yes`) | `VERIFY PASSED` |
| 4 | Smoke test, components stopped | one UI tab: login, flows, bulletins, a queue | no errors |
| 5 | Resume | `resume` | `not running: none` |
| 6 | Watch 30 min | queues, bulletins, heap, threads, logs | normal |
| 7 | Finalize | `finalize` | `finalize ok` on every node |

If `upgrade` stops after the switch (cluster not up, `VERIFY FAILED`, operator abort), nothing has been resumed.
Fix the cause, then continue with the **same** run directory: `RUN_DIR=$PWD/runs/<date>-2.0.0-M4-to-2.12.0
./nifi-upgrade.sh -c nifi-upgrade.conf verify`, then `resume` and `finalize`.

Logs: `runs/<date>-2.0.0-M4-to-2.12.0/` (orchestrator log, per node and step, `baseline.json`, `baseline.post.json`).

## 5. Rollback

Triggers: nodes do not connect, verify fails and can't be fixed in the window, data errors after resume.
`./nifi-upgrade.sh -c nifi-upgrade.conf rollback` — per node: stop, move the data 2.12 touched to
`<dir>.failed-2.12.0-<ts>`, restore the backup (checksum verified), link back to 2.0.0-M4, start; then the
components that were running are restarted.

Not undone: data 2.12 already delivered downstream; commits to a flow registry; cluster-scope state in ZooKeeper
if no ZooKeeper backup was taken.

## 6. NiFi Registry → GitLab Flow Registry Client (after the upgrade)

2.0.0-M4 has no GitLab client; 2.12.0 has `GitLabFlowRegistryClient`. NiFi 2.12 works with Registry 2.0.0-M4
(commit, change version, revert tested), so migrate **after** the upgrade has settled. NiFi Registry needs no
restart for the NiFi upgrade, but its client URL in NiFi and the NiFi node identities in Registry must still match
after any address or certificate change.

Network: internal only. The tool talks to the NiFi API; NiFi talks to NiFi Registry and GitLab; the tool calls
the GitLab API only to create missing bucket directories.

1. GitLab: project (e.g. `nifi/nifi-flows`, branch `main`), project access token (Maintainer, scope `api`).
2. NiFi (Controller Settings): for a private CA, a controller-level **StandardSSLContextService** with that CA;
   a **GitLabFlowRegistryClient** (API URL, namespace, repository, token, branch, SSL context). Buckets are
   top-level directories.
3. Bring every versioned group to `UP_TO_DATE`; the tool skips others. Groups with `Failed to synchronize ... with
   Flow Registry` (versions missing in the bucket) need fixing first.
4. Dry run, one flow, then all:
   ```bash
   export NIFI_API_URL=... NIFI_CLIENT_CERT=... NIFI_CLIENT_KEY=... NIFI_CA_CERT=...
   ./migrate-registry-to-gitlab.py --source-client <registry client> --target-client <gitlab client> \
       --gitlab-url https://gitlab.example.com --gitlab-project nifi/nifi-flows --gitlab-token-file token.env --dry-run
   ./migrate-registry-to-gitlab.py ... --only <one group name>
   ./migrate-registry-to-gitlab.py ...                       # all; safe to re-run
   ```
   One git commit per Registry version (`[migrated from NiFi Registry vN] <comment> (author, timestamp)`) plus a
   cutover commit; the live group tracks GitLab and is `UP_TO_DATE`.
5. Check: every group `UP_TO_DATE` on GitLab; switch one to an old version and back; commit a change.
6. Retire the Registry client, then stop `nifi-registry`; keep its data while you need the history there.

Limits: nested versioned groups are refused; git versions are SHAs; commits are authored by the token's user.

## 7. Problems found

### In the production run (3 nodes, ~25,800 processors, December 2026)

| # | Symptom | Cause | Fix (now in scripts/docs) |
|---|---|---|---|
| 1 | `systemctl start nifi` → `203/EXEC Permission denied` | SELinux: symlink `current` labelled `default_t` | `semanage` rule for the link; scripts relabel on switch; preflight checks (guide 0.4) |
| 2 | `set: pipefail\r: invalid option name` | files copied through Windows (CRLF) | `.gitattributes`; script refuses CRLF and prints the fix |
| 3 | preflight reported Java 11 | it used `java` on PATH | checks the unit's `JAVA_HOME` |
| 4 | `ABORT: record failed`, `500 SocketTimeoutException` listing controller services | cluster read timeout 5 s too short for this flow | per-group listing, retries, one-by-one fallback naming a stuck service; timeouts 30 s (guide 3.7) |
| 5 | verify aborted on `409 ... initializing the Data Flow`, misread as standalone | node still loading | API helper waits on 409/503; stricter standalone detection |
| 6 | every node crashed at the end of startup, `unable to create native thread`, restart loop for an hour | `LimitNPROC=10000`, `vm.max_map_count=65530` | `LimitNPROC=infinity`, `TasksMax=infinity`, `max_map_count=1048576`; preflight warns (guide 0.5) |
| 7 | each restart waited 5 min: "Cluster is still voting" | `flow.election.max.candidates` empty | set to 3; preflight warns |
| 8 | heartbeats failed: `No subject alternative DNS name matching <old-name>` | hosts renamed during the window; coordinator entry and ZooKeeper `zoo.cfg` still used old names | `zoo.cfg` by IP, rolling ZooKeeper restart, clear `<zk-root>/leaders` with NiFi stopped (guide Phase 8); rule: no renames during the project |
| 9 | ZooKeeper commands hit the wrong path | root was not `/nifi` | preflight prints both roots; docs use `<zk-root>` |
| 10 | UI slow, `WebClientServiceException ... HttpTimeoutException` | one node slow after start: provenance cleanup thread at 100 % CPU (repository above its 10 GB limit), heavy status computation | wait; one UI tab; status-history buffer 240; size provenance (guide 3.7) |
| 11 | review of `nifi.properties`: Python switched off (`#nifi.python.command`) | 2.12 ships it commented out | set it when Python processors exist (guide 1.1) |
| 12 | 53 `Failed to synchronize ... with Flow Registry`, 2 orphaned FlowFiles | pre-existing: versions missing in the bucket, deleted queues | after the upgrade (guide Phase 6) |
| 13 | load balancing failed: sender `EOFException ... Protocol Version Acknowledgment`, receiver `peer not authenticated`, then `Peer Certificate Identities [<host>, <lb-name>] not authorized for Load Balancing` | 2.12 matches the sender certificate's **DNS** SANs against the node addresses; production addresses are IPs (the 2.12.0 migration notes require DNS host names for `nifi.cluster.node.address` / `load.balance.host` with TLS) | node certificates re-issued with the IP also as `DNS:<ip>` (`../certs/gen-nifi-certs.sh -r`), rolling restart; long term: host names as node addresses |

### On the test system

| Problem | Effect if missed | Handling |
|---|---|---|
| Python type `python.X` (M4) vs `X` (2.12) | processors load as ghosts | `patch-flow` before first start |
| `autoResumeState=false` also leaves services disabled | dependent processors invalid at verify | `verify` enables baseline services first |
| 2.12 renames legacy property keys | API scripts silently set ignored keys | prerequisite 13 |
| `/access/config` returns 401 on 2.12 | health checks report NiFi down | prerequisite 13 |
| Removed `nifi.properties` / `bootstrap.conf` keys | config drift | REVIEW lines in the stage report |

## 8. Test evidence

**Single node, 2026-10-02:** NiFi 2.0.0-M4 with GitLab CE OIDC, 50 test flows (165 processors, 130 FlowFiles held
in queues), NiFi Registry with 63 versions. Upgrade: verify 10/10, held FlowFiles byte-identical, 145 processors
resumed. Rollback: back on 2.0.0-M4 in 2 min 40 s, data identical. Registry → GitLab: 50/50 flows, 63 versions.

**Production, 3 nodes, December 2026:** the run hit the problems in §7 #4–#10. The cause of each was found during
the window and the fixes are now in the scripts and the guide. The release checksum check and the ZooKeeper backup
were skipped. Record the final outcome (verify/resume result, downtime) here once the run is closed.

**Still not exercised end to end:** the ZooKeeper backup hook, the pip-mirror setup for Python dependencies, and a
rollback on a multi-node cluster.
