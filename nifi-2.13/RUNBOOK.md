# Runbook — NiFi cluster upgrade 2.12.0 → 2.13.0

Target: the same 3-node RHEL 9 cluster that was upgraded from 2.0.0-M4 to 2.12.0 ([`../nifi-2.12/RUNBOOK.md`](../nifi-2.12/RUNBOOK.md)):
ZooKeeper on the nodes, systemd, `/data/soft/nifi/nifi-<version>` + symlink `current`, all data in
`/data/soft/nifi/nifi-data`. The operator checklist is [UPGRADE-GUIDE-RHEL9.md](UPGRADE-GUIDE-RHEL9.md).

> **Full stop, again.** NiFi does not support nodes of different versions in one cluster. All nodes stop, are
> backed up, switch and start together. **Downtime:** plan 1.5 hours for the production flow (~25,800 processors,
> 2–3 minutes per cluster start).

## 1. Files

The scripts in this folder are the 2.12 scripts with 2.13 defaults and checks; the design, the step list and the
safety rules are unchanged ([`../nifi-2.12/RUNBOOK.md` §2](../nifi-2.12/RUNBOOK.md#2-what-the-automation-does)).

| File | Purpose |
|---|---|
| `nifi-upgrade.sh` | orchestrator: `preflight`, `stage`, `upgrade`, `verify`, `resume`, `finalize`, `rollback`, `status`, `all` |
| `lib/nifi-node.sh`, `lib/nifi_api.py` | node agent, REST helper |
| `nifi-upgrade.conf.example` | `OLD_VERSION=2.12.0`, `NEW_VERSION=2.13.0`; easier: copy `../nifi-2.12/nifi-upgrade.conf` and change the versions (guide 3.2) |
| `local-test.conf` | single-host test configuration |
| `../certs/`, `../systemd/`, `../offline/` | shared: certificates, systemd units, offline bundle (`-v 2.13.0`) |

## 2. What is new compared with the 2.12 scripts

| Where | Change | Why |
|---|---|---|
| preflight | `WARN` when the flow uses `StandardPrivateKeyService` | 2.13 reads PEM private keys only as PKCS8 |
| preflight | `WARN` when the flow uses `RedisDistributedMapCacheClientService` | 2.13 uses Lua scripts: Redis ACL needs `EVAL`, `GET`, `SET` |
| preflight | `ok` / `INFO` that the local state directory is in the node backup | 2.13 writes local state in a format 2.12 cannot read; a rollback depends on the backup |
| preflight | with IP node addresses: checks that the node certificate carries `DNS:<ip>` | production problem in 2.12 (load balancing `not authorized`); see [`../nifi-2.12/RUNBOOK.md` §7 #13](../nifi-2.12/RUNBOOK.md#7-problems-found) |
| stage | custom `java.arg.*` keys from the old `bootstrap.conf` (keys the new file does not have) are carried and listed | hand-made JVM arguments survived 2.12 only as a `REVIEW` line |

## 3. Prerequisites

Everything from the 2.12 project stays in place (thread limits, `vm.max_map_count`, cluster timeouts, election
candidates, ZooKeeper under systemd, stable addresses, admin client certificate) — guide Phase 0 checks it.
For 2.13 in addition:

1. **Disk:** remove the 2.0.0-M4 release and its backups once 2.12.0 is stable; the 2.13 backup is as large as the
   2.12 one.
2. **Node backup is mandatory** (it always runs; don't remove the state directory from it): the only way back to
   2.12 after 2.13 has started is to restore `state/local`.
3. **PKCS8 keys** for `StandardPrivateKeyService`, **Redis ACL** for the Redis cache client (guide 1.3).
4. **Extra NARs** (Hadoop/Parquet) in version 2.13.0 (guide 1.1, 2.3, 4.3).
5. **Assets / uploaded NARs** not inside `nifi-2.12.0/` (guide 1.2).

Optional, as before: release SHA-512 check (`DIST_SHA512` / `.sha512`), ZooKeeper backup (`ZK_BACKUP_CMD`).

## 4. Procedure

```bash
cd nifi-2.13
cp ../nifi-2.12/nifi-upgrade.conf nifi-upgrade.conf     # then set OLD_VERSION, NEW_VERSION, DIST_ZIP (guide 3.2)
./nifi-upgrade.sh -c nifi-upgrade.conf preflight        # T-1 day
./nifi-upgrade.sh -c nifi-upgrade.conf stage            # + NARs (guide 4.3), review the report (4.4)

./nifi-upgrade.sh -c nifi-upgrade.conf upgrade          # window: ends with VERIFY PASSED, everything stopped
./nifi-upgrade.sh -c nifi-upgrade.conf resume
./nifi-upgrade.sh -c nifi-upgrade.conf finalize
```

Interrupted after the switch: fix, then `RUN_DIR=$PWD/runs/<date>-2.12.0-to-2.13.0 ./nifi-upgrade.sh -c nifi-upgrade.conf verify`
(then `resume`, `finalize`, same `RUN_DIR`).

## 5. Rollback

`./nifi-upgrade.sh -c nifi-upgrade.conf rollback` restores every node from its backup — repositories, flow, users,
**local state** — moves what 2.13 wrote to `*.failed-2.13.0-<ts>`, links back to `nifi-2.12.0` and starts.
Never switch the link back by hand without restoring the local state.

## 6. Problems found

Nothing yet — record what the test run and the production run hit here, as in
[`../nifi-2.12/RUNBOOK.md` §7](../nifi-2.12/RUNBOOK.md#7-problems-found).

| # | Symptom | Cause | Fix |
|---|---|---|---|
| | | | |

## 7. Test evidence

| Run | Date | Result |
|---|---|---|
| test environment | | |
| production | | |
