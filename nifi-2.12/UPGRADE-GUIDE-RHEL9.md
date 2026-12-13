# Step-by-step: offline upgrade of a 3-node NiFi cluster on RHEL 9 (2.0.0-M4 → 2.12.0)

This is the operator checklist. It follows the layout and settings of the production cluster this project was
built for, with **example addresses** — put your real ones in `nifi-upgrade.conf`, which git ignores. For what each
script step does internally, see [RUNBOOK.md](RUNBOOK.md).

| | Example used in this guide | How the production cluster is set up |
|---|---|---|
| Nodes | `nifi-01` `10.0.10.11`, `nifi-02` `10.0.10.12`, `nifi-03` `10.0.10.13` | RHEL 9, ~16 GB RAM each, **no internet access** |
| Node addresses | the IP | `nifi.web.https.host`, `nifi.cluster.node.address` and `nifi.remote.input.host` are the node's **IP**, so every node certificate must have its IP in the SAN |
| Ports | HTTPS `8001`, cluster protocol `11443`, load balancing `6342`, site-to-site `8021` | HTTP site-to-site also enabled (over 8001) |
| NiFi | 2.0.0-M4 → 2.12.0, systemd service `nifi`, layout in Phase 0 | heap `-Xms4g -Xmx8g` |
| ZooKeeper | 3 members **on the NiFi nodes**, client port 2181, connect string by IP | root node from `nifi.zookeeper.root.node` (example `/nifi-prod`; check yours, it is often not `/nifi`) |
| Users | GitLab OIDC (`email` claim), `managed-authorizer`, public name `nifi.example.com` behind a load balancer | admin client certificate for the scripts |
| Admin host | node 1 (runs `nifi-upgrade.sh` as user `nifi` with passwordless sudo) | a separate host works the same way |
| Flow size | — | ~25,800 processors, ~4,300 process groups, ~7,200 ports, 272 MB flow: **each node start takes 2–3 minutes** |

Two steps are **optional** and were **skipped in the production run**: checking the release zip against Apache's
SHA-512 (2.2) and backing up ZooKeeper (3.6). Each is marked where it appears, with what you give up by skipping it.

Java: NiFi 2.0.0-M4 already requires Java 21, so the nodes already have it. Step 3.2 checks it.

---

## Phase 0 — Install layout under `/data/soft/nifi` and the systemd unit

Do this once, before the upgrade project starts. The scripts assume this layout.

### 0.1 Target layout (same on every node)

```
/data/soft/nifi/                  install base                    (NIFI_BASE in nifi-upgrade.conf)
├── nifi-2.0.0-M4/                current release
├── nifi-2.12.0/                  added by "stage"
├── current -> nifi-2.0.0-M4      the active release              (NIFI_LINK) - "upgrade" switches it
├── .staging/                     release zip during stage
└── nifi-data/                    everything that must survive an upgrade or rollback
    ├── flow/                     flow.json.gz + archive/
    ├── flowfile_repository/  content_repository/  provenance_repository/  database_repository/
    ├── state/local/              local component state
    ├── auth/                     users.xml, authorizations.xml
    ├── python-extensions/        custom Python processors
    ├── work/python/              pip-installed processor dependencies (reused across versions)
    ├── logs/                     nifi-app.log, nifi-bootstrap.log, nifi-user.log  (set by the systemd unit)
    └── run/                      pid file                                          (set by the systemd unit)
/data/backups/nifi/               BACKUP_DIR - better on another disk if you have one
/data/soft/zookeeper/             ZooKeeper on the same node (systemd/ZOOKEEPER-SYSTEMD.md)
```

Nothing that holds data lives inside `nifi-<version>/`; `preflight` fails otherwise. Keystores and truststores may
stay in `conf/`, because `stage` copies them to the new version.

### 0.2 Paths in the NiFi configuration

In `/data/soft/nifi/current/conf/nifi.properties`:

```properties
nifi.flow.configuration.file=/data/soft/nifi/nifi-data/flow/flow.json.gz
nifi.flow.configuration.archive.dir=/data/soft/nifi/nifi-data/flow/archive/
nifi.database.directory=/data/soft/nifi/nifi-data/database_repository
nifi.flowfile.repository.directory=/data/soft/nifi/nifi-data/flowfile_repository
nifi.content.repository.directory.default=/data/soft/nifi/nifi-data/content_repository
nifi.provenance.repository.directory.default=/data/soft/nifi/nifi-data/provenance_repository
nifi.python.extensions.source.directory.default=/data/soft/nifi/nifi-data/python-extensions
nifi.python.working.directory=/data/soft/nifi/nifi-data/work/python
```

`conf/state-management.xml`, `local-provider`: `<property name="Directory">/data/soft/nifi/nifi-data/state/local</property>`

`conf/authorizers.xml`, file-user-group-provider and file-access-policy-provider:

```xml
<property name="Users File">/data/soft/nifi/nifi-data/auth/users.xml</property>
<property name="Authorizations File">/data/soft/nifi/nifi-data/auth/authorizations.xml</property>
```

2.12.0 adds three keys whose defaults are **inside** the install directory: `nifi.nar.persistence.provider.properties.directory=./nar_repository`,
`nifi.asset.manager.properties.directory=./assets` and `nifi.connector.asset.manager.properties.directory=./connector_assets`.
They only hold NARs uploaded through the UI and parameter-context assets. If you start using those, point them to
`/data/soft/nifi/nifi-data/...` so the next upgrade keeps them.

### 0.3 Move the data of the running M4 install into `nifi-data` (one-time, short downtime)

Do this as its own change, **before** the upgrade window. Only the data moves; on the same filesystem it is instant.

1. **Record the current paths** on every node:
   ```bash
   cd /data/soft/nifi/nifi-2.0.0-M4
   grep -E '^nifi\.(flow\.configuration\.(file|archive\.dir)|database\.directory|(flowfile|content|provenance)\.repository\.directory|python\.(extensions\.source\.directory\.default|working\.directory))' conf/nifi.properties
   grep -E 'name="(Directory|Users File|Authorizations File)"' conf/state-management.xml conf/authorizers.xml
   systemctl cat nifi | grep -E 'ExecStart|WorkingDirectory|User='
   ```
   A path that is already absolute and outside `nifi-2.0.0-M4` can stay; leave it out of step 3.
2. **Stop all three nodes** (`sudo systemctl stop nifi`); wait until `pgrep -u nifi -f org.apache.nifi` prints nothing.
3. **On every node**, back up the config, then move the data:
   ```bash
   cd /data/soft/nifi/nifi-2.0.0-M4
   sudo cp -a conf conf.bak-before-nifi-data
   sudo cp -p /etc/systemd/system/nifi.service /etc/systemd/system/nifi.service.bak-before-nifi-data 2>/dev/null || true
   N=/data/soft/nifi/nifi-data
   sudo mkdir -p $N/{flow,state,auth,work,logs,run} /data/backups/nifi
   for d in flowfile_repository content_repository provenance_repository database_repository; do
     [ -d "$d" ] && sudo mv "$d" $N/
   done
   sudo mv conf/flow.json.gz $N/flow/ ; [ -d conf/archive ] && sudo mv conf/archive $N/flow/archive
   [ -d state/local ] && sudo mv state/local $N/state/local
   for f in users.xml authorizations.xml; do [ -f conf/$f ] && sudo mv conf/$f $N/auth/; done
   if [ -d python/extensions ]; then sudo mv python/extensions $N/python-extensions; else sudo mkdir -p $N/python-extensions; fi
   [ -d work/python ] && sudo mv work/python $N/work/python
   sudo ln -sfn /data/soft/nifi/nifi-2.0.0-M4 /data/soft/nifi/current   # label it in 0.4 before starting NiFi
   sudo chown -R nifi:nifi /data/soft/nifi /data/backups/nifi
   ```
4. **Edit the paths** from 0.2 on every node.
5. **Install the systemd unit** (0.5) and **label for SELinux** (0.4).
6. **Start all three nodes** and check that all are connected and the queues show the same counts as before:
   ```bash
   curl -s --cacert ca.crt --cert admin.crt --key admin.key https://10.0.10.11:8001/nifi-api/controller/cluster | grep -o '"status":"[A-Z]*"'
   ```

**To undo:** stop all nodes, move the directories back, restore `conf.bak-before-nifi-data` and the unit backup,
`systemctl daemon-reload`, start.

### 0.4 SELinux (RHEL 9, enforcing)

systemd (`init_t`) may neither read the `current` symlink nor execute `nifi.sh` while they carry the generic label
`default_t`. The service then fails with `status=203/EXEC` and `Failed to locate executable
/data/soft/nifi/current/bin/nifi.sh: Permission denied`; the audit log shows `denied { read } ... name="current"
... tclass=lnk_file`. Label both:

```bash
sudo semanage fcontext -a -t bin_t '/data/soft/nifi/nifi-[^/]+/bin(/.*)?'
sudo semanage fcontext -a -f l -t bin_t '/data/soft/nifi/current'
sudo restorecon -Rv /data/soft/nifi
ls -Z /data/soft/nifi/current/bin/nifi.sh ; ls -dZ /data/soft/nifi/current      # both ...:bin_t:...
```

A symlink created later (`ln -sfn`) gets the directory's label again: run `sudo restorecon /data/soft/nifi/current`
after every manual re-link. `nifi-upgrade.sh` does this itself on `switch` and `rollback`, and `preflight` fails when
a label is wrong. After a start, `sudo ausearch -m avc,user_avc -ts recent` should be empty (don't `grep nifi`: the
denial only says `name="current"`). ZooKeeper under `/data` needs the same rule:
[ZOOKEEPER-SYSTEMD.md §3](../systemd/ZOOKEEPER-SYSTEMD.md).

### 0.5 Install the systemd unit and the OS limits

```bash
sudo cp ../systemd/nifi.service /etc/systemd/system/nifi.service
ls -d /usr/lib/jvm/*21*               # adjust JAVA_HOME in the unit if Java 21 lives elsewhere
sudo systemctl daemon-reload && sudo systemctl enable nifi
echo 'vm.max_map_count=1048576' | sudo tee /etc/sysctl.d/90-nifi.conf && sudo sysctl -p /etc/sysctl.d/90-nifi.conf
```

| Unit setting | Why |
|---|---|
| `ExecStart=/data/soft/nifi/current/bin/nifi.sh run` | always runs the release the symlink points to; upgrade and rollback never touch the unit |
| `NIFI_OVERRIDE_NIFIENV=true`, `NIFI_LOG_DIR`, `NIFI_PID_DIR` | logs and pid in `nifi-data`, unchanged across releases |
| `KillMode=mixed`, `TimeoutStopSec=600` | clean shutdown (repositories flushed), never a quick SIGKILL |
| `Restart=on-failure`, `StartLimitBurst=5` in 15 min | restarts after a crash, gives up on a persistent fault |
| `LimitNPROC=infinity`, `TasksMax=infinity`, `LimitNOFILE=1048576` | systemd ignores `/etc/security/limits.conf`, and `LimitNPROC` counts every **thread** of the `nifi` user |

**Why the limits matter (production):** the old unit had `LimitNPROC=10000`, `LimitNOFILE=50000` and the OS default
`vm.max_map_count=65530`. 2.12.0 starts one rebalancing task per load-balanced queue at the end of startup; with this
flow every node failed there with `OutOfMemoryError: unable to create native thread`, systemd restarted it, the
cluster waited 5 minutes for a flow election, and the loop repeated for an hour. It is not a heap problem.

**A node that already runs an older unit** gets the limits from a drop-in, without replacing the unit:

```bash
sudo mkdir -p /etc/systemd/system/nifi.service.d
printf '[Service]\nLimitNPROC=infinity\nLimitNOFILE=1048576\nTasksMax=infinity\n' | sudo tee /etc/systemd/system/nifi.service.d/limits.conf
sudo systemctl daemon-reload
systemctl show nifi -p LimitNPROC -p LimitNOFILE -p TasksMax -p DropInPaths   # infinity / 1048576 / infinity / .../limits.conf
```

The new values apply at the next start of NiFi. `nifi-upgrade.sh` backs up the unit and never changes it.

---

## Phase 1 — Facts to collect (one node, read-only)

### 1.1 Python processors?

```bash
sudo zcat /data/soft/nifi/nifi-data/flow/flow.json.gz | grep -c '"artifact":"python-extensions"'
grep -E '^#?nifi\.python\.command=' /data/soft/nifi/current/conf/nifi.properties
```

- **0** → no Python processors; skip every "Python" step.
- **More than 0** → NiFi 2.12 runs them only on Python 3.10–3.12 (RHEL 9's `python3` is 3.9), and only when
  `nifi.python.command` is set. **A commented-out `#nifi.python.command` switches Python off completely**: the
  processors load as ghosts. Install `python3.12` (3.3) and set `nifi.python.command=python3.12`.

### 1.2 (Python only) Extra packages?

```bash
D=/data/soft/nifi/nifi-data/python-extensions
sudo find "$D" -name requirements.txt ; sudo grep -rlE '^\s*dependencies\s*=' --include='*.py' "$D"
```

Nothing found → NiFi needs no packages.

### 1.3 Settings you will need

```bash
P=/data/soft/nifi/current/conf/nifi.properties
grep -E '^nifi\.(web\.https\.(host|port)|web\.proxy\.host|cluster\.node\.(address|protocol\.port|connection\.timeout|read\.timeout)|cluster\.flow\.election\.max\.(candidates|wait\.time)|cluster\.load\.balance\.port|remote\.input\.(host|socket\.port)|zookeeper\.(connect\.string|root\.node)|python\.command|components\.status\.repository\.buffer\.size|provenance\.repository\.max\.storage\.(size|time)|security\.user\.login\.identity\.provider)=' $P
grep -iE 'Connect String|Root Node' /data/soft/nifi/current/conf/state-management.xml
grep -E '^java\.arg\..*-Xm[sx]' /data/soft/nifi/current/conf/bootstrap.conf
df -h /data /data/backups ; free -g ; command -v zstd || echo "no zstd -> BACKUP_COMPRESS=gzip"
```

Write the values down; Phase 3.7 tunes several of them.

### 1.4 Extra NARs that are not in the 2.12.0 zip

The standard `nifi-2.12.0-bin.zip` lacks the Hadoop group (built only with the `include-hadoop` profile):

```bash
ls /data/soft/nifi/nifi-2.0.0-M4/{lib,extensions} 2>/dev/null | grep -E 'hadoop|parquet|kudu|hive|iceberg' | sort -u
```

| M4 NAR | 2.12.0 | Action |
|---|---|---|
| `nifi-hadoop-libraries-nar` | `nifi-hadoop-libraries-nar-2.12.0.nar` | add (the Hadoop and Parquet NARs depend on it) |
| `nifi-hadoop-nar` | `nifi-hadoop-nar-2.12.0.nar` | add (HDFS processors) |
| `nifi-parquet-nar` | `nifi-parquet-nar-2.12.0.nar` | add |
| `nifi-hadoop-dbcp-service-nar` | `nifi-hadoop-dbcp-service-nar-2.12.0.nar` | add if present |
| `nifi-kudu-nar` | **none** (removed after 2.0.0-M4) | replace Kudu in the flows **before** the upgrade |
| NARs you built yourself | — | rebuild against 2.12.0 |

Iceberg, AWS, Azure, GCP, Kafka and Avro NARs are in the 2.12.0 zip. Kudu check:
`sudo zcat /data/soft/nifi/nifi-data/flow/flow.json.gz | grep -o '"type":"[^"]*[Kk]udu[^"]*"' | sort | uniq -c`
(no output = drop it). Never copy **M4** NARs into 2.12.0 (`COPY_CUSTOM_NARS=no`).

---

## Phase 2 — Bring the release zip and the project into the network

### 2.1 What goes to the admin host

```
/data/docs/nifi-upgrade/                  this repository (git clone or copy); run everything from nifi-2.12/
/data/docs/nifi-dist/nifi-2.12.0-bin.zip  the release zip
/data/docs/nifi-dist/nars-2.12.0/         only if step 1.4 found Hadoop/Parquet NARs (step 2.3)
```

`../offline/prepare-offline-bundle.sh -v 2.12.0` is optional: it is only needed for the python3.12 RPMs and the pip wheels
(steps 3.3 and 3.4).

### 2.2 (optional) Check the zip against Apache — skipped in production

On the machine where you downloaded it:

```bash
curl -fsSLO https://downloads.apache.org/nifi/2.12.0/nifi-2.12.0-bin.zip.sha512
sha512sum nifi-2.12.0-bin.zip | awk '{print $1}' | diff - <(awk '{print $1}' nifi-2.12.0-bin.zip.sha512) && echo SHA-512 OK
```

Copy the `.sha512` file next to the zip on the admin host and `nifi-upgrade.sh` checks it automatically, or paste
the value into `DIST_SHA512`. **If you skip it** (no `.sha512` file, `DIST_SHA512` empty — the production run),
the script only checks that each node received an intact copy, not that the zip is the genuine Apache release;
it logs `release checksum check skipped`. Get the zip from an Apache mirror over HTTPS in that case.

### 2.3 The extra 2.12.0 NARs (only if step 1.4 found any)

On a machine with internet, from Maven Central, each checked against its published `.sha1`:

```bash
mkdir -p nars-2.12.0 && cd nars-2.12.0
for a in nifi-hadoop-libraries-nar nifi-hadoop-nar nifi-parquet-nar; do   # + nifi-hadoop-dbcp-service-nar if needed
  u=https://repo1.maven.org/maven2/org/apache/nifi/$a/2.12.0/$a-2.12.0.nar
  curl -fLO "$u" && curl -fsL "$u.sha1" | awk -v f="$a-2.12.0.nar" '{print $1"  "f}' | sha1sum -c - || echo "FAILED: $a"
done
sha256sum *.nar > SHA256SUMS
```

---

## Phase 3 — Prepare the admin host and the nodes (no downtime)

### 3.1 Line endings

Files edited or copied through Windows get CRLF line endings, and bash fails with `set: pipefail\r: invalid option
name`. `nifi-upgrade.sh` refuses to run and names the files. Fix:

```bash
sed -i 's/\r$//' nifi-upgrade.sh nifi-upgrade.conf lib/*.sh lib/*.py
```

### 3.2 SSH, sudo and Java on every node

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  echo "== $n"; ssh -o BatchMode=yes nifi@$n 'sudo -n true &&
    J=$(systemctl show -p Environment nifi | grep -o "JAVA_HOME=[^ ]*" | cut -d= -f2) &&
    echo "JAVA_HOME=$J" && sudo -u nifi "$J/bin/java" -version 2>&1 | head -1'
done
```

Every node must print `21.x`. This checks the Java of the service (`JAVA_HOME` in the unit), not the system default:
a plain `java -version` may show 11, which NiFi never uses.

### 3.3 (Python only) Python 3.12 on every node

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  scp -r $B/rpms nifi@$n:/tmp/py312-rpms
  ssh nifi@$n 'sudo dnf install -y --disablerepo="*" /tmp/py312-rpms/*.rpm && python3.12 --version && rm -rf /tmp/py312-rpms
               sudo sed -i "s/^#\?nifi.python.command=.*/nifi.python.command=python3.12/" /data/soft/nifi/current/conf/nifi.properties'
done
```

(`$B` = the unpacked offline bundle, or any internal mirror of the python3.12 RPMs.) `stage` carries the setting into 2.12.0.

### 3.4 (Python with dependencies only) Local package source

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  scp -r $B/wheels nifi@$n:/tmp/wheels
  ssh nifi@$n 'sudo mkdir -p /data/soft/nifi-wheels && sudo cp /tmp/wheels/*.whl /data/soft/nifi-wheels/ && rm -rf /tmp/wheels &&
               printf "[global]\nno-index = true\nfind-links = /data/soft/nifi-wheels\n" | sudo tee /etc/pip.conf'
done
```

### 3.5 API credentials for the scripts

OIDC logins can't be scripted, so the scripts use an **admin client certificate**: an existing one, or one from
[`../certs/gen-nifi-certs.sh`](../certs/gen-nifi-certs.sh) added as a user with the admin's policies
([certs/NIFI-TLS.md](../certs/NIFI-TLS.md) §4–6). Test:

```bash
curl -s --cacert ca.crt --cert admin.crt --key admin.key https://10.0.10.11:8001/nifi-api/flow/current-user | grep -o '"identity":"[^"]*"'
```

### 3.6 Write the configuration

```bash
cd /data/docs/nifi-upgrade/nifi-2.12 && cp nifi-upgrade.conf.example nifi-upgrade.conf
```

The example already mirrors the production layout; change the addresses and paths:

```bash
NODES="10.0.10.11 10.0.10.12 10.0.10.13"
SSH_USER=nifi
NIFI_API_URL=https://10.0.10.11:8001/nifi-api     # an address that is in that node's certificate SAN
DIST_ZIP=/data/docs/nifi-dist/nifi-2.12.0-bin.zip
DIST_SHA512=                                      # empty + no .sha512 file = release check skipped (2.2)
BACKUP_DIR=/data/backups/nifi
BACKUP_COMPRESS=gzip
ZK_BACKUP_CMD=                                    # empty = ZooKeeper backup skipped (see below)
NIFI_CA_CERT=... NIFI_CLIENT_CERT=... NIFI_CLIENT_KEY=...
```

**ZooKeeper backup (optional — skipped in production).** Cluster-scope component state (the positions of List*/
Query* processors in cluster scope) and the election entries live in ZooKeeper under `nifi.zookeeper.root.node`,
not in the node backups. With `ZK_BACKUP_CMD` empty the script logs `ZooKeeper backup skipped` and a rollback
restores node data only; those processors may then re-list or skip data. To take one, ZooKeeper runs on the nodes,
so a copy of one member's data directory, taken while NiFi is stopped, is enough:

```bash
ZK_BACKUP_CMD='ssh nifi@10.0.10.11 "sudo tar -czf /data/backups/zk-pre-nifi-2.12.0.tgz -C /data/soft/zookeeper/zk-data data datalog"'
```

### 3.7 Tune the cluster for a large flow — before `stage`

These changes all come from problems in the production run. Make them in the **running 2.0.0-M4** config on every
node and restart the nodes **one at a time** (wait for `CONNECTED` before the next). `stage` then carries them into
2.12.0, and the old version profits too.

| Setting (`nifi.properties`) | Production before | Set | Why |
|---|---|---|---|
| `nifi.cluster.node.connection.timeout`, `nifi.cluster.node.read.timeout` | `5 secs` | `30 secs` (max `60 secs`) | the node that receives a UI/API request waits this long for the other nodes; with this flow listings took longer → `500 SocketTimeoutException`, `record failed`, UI errors. Above 60 s the scripts' own 120 s client timeout hits first |
| `nifi.cluster.flow.election.max.candidates` | empty | `3` (the node count) | otherwise every cluster start waits the full `max.wait.time` (5 min) for the flow election |
| `nifi.components.status.repository.buffer.size` | `1440` | `240` | 24 h of 1-minute status snapshots for ~40,000 components costs heap and CPU; 240 keeps 4 h |
| `nifi.python.command` | commented out | `python3.12` (only with Python processors) | commented out = Python processors become ghosts |
| `nifi.provenance.repository.max.storage.size` / `.time` | `10 GB` / `30 days` | size the disk for it, or shorter time | the repository was above its limit after the start; one thread ran at 100 % CPU for hours cleaning and re-indexing |
| `nifi.web.proxy.host` | public name only | public name, plus `host:port` of any name users type directly | otherwise direct access by name fails with "invalid host header" |

```bash
F=/data/soft/nifi/current/conf/nifi.properties
sudo sed -i -E 's/^(nifi\.cluster\.node\.(connection|read)\.timeout)=.*/\1=30 secs/;
                s/^nifi\.cluster\.flow\.election\.max\.candidates=.*/nifi.cluster.flow.election.max.candidates=3/;
                s/^nifi\.components\.status\.repository\.buffer\.size=.*/nifi.components.status.repository.buffer.size=240/' $F
grep -nE '^nifi\.(cluster\.node\.(connection|read)\.timeout|cluster\.flow\.election\.max\.candidates|components\.status\.repository\.buffer\.size)=' $F
```

Every key must appear exactly once (`grep -n`), with a unit NiFi understands (`30 secs`, not `30` or `30s`).

**Also before the window:**

- **Limits on every node** (0.5): `systemctl show nifi -p LimitNPROC -p TasksMax` → `infinity`, and
  `sysctl vm.max_map_count` → `1048576`. `preflight` warns otherwise.
- **Memory:** with 16 GB RAM, `-Xmx8g` (at most `10g`) leaves room for thread stacks, ZooKeeper (1 GB heap) and
  the OS. Don't give the heap almost all of the RAM.
- **ZooKeeper healthy and addressed by IP:** on each node `echo srvr | timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/2181; cat >&3; cat <&3' | grep Mode`
  → one `leader`, two `follower`. `zoo.cfg` `server.N=` lines should use IPs (with `quorumListenOnAllIPs=true`),
  so a hostname change can't break the ensemble. Run it under systemd: [ZOOKEEPER-SYSTEMD.md](../systemd/ZOOKEEPER-SYSTEMD.md).
- **One ZooKeeper root:** `nifi.zookeeper.root.node` and the `Root Node` of the `zk-provider` in
  `state-management.xml` must be the same on all nodes (`preflight` prints both). Use that root in every `zkCli.sh`
  command — not `/nifi` unless that is really your root.
- **No hostname or IP changes during the project.** In production the hosts were renamed during the window; the
  coordinator kept announcing the old name, and every heartbeat failed with `No subject alternative DNS name
  matching <old-name>` (Phase 8). Rename as a separate change, before or after.

---

## Phase 4 — Preflight and stage (the day before, no downtime)

### 4.1 Preflight (read-only)

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf preflight          # add -z /path/nifi-2.12.0-bin.zip if DIST_ZIP is not set
```

It must end with `PREFLIGHT PASSED`. Per-node details: `runs/<date>-2.0.0-M4-to-2.12.0/<node>.preflight.log`.

| Line | Meaning / action |
|---|---|
| `ok   java 21 (..., from systemd unit)` | — |
| `FAIL data path inside install dir` | externalize it first (0.3) |
| `FAIL SELinux ... is default_t` | 0.4 |
| `WARN nifi LimitNPROC=10000 (< 65536)` / `WARN vm.max_map_count=65530` | 0.5 — **fix before the window**; this is what crashed production |
| `WARN nifi.cluster.node.read.timeout=5 secs (< 30 secs)` | 3.7 |
| `WARN nifi.cluster.flow.election.max.candidates is empty` | 3.7 |
| `INFO ZK roots: election /nifi-prod ..., cluster state /nifi-prod ...` | both must be equal, and equal on all nodes |
| `release checksum check skipped` / `SHA-512 matches` | 2.2 |
| `FAIL flow uses Python processors but nifi.python.command=python3 is Python 3.9` | 3.3 |
| `INFO flow contains Python processors typed 'python.<Name>'` | expected; fixed during the upgrade |
| `cluster healthy: 2.0.0-M4, 3 nodes connected` | — |

### 4.2 Stage

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf stage
```

Copies the zip to each node (skipped where an identical copy exists), checks the copy, unpacks
`/data/soft/nifi/nifi-2.12.0` and carries the configuration over. The running cluster is not touched.

### 4.3 Extra NARs into 2.12.0 (only if step 1.4 found any)

```bash
cd /data/docs/nifi-dist/nars-2.12.0 && sha256sum -c SHA256SUMS
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  scp *.nar SHA256SUMS nifi@$n:/tmp/ &&
  ssh nifi@$n 'cd /tmp && sha256sum -c --quiet SHA256SUMS &&
    sudo install -o nifi -g nifi -m 644 /tmp/nifi-*-2.12.0.nar /data/soft/nifi/nifi-2.12.0/extensions/ &&
    rm -f /tmp/nifi-*-2.12.0.nar /tmp/SHA256SUMS && ls -l /data/soft/nifi/nifi-2.12.0/extensions/'
done
```

A re-stage with `FORCE_RESTAGE=yes` rebuilds `nifi-2.12.0` from the zip: repeat this step afterwards.

### 4.4 Review the stage report and the staged config

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do
  echo "== $n"; ssh nifi@$n 'grep -E "^(REVIEW|bootstrap)" /data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt
    grep -nE "^nifi\.(cluster\.node\.(connection|read)\.timeout|cluster\.flow\.election\.max\.candidates|python\.command|zookeeper\.root\.node|web\.https\.(host|port))=" /data/soft/nifi/nifi-2.12.0/conf/nifi.properties'
done
```

Harmless `REVIEW` lines on a stock config: removed properties `nifi.cluster.protocol.is.secure`,
`nifi.content.viewer.url`, `nifi.documentation.working.directory`, `nifi.listener.bootstrap.port`; bootstrap keys
`java=java`, `nifi.bootstrap.listen.port`; custom `logback.xml`. The staged values must match 3.7.

### 4.5 SELinux (only if enforcing)

```bash
for n in 10.0.10.11 10.0.10.12 10.0.10.13; do ssh nifi@$n 'sudo restorecon -R /data/soft/nifi/nifi-2.12.0; ls -Z /data/soft/nifi/nifi-2.12.0/bin/nifi.sh'; done
```

---

## Phase 5 — The maintenance window

Budget **2 hours** for a flow of this size; each cluster start alone takes 2–3 minutes plus the flow election.

| # | Do | Command | Continue only if |
|---|---|---|---|
| 5.1 | Re-run preflight | `./nifi-upgrade.sh -c nifi-upgrade.conf preflight` | `PREFLIGHT PASSED`, no limit/timeout `WARN` |
| 5.2 | Upgrade (type `yes`) | `./nifi-upgrade.sh -c nifi-upgrade.conf upgrade` | ends with `VERIFY PASSED` |
| 5.3 | Smoke test, components still stopped | one UI tab: log in, open process groups, bulletins, list a queue | no errors |
| 5.4 | Resume | `./nifi-upgrade.sh -c nifi-upgrade.conf resume` | `not running: none` |
| 5.5 | Watch 30 min | queues, bulletins, heap, `top` on each node, `nifi-app.log`, `df -h /data` | normal |
| 5.6 | Finalize | `./nifi-upgrade.sh -c nifi-upgrade.conf finalize` | `finalize ok` ×3 |

What 5.2 prints:

```
recorded .../pre-upgrade.json: NiFi 2.0.0-M4, nodes=3, processors=..., queued=N FlowFiles / B bytes
  (slow cluster answer ... retry 1 in 15 s)            <- normal on a large flow
stopping X source processors ... queues settled at N FlowFiles
  [10.0.10.11] stop ok      (and .12, .13)
ZooKeeper backup skipped (ZK_BACKUP_CMD empty) ...    <- or "ZooKeeper backup: ..."
  [10.0.10.11] backup ok    patch-flow ok    switch ok    start ok
cluster: 3/3 nodes connected
PASS ... controller services enabled / queued data preserved / no ghost components / ... 
VERIFY PASSED - components are still stopped
```

**If 5.2 stops after the switch** (`cluster did not come up`, `VERIFY FAILED`, or you abort it), nothing has been
resumed. Fix the cause (Phase 8), make sure all 3 nodes are `CONNECTED`, then continue **in the same run
directory**, so the recorded baseline is used:

```bash
export RUN_DIR=$PWD/runs/<date>-2.0.0-M4-to-2.12.0
./nifi-upgrade.sh -c nifi-upgrade.conf verify      # then resume, finalize - all with the same RUN_DIR
```

Don't run `resume` while verify fails. Expected and acceptable `FAIL` lines after manual fixes: node count, if
old node entries are still listed (delete them in the Cluster dialog), and users, if you added identities.

---

## Phase 6 — After the upgrade

1. **Monitoring:** `/nifi-api/access/config` now answers 401; use `/nifi-api/flow/about` with credentials or a TCP check.
2. **API scripts:** 2.12 renames many legacy property keys (e.g. `generate-ff-custom-text` → `Custom Text`).
3. **Flow Registry:** `Failed to synchronize ... with Flow Registry` for versioned groups whose version is missing
   from the bucket (production: 53). Check the registry client URL and the node identities in NiFi Registry, then
   commit or re-import those groups. Registry itself needs no restart for the upgrade.
4. **Orphaned FlowFiles** (`retain.orphaned.flowfiles=true`): a few FlowFiles whose queues no longer exist are kept
   and logged; review and drop them.
5. **Load balancing:** with ~7,200 ports, keep load balancing only on connections that need it — fewer threads
   and a faster start.
6. **Login:** `nifi.security.user.login.identity.provider=single-user-provider` next to OIDC is an unused second
   login; empty it if everyone uses GitLab.
7. **Registry → GitLab** (optional, later): [RUNBOOK.md §6](RUNBOOK.md#6-nifi-registry--gitlab-flow-registry-client-after-the-upgrade).
8. **Clean up after 1–2 weeks:** `sudo rm -rf /data/soft/nifi/nifi-2.0.0-M4 /data/soft/nifi/.staging` and old
   backups. Move ZooKeeper to systemd if it still runs from `zkServer.sh` (a manual start does not survive a reboot).

## Phase 7 — Rollback

Trigger: nodes don't connect, verify fails and can't be fixed in the window, or data problems after resume.

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf rollback        # type 'yes'; same RUN_DIR as the upgrade
```

Per node: stop NiFi, move the data 2.12 touched to `*.failed-2.12.0-<time>`, restore the backup (checksum
verified), point the link back to 2.0.0-M4, start; then the components that ran before are restarted. 2.0.0-M4 ran
this flow before, so a rollback is the safe exit when time runs out.

Not undone: data already delivered by 2.12, commits pushed to a registry, and — with the ZooKeeper backup
skipped — cluster-scope state that 2.12 changed in ZooKeeper.

## Phase 8 — Troubleshooting (everything seen in the production run)

| Symptom | Cause | Fix |
|---|---|---|
| `status=203/EXEC ... Permission denied` | SELinux label of `current` or `nifi.sh` | 0.4 |
| `set: pipefail\r: invalid option name` | CRLF line endings | 3.1 |
| preflight: Java 11 | `java` on PATH instead of the unit's `JAVA_HOME` | fixed in preflight; check 3.2 |
| `ABORT: record failed`, `500 java.net.SocketTimeoutException: timeout` | the receiving node waited longer than `nifi.cluster.node.read.timeout` for the others (default 5 s) | 3.7 timeouts. The scripts retry slow reads (`TIMEOUT_RETRIES`), list services one group at a time, and fall back to fetching a group's services one by one; a service that never answers is printed as `ERROR these controller services do not answer` (check what it connects to). `record` runs before anything is stopped: re-run `upgrade` |
| `409 The Flow Controller is initializing the Data Flow` | node still loading the flow | the scripts wait (`READY_TIMEOUT`); just slow |
| Nodes crash at the end of startup: `OutOfMemoryError: unable to create native thread` at `submitRebalanceTask`, restart loop | `LimitNPROC`/`TasksMax` too low or `vm.max_map_count` 65530 | stop all nodes, 0.5 drop-in + sysctl, start all nodes together |
| `Cluster is still voting ... Election will complete in 299 seconds` | `flow.election.max.candidates` empty | 3.7 |
| Heartbeats fail: `SSLHandshakeException: No subject alternative DNS name matching <old-name>` | hosts renamed; the coordinator entry in ZooKeeper (or a config) still has the old name | stop NiFi on all nodes; check no old JVM runs (`pgrep -af org.apache.nifi`); fix `zoo.cfg` `server.N` (IPs) and restart ZooKeeper one member at a time; with NiFi stopped everywhere: `zkCli.sh -server 127.0.0.1:2181 deleteall <zk-root>/leaders` (only `leaders`, never `components`); start NiFi |
| UI: `WebClientServiceException: Request execution failed ... /flow/process-groups/root/status`, `HttpTimeoutException: request timed out` | one node answers slower than the cluster read timeout | `top -H -p <pid>`: `Provenance Repo…` busy = provenance cleanup (ends by itself, 3.7); `GC Thread`/`G1` busy = heap; else load after start. Keep one UI tab open; timeouts up to 60 s |
| One thread `Provenance Repo…` at 100 % CPU for hours | provenance above `max.storage.size`, cleanup/re-index | wait; size the disk or shorten `max.storage.time` |
| `Untrusted proxy` / `Authentication Proxy Server not trusted` | node identity (certificate DN) lacks `/proxy` write | add node users + policies, identical `users.xml`/`authorizations.xml` on all nodes (NIFI-TLS.md 6.3) |
| Load balancing fails: sender `EOFException ... when expecting a Protocol Version Acknowledgment`; receiver `Peer Certificate Identities [...] not authorized for Load Balancing` | the receiver matches the sender certificate's **DNS** SANs against the node addresses, and the addresses are IPs. The 2.12.0 migration notes require DNS host names for `nifi.cluster.node.address` / `nifi.cluster.load.balance.host` with TLS | re-issue the node certificates with `../certs/gen-nifi-certs.sh -r` (same `-s` subject and `-n` names; adds `DNS:<ip>`), new keystore + password per node, restart one node at a time. Long term: host names as node addresses, as a separate change |
| Python processors are ghosts after the upgrade | `nifi.python.command` commented out, or Python < 3.10 | 1.1 / 3.3, restart |
| Ghost components from Hadoop/Parquet | NAR missing in `nifi-2.12.0/extensions/` | 4.3 |

| Where | What |
|---|---|
| `runs/<date>-2.0.0-M4-to-2.12.0/upgrade.log` | everything the orchestrator did |
| `runs/.../<node>.<step>.log` | node-side output of each step |
| `runs/.../baseline.json`, `baseline.post.json` | recorded before / found after |
| node: `/data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt` | configuration carry-over |
| node: `/data/soft/nifi/nifi-data/logs/nifi-app.log`, `journalctl -u nifi` | startup, cluster join, crashes |

Useful on a node while it starts: `ps -o nlwp= -p $(pgrep -u nifi -f org.apache.nifi.NiFi | tail -1)` (threads),
`top -H -b -n1 -p <pid> | head -25` (busiest threads by name).
