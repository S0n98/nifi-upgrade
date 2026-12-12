# Step-by-step: offline upgrade of a 3-node NiFi cluster on RHEL 9 (2.0.0-M4 → 2.12.0)

Environment assumed by this guide:

| | |
|---|---|
| Nodes | `10.0.178.10`, `10.0.178.11`, `10.0.178.12` — RHEL 9, python3, unzip and curl installed, **no internet access** |
| NiFi now | 2.0.0-M4, systemd service `nifi`, installed under `/data` as described in Phase 0 |
| ZooKeeper | external |
| Admin host | a RHEL 9 machine inside the network, with SSH to the nodes (user with passwordless sudo) |
| Transfer host | any machine **with** internet access (ideally RHEL 9), used only to build the offline bundle |

Java: NiFi 2.0.0-M4 already requires Java 21, so the nodes already have the right Java and the bundle does not
include it. Step 3.2 checks this.

For background on what each script step does, see [RUNBOOK.md](RUNBOOK.md). This guide is the operator checklist.

---

## Phase 0 — Install layout under `/data/soft/nifi` and the systemd unit

Do this once, before the upgrade project starts. The scripts and every later phase assume this layout. Today
NiFi 2.0.0-M4 is installed in `/data/soft/nifi/nifi-2.0.0-M4`. Phase 0 adds `/data/soft/nifi/nifi-data` (all data)
and `/data/soft/nifi/current` (the symlink the service runs from).

### 0.1 Target layout (same on every node)

```
/data/soft/nifi/                  install base                    (NIFI_BASE in nifi-upgrade.conf)
├── nifi-2.0.0-M4/                current release (already there)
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
```

Nothing that holds data lives inside `nifi-<version>/`. That is what lets the upgrade switch only the symlink, and
`preflight` fails otherwise. `nifi-data/` sits next to the releases, not inside one, so it is never touched when a
release is added, switched or removed. Keystores and truststores may stay in `conf/`, because `stage` copies them to
the new version.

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

In `conf/state-management.xml`, inside the `local-provider` block:

```xml
<property name="Directory">/data/soft/nifi/nifi-data/state/local</property>
```

In `conf/authorizers.xml`, file-user-group-provider and file-access-policy-provider:

```xml
<property name="Users File">/data/soft/nifi/nifi-data/auth/users.xml</property>
<property name="Authorizations File">/data/soft/nifi/nifi-data/auth/authorizations.xml</property>
```

### 0.3 Move the data of the running M4 install into `nifi-data` (one-time, short downtime)

Do this as its own change, **before** the upgrade window, and check the cluster afterwards. The release directory
stays where it is. Only the data moves out of it, which is instant on the same filesystem.

1. **Record the current paths** on every node. With default settings they are relative (`./...`), so they live
   inside `/data/soft/nifi/nifi-2.0.0-M4`:
   ```bash
   cd /data/soft/nifi/nifi-2.0.0-M4
   grep -E '^nifi\.(flow\.configuration\.(file|archive\.dir)|database\.directory|(flowfile|content|provenance)\.repository\.directory|python\.(extensions\.source\.directory\.default|working\.directory))' conf/nifi.properties
   grep -E 'name="(Directory|Users File|Authorizations File)"' conf/state-management.xml conf/authorizers.xml
   systemctl cat nifi | grep -E 'ExecStart|WorkingDirectory|User='
   ```
   Any path that is already absolute and outside `nifi-2.0.0-M4` can stay where it is. Leave it out of step 3.
2. **Stop all three nodes** (`sudo systemctl stop nifi`). Wait until `pgrep -u nifi -f org.apache.nifi` prints
   nothing on each node.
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
4. **Edit the paths** in 0.2 on every node. Edit `/data/soft/nifi/nifi-2.0.0-M4/conf/...`, which is the same as
   `/data/soft/nifi/current/conf/...`.
5. **Install the systemd unit** (0.5) and **label for SELinux** (0.4). The new unit runs `/data/soft/nifi/current`
   and writes logs to `nifi-data/logs`. Old logs remain in `nifi-2.0.0-M4/logs`.
6. **Start all three nodes**, then check that all are connected:
   ```bash
   curl -s --cacert ca.pem --cert admin.crt --key admin.key https://10.0.178.10:8443/nifi-api/controller/cluster | grep -o '"status":"[A-Z]*"'
   ```
   Also check that queues show the same counts as before, and that `/data/soft/nifi/nifi-data/logs/nifi-app.log` has
   no errors.

**To undo** (before anything else changes): stop all nodes, move the directories back, restore
`conf.bak-before-nifi-data` and the unit backup, then `systemctl daemon-reload` and start.

### 0.4 SELinux (RHEL 9, enforcing)

Files under `/data` normally carry the generic label `default_t` (or `unlabeled_t`). systemd (`init_t`) may neither
**read the `current` symlink** nor **execute `nifi.sh`** with those labels. `systemctl status nifi` then shows
`status=203/EXEC` with `Failed to locate executable /data/soft/nifi/current/bin/nifi.sh: Permission denied`, and the
audit log has an AVC such as `denied { read } ... name="current" ... tcontext=...default_t... tclass=lnk_file`.

Label both: the `bin/` directories of every release (the rule also covers releases unpacked later, such as 2.12.0) and
the `current` symlink itself:

```bash
sudo dnf list installed policycoreutils-python-utils   # provides semanage (normally present on RHEL 9 servers)
sudo semanage fcontext -a -t bin_t '/data/soft/nifi/nifi-[^/]+/bin(/.*)?'
sudo semanage fcontext -a -f l -t bin_t '/data/soft/nifi/current'
sudo restorecon -Rv /data/soft/nifi
ls -Z /data/soft/nifi/current/bin/nifi.sh                   # expect ...:bin_t:...
ls -dZ /data/soft/nifi/current                              # the link itself: expect ...:bin_t:...
```

A symlink created later (`ln -sfn`) gets its directory's label again, not the rule's, so run
`sudo restorecon /data/soft/nifi/current` after every manual re-link. `nifi-upgrade.sh` does this itself on `switch`
and `rollback`, and its `preflight` fails when either label is wrong.

After starting NiFi, `sudo ausearch -m avc,user_avc -ts recent` should show nothing. Don't filter it with
`grep nifi`: a denial on the symlink only says `name="current"`. Check `getenforce` first; on `Permissive` or
`Disabled` nodes this step changes nothing.

### 0.5 Install the systemd unit

Use [`systemd/nifi.service`](systemd/nifi.service) from this repository:

```bash
sudo cp systemd/nifi.service /etc/systemd/system/nifi.service
ls -d /usr/lib/jvm/*21*               # adjust JAVA_HOME in the unit if Java 21 lives elsewhere
                                      # (don't trust `java -version`: the system default may be another version)
sudo systemctl daemon-reload
sudo systemctl enable nifi
```

What the unit does:

| Setting | Why |
|---|---|
| `ExecStart=/data/soft/nifi/current/bin/nifi.sh run`, `WorkingDirectory=/data/soft/nifi/current` | always runs the release the symlink points to, so the upgrade and rollback never touch the unit |
| `NIFI_OVERRIDE_NIFIENV=true` + `NIFI_LOG_DIR` / `NIFI_PID_DIR` | logs and pid in `/data/soft/nifi/nifi-data`, so they stay put when the release changes (2.0.0-M4 and 2.12.0 both honour this) |
| `KillMode=mixed`, `TimeoutStopSec=600` | stop sends SIGTERM only to the bootstrap, which shuts NiFi down cleanly (repositories flushed); never a quick SIGKILL |
| `Restart=on-failure`, `StartLimitBurst=5` in 15 min | restarts after a crash, but stops retrying on a persistent fault (full disk, bad config) instead of looping |
| `LimitNOFILE=1048576`, `LimitNPROC=65536`, `TasksMax=infinity` | systemd ignores `/etc/security/limits.conf`. NiFi needs many open files, and `LimitNPROC` counts every **thread** of the nifi user. Too low a value makes 2.12.0 fail at startup with `OutOfMemoryError: unable to create native thread`, especially when load-balanced queues hold data |

Also raise the kernel's memory-map limit on every node (each Java thread uses mappings):

```bash
echo 'vm.max_map_count=262144' | sudo tee /etc/sysctl.d/90-nifi.conf && sudo sysctl --system >/dev/null
```

Nodes that already run an older copy of the unit can get the new limits from a drop-in instead of a new unit file:
`/etc/systemd/system/nifi.service.d/limits.conf` with a `[Service]` section and the three lines above, then
`sudo systemctl daemon-reload` and a restart.

`nifi-upgrade.sh` includes the unit file in its backups and does not change it.

---

## Phase 1 — Find out what the bundle must contain (on one node, read-only)

### 1.1 Do your flows use Python processors?

```bash
ssh ops@10.0.178.10
sudo zcat "$(sudo grep '^nifi.flow.configuration.file=' /data/soft/nifi/current/conf/nifi.properties | cut -d= -f2-)" \
  | grep -c '"artifact":"python-extensions"'
python3 --version
```

- **0** → no Python processors. Skip 1.2 and every "Python" step below.
- **More than 0** → read this: **NiFi 2.12 runs Python processors only with Python 3.10, 3.11 or 3.12. RHEL 9's
  `python3` is 3.9.** You will install `python3.12` from the bundle (step 3.3), otherwise those processors
  stop working after the upgrade. The upgrade `preflight` refuses to continue until this is fixed.

### 1.2 (Python only) Do your Python processors need extra packages?

```bash
D=$(sudo grep '^nifi.python.extensions.source.directory.default=' /data/soft/nifi/current/conf/nifi.properties | cut -d= -f2-)
sudo find "$D" -name requirements.txt                      # file-based dependencies
sudo grep -rlE '^\s*dependencies\s*=' --include='*.py' "$D"  # inline dependencies in ProcessorDetails
```

Copy every `requirements.txt` you find, and the dependency lists from those `.py` files, to the transfer host. If
nothing is found, NiFi needs no packages and you can skip the wheels.

### 1.3 Note the facts you will need later

```bash
sudo grep -E '^nifi\.(web\.https\.(host|port)|cluster\.node\.address|zookeeper\.connect\.string|python\.(command|working\.directory))=' \
  /data/soft/nifi/current/conf/nifi.properties
df -h /data /data/backups           # need >= 4 GB in /data/soft/nifi, plus room for a full data backup
command -v zstd || echo "no zstd -> use BACKUP_COMPRESS=gzip"
```

### 1.4 Extra NARs that are not in the 2.12.0 zip

The standard `nifi-2.12.0-bin.zip` doesn't contain the Hadoop group of NARs: Apache only builds them into the release
with the optional `include-hadoop` profile. If your M4 install has them, you must add the 2.12.0 versions yourself
(step 2.4, copied in step 4.2.1). Otherwise every processor and service from them becomes a ghost component after the
upgrade (in the flow but unable to run), and verify fails.

```bash
cd /data/soft/nifi/nifi-2.0.0-M4
ls lib extensions 2>/dev/null | grep -E 'hadoop|parquet|kudu|hive|iceberg' | sort -u
```

| M4 NAR | 2.12.0 | Action |
|---|---|---|
| `nifi-hadoop-libraries-nar-2.0.0-M4.nar` | `nifi-hadoop-libraries-nar-2.12.0.nar` | add (the Hadoop and Parquet NARs depend on it) |
| `nifi-hadoop-nar-2.0.0-M4.nar` | `nifi-hadoop-nar-2.12.0.nar` | add (HDFS processors) |
| `nifi-parquet-nar-2.0.0-M4.nar` | `nifi-parquet-nar-2.12.0.nar` | add (Parquet reader/writer) |
| `nifi-hadoop-dbcp-service-nar-2.0.0-M4.nar` | `nifi-hadoop-dbcp-service-nar-2.12.0.nar` | add if present (Hive/Impala JDBC with Kerberos) |
| `nifi-kudu-nar-2.0.0-M4.nar` | **does not exist** (removed after 2.0.0-M4) | replace Kudu in your flows **before** the upgrade, see below |
| any NAR you built yourself | — | rebuild it against NiFi 2.12.0 |

Iceberg, AWS, Azure, GCP, Kafka and Avro NARs are already in the 2.12.0 zip; don't add them.

**Kudu.** Check whether any flow uses Kudu:

```bash
sudo zcat /data/soft/nifi/nifi-data/flow.json.gz | grep -o '"type":"[^"]*[Kk]udu[^"]*"' | sort | uniq -c
```

No output means you can drop the Kudu NAR. Otherwise, replace those components before the upgrade, for example with
`PutDatabaseRecord` writing through the Impala JDBC driver, or by moving the data to Iceberg. Don't load the
2.0.0-M4 Kudu NAR into 2.12.0; it was built for a different NiFi API.

Never copy the **M4** NARs into 2.12.0. That means leaving `COPY_CUSTOM_NARS=no` in `nifi-upgrade.conf`.

---

## Phase 2 — Get the release zip and the project into the network

### 2.0 Shortcut: you already have `nifi-2.12.0-bin.zip` (and checked its SHA-512)

You don't need the bundle script. Copy the project and the zip to the admin host:

```
/srv/nifi-upgrade/runbook/                   this repository (git clone, or a copy of it)
/srv/nifi-upgrade/nifi-2.12.0-bin.zip        the release zip
/srv/nifi-upgrade/nifi-2.12.0-bin.zip.sha512 optional: Apache's checksum file; checked automatically when present
```

Set `B=/srv/nifi-upgrade` and skip to **3.2**. In 3.6 set only `DIST_ZIP=$B/nifi-2.12.0-bin.zip` (leave
`DIST_URL` and `DIST_SHA512` empty), or pass `-z $B/nifi-2.12.0-bin.zip` on the command line. `nifi-upgrade.sh`
then checks that the file really is the 2.12.0 release, uses the `.sha512` file or computes the SHA-512 itself, copies
the zip to each node (skipped where an identical copy is already there) and the node re-checks the copy.

If step 1.4 found Hadoop/Parquet NARs, also bring the 2.12.0 NARs from step 2.4.

You still need the bundle script, or your own internal mirror, only for Python processors: the python3.12 RPMs
(step 3.3) and the wheels for their dependencies (step 3.4).

### 2.1 Get the project

```bash
git clone https://github.com/S0n98/nifi-upgrade.git
cd nifi-upgrade
```

### 2.2 Build the bundle

The script downloads `nifi-2.12.0-bin.zip`, verifies its SHA-512 and its Apache PGP signature, and packs everything
into one tarball with a checksum manifest.

```bash
# no Python processors:
offline/prepare-offline-bundle.sh

# Python processors -> run on a RHEL 9 host with repos enabled to also get python3.12 RPMs:
offline/prepare-offline-bundle.sh -p

# Python processors with dependencies -> add every requirements file from step 1.2:
offline/prepare-offline-bundle.sh -p -r /path/to/requirements.txt
```

Expected end of output:

```
SHA-512 OK
PGP signature OK: Good signature from "..."
manifest: NN files, ~850M
bundle: .../nifi-offline-bundle-2.12.0.tar (...), sha256 in .tar.sha256
```

If the PGP line says `WARN gpg not installed`, install `gnupg2` and run again. The script resumes and does not
download the zip again.

### 2.3 Carry two files into the network

`nifi-offline-bundle-2.12.0.tar` and `nifi-offline-bundle-2.12.0.tar.sha256` → admin host, e.g. `/srv/nifi-upgrade/`.

### 2.4 Download the extra 2.12.0 NARs (only if step 1.4 found any)

On a machine with internet, from Maven Central. Each file is checked against the `.sha1` that Maven Central
publishes next to it. Keep only the NARs that step 1.4 listed:

```bash
mkdir -p nars-2.12.0 && cd nars-2.12.0
for a in nifi-hadoop-libraries-nar nifi-hadoop-nar nifi-parquet-nar; do   # + nifi-hadoop-dbcp-service-nar if needed
  u=https://repo1.maven.org/maven2/org/apache/nifi/$a/2.12.0/$a-2.12.0.nar
  curl -fLO "$u" && curl -fsL "$u.sha1" | awk -v f="$a-2.12.0.nar" '{print $1"  "f}' | sha1sum -c - || echo "FAILED: $a"
done
sha256sum *.nar > SHA256SUMS
cd ..
```

Expected: one `...: OK` line per NAR and no `FAILED`. Carry the `nars-2.12.0/` directory into the network together
with the zip, e.g. to `/srv/nifi-upgrade/nars-2.12.0/` on the admin host.

---

## Phase 3 — Prepare the admin host and the nodes (inside the network, no downtime)

### 3.1 Unpack and verify on the admin host

```bash
cd /srv/nifi-upgrade
sha256sum -c nifi-offline-bundle-2.12.0.tar.sha256          # -> OK
tar -xf nifi-offline-bundle-2.12.0.tar
cd nifi-offline-bundle-2.12.0
sha256sum -c --quiet MANIFEST.sha256 && echo "bundle intact"
cat VERSIONS.txt
```

From here on, `B=/srv/nifi-upgrade/nifi-offline-bundle-2.12.0`.

### 3.2 Check SSH, sudo and Java on every node

```bash
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do
  echo "== $n"; ssh -o BatchMode=yes ops@$n 'sudo -n true &&
    J=$(systemctl show -p Environment nifi | grep -o "JAVA_HOME=[^ ]*" | cut -d= -f2) &&
    echo "JAVA_HOME=$J" && sudo -u nifi "$J/bin/java" -version 2>&1 | head -1'
done
```

This checks the Java that the `nifi` service uses (`JAVA_HOME` in the unit), not the system default. A plain
`sudo -u nifi java -version` may print an older version, such as 11, if that is the system default. That's harmless
as long as the unit's `JAVA_HOME` points to Java 21.

Every node must print a `21.x` version. The scripts need passwordless sudo, which `sudo -n true` checks.

### 3.3 (Python processors only) Install Python 3.12 on every node

```bash
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do
  scp -r $B/rpms ops@$n:/tmp/py312-rpms
  ssh ops@$n 'sudo dnf install -y --disablerepo="*" /tmp/py312-rpms/*.rpm && python3.12 --version && rm -rf /tmp/py312-rpms'
done
```

Then point NiFi at it. Edit the **current (M4)** config on every node. The upgrade carries this setting over; M4
itself picks it up at its next restart and works with 3.12 as well:

```bash
sudo sed -i 's/^#\?nifi.python.command=.*/nifi.python.command=python3.12/' /data/soft/nifi/current/conf/nifi.properties
```

### 3.4 (Python processors with dependencies only) Local package source on every node

NiFi runs `pip install` for these processors the first time 2.12.0 starts, so pip must find the packages locally:

```bash
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do
  scp -r $B/wheels ops@$n:/tmp/wheels
  ssh ops@$n 'sudo mkdir -p /data/soft/nifi-wheels && sudo cp /tmp/wheels/*.whl /data/soft/nifi-wheels/ && rm -rf /tmp/wheels &&
              printf "[global]\nno-index = true\nfind-links = /data/soft/nifi-wheels\n" | sudo tee /etc/pip.conf'
done
```

Also check `nifi.python.working.directory` from step 1.3. If it is relative (default `./work/python`), NiFi installs
the dependencies again for the new version, which works with the local source above. If it points outside
`/data/soft/nifi`, the installed packages are reused.

### 3.5 API credentials for the automation

`nifi-upgrade.sh` calls the NiFi REST API. OIDC browser logins can't be scripted, so use an **admin client
certificate**:

- If you already have one (DN with admin policies), use it.
- Otherwise issue one with `runbook/certs/gen-nifi-certs.sh` and add its DN as a user with the admin's policies.
  [certs/NIFI-TLS.md](certs/NIFI-TLS.md) §4–6 explains how. The CA must be in the nodes' truststore.

Test from the admin host:

```bash
curl -s --cacert /path/ca.pem --cert /path/admin.crt --key /path/admin.key \
  https://10.0.178.10:8443/nifi-api/flow/current-user | grep -o '"identity":"[^"]*"'
```

### 3.6 Write the configuration

```bash
cd $B/runbook
cp nifi-upgrade.conf.example nifi-upgrade.conf
grep DIST_SHA512 $B/nifi/DIST_SHA512          # bundle only: value to paste below (2.0 shortcut: leave it empty)
```

Edit `nifi-upgrade.conf`:

```bash
NODES="10.0.178.10 10.0.178.11 10.0.178.12"      # or the hostnames from your certificates
SSH_USER=ops
NIFI_API_URL=https://10.0.178.10:8443/nifi-api   # must match a name/IP in the node certificate SAN

OLD_VERSION=2.0.0-M4
NEW_VERSION=2.12.0
DIST_URL=                                        # empty = offline
DIST_ZIP=/srv/nifi-upgrade/nifi-offline-bundle-2.12.0/nifi/nifi-2.12.0-bin.zip   # 2.0 shortcut: /srv/nifi-upgrade/nifi-2.12.0-bin.zip
DIST_SHA512=<value from nifi/DIST_SHA512>        # 2.0 shortcut: empty (taken from .sha512 file or computed)

NIFI_BASE=/data/soft/nifi
NIFI_LINK=/data/soft/nifi/current
SERVICE=nifi
NIFI_USER=nifi
MIN_FREE_GB=4

BACKUP_DIR=/data/backups/nifi                    # another disk is better than /data itself
BACKUP_COMPRESS=gzip                             # zstd only if every node has zstd (step 1.3)
BACKUP_EXTRA_PATHS=""                            # e.g. "/etc/nifi-tls" if certs live outside conf/

ZK_BACKUP_CMD='ssh ops@<zk-host> "sudo tar -czf /var/backups/zk-pre-nifi-2.12.0.tgz -C /var/lib/zookeeper ."'

NIFI_CA_CERT=/path/ca.pem
NIFI_CLIENT_CERT=/path/admin.crt
NIFI_CLIENT_KEY=/path/admin.key
```

> ZooKeeper backup: use your ZooKeeper team's standard method. A copy of the data directory is consistent only
> while NiFi (its only writer) is stopped, which is when the script runs this command.

---

## Phase 4 — Preflight and stage (the day before, no downtime)

### 4.1 Preflight (read-only)

```bash
cd $B/runbook
./nifi-upgrade.sh -c nifi-upgrade.conf preflight
```

It must end with `PREFLIGHT PASSED`. Per-node details are in `runs/<date>-2.0.0-M4-to-2.12.0/<node>.preflight.log`.
On RHEL 9, look for these lines:

| Line | Meaning / action |
|---|---|
| `ok java 21` | — |
| `FAIL data path inside install dir` | move that directory out of `/data/soft/nifi/nifi-2.0.0-M4` first (RUNBOOK §3 item 2) |
| `release: /srv/.../nifi-2.12.0-bin.zip (SHA-512 matches ...)` or `computing SHA-512 ...` | zip found and accepted on the admin host |
| `INFO stage expects DIST_ZIP pushed from the admin host` | correct for offline |
| `FAIL flow uses Python processors but nifi.python.command=... is Python 3.9` | do step 3.3 |
| `WARN Python processors declare pip dependencies ...` | do step 3.4 |
| `INFO flow contains Python processors typed 'python.<Name>'` | expected; fixed automatically during the upgrade |
| `cluster healthy: 2.0.0-M4, 3 nodes connected` | — |

### 4.2 Stage

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf stage
```

This copies the zip to each node (skipped if the node already has an identical copy), verifies
its SHA-512, unpacks `/data/soft/nifi/nifi-2.12.0` and carries the
configuration over. The running cluster is not touched.

### 4.2.1 Copy the extra NARs into 2.12.0 (only if step 1.4 found any)

Right after `stage`, before the window. The NARs go into the **new** release's `extensions/` directory, never into
`nifi-2.0.0-M4`:

```bash
cd /srv/nifi-upgrade/nars-2.12.0
sha256sum -c SHA256SUMS                                     # all OK after the transfer
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do
  echo "== $n"
  scp *.nar SHA256SUMS ops@$n:/tmp/ &&
  ssh ops@$n 'cd /tmp && sha256sum -c --quiet SHA256SUMS &&
    sudo install -o nifi -g nifi -m 644 /tmp/nifi-*-2.12.0.nar /data/soft/nifi/nifi-2.12.0/extensions/ &&
    rm -f /tmp/nifi-*-2.12.0.nar /tmp/SHA256SUMS &&
    ls -l /data/soft/nifi/nifi-2.12.0/extensions/'
done
```

Each node must list the same `.nar` files, owned by `nifi`. If you have to restage later with `FORCE_RESTAGE=yes`,
`stage` rebuilds `nifi-2.12.0` from the zip and these files are gone: repeat this step.

After the upgrade, verify fails with `no ghost components` if a NAR is missing. In that case copy the missing NAR to
`extensions/` on every node. NiFi loads NARs from `extensions/` while running; if the components still show as
ghosts after a minute, restart all nodes together (processors stay stopped, because `autoResumeState` is still false).
Then re-run `verify`.

### 4.3 Review the per-node report

```bash
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do
  echo "== $n"; ssh ops@$n 'grep -E "^(REVIEW|bootstrap)" /data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt'
done
```

Expected `REVIEW` lines on a stock config. All of these are harmless:
- removed properties `nifi.cluster.protocol.is.secure`, `nifi.content.viewer.url`,
  `nifi.documentation.working.directory`, `nifi.listener.bootstrap.port`;
- bootstrap keys `java=java`, `nifi.bootstrap.listen.port`;
- a note to re-apply custom `logback.xml` changes, if you had any.

Anything else needs a decision before the window.

### 4.4 SELinux (only if enforcing)

```bash
for n in 10.0.178.10 10.0.178.11 10.0.178.12; do ssh ops@$n 'getenforce; sudo restorecon -R /data/soft/nifi/nifi-2.12.0; ls -Z /data/soft/nifi/nifi-2.12.0/bin/nifi.sh; ls -dZ /data/soft/nifi/current'; done
```

With the `semanage` rule from 0.4, the new `bin/` gets `bin_t` like the old one. Without it, the switch in 5.2
starts NiFi into `203/EXEC`. No firewall changes are needed, because the ports stay the
same.

---

## Phase 5 — The maintenance window

Budget **30–60 minutes**. Steps 5.2–5.5 are downtime.

| # | Do | Command | Continue only if |
|---|---|---|---|
| 5.1 | Re-run preflight | `./nifi-upgrade.sh -c nifi-upgrade.conf preflight` | `PREFLIGHT PASSED` |
| 5.2 | Upgrade (type `yes`) | `./nifi-upgrade.sh -c nifi-upgrade.conf upgrade` | ends with `VERIFY PASSED` |
| 5.3 | Smoke test, everything still stopped | UI on each node: log in, open a few process groups, bulletins empty, list a queue | no errors |
| 5.4 | Resume | `./nifi-upgrade.sh -c nifi-upgrade.conf resume` | `not running: none` |
| 5.5 | Watch 15–30 min | throughput, queues, bulletins, heap, `/data/soft/nifi/nifi-data/logs/nifi-app.log`, `df -h /data` | normal |
| 5.6 | Finalize | `./nifi-upgrade.sh -c nifi-upgrade.conf finalize` | `finalize ok` ×3 |

What 5.2 prints, in order:

```
recorded .../pre-upgrade.json: NiFi 2.0.0-M4, nodes=3, processors=..., queued=N FlowFiles / B bytes
stopping X source processors ... queues settled at N FlowFiles
  [10.0.178.10] stop ok      (and .11, .12)
ZooKeeper backup: ...
  [10.0.178.10] backup ok    patch-flow ok    switch ok    start ok
cluster: 3/3 nodes connected
PASS S controller services enabled on new version
PASS queued data preserved: N/B -> N/B
PASS no ghost components / no newly invalid processors / registry clients / ... / version control of P PGs unchanged
VERIFY PASSED - components are still stopped
```

If 5.2 ends with **VERIFY FAILED**, nothing has been restarted. Read the `FAIL` lines and fix the problem, then run
`./nifi-upgrade.sh -c nifi-upgrade.conf verify` again, or roll back (Phase 7). Don't run `resume` while verify fails.

---

## Phase 6 — After the upgrade

1. **Health checks / monitoring**: `/nifi-api/access/config` now answers 401. Switch checks to `/nifi-api/flow/about`
   with credentials, or to a TCP check.
2. **Scripts and CI jobs** that set processor properties through the API: 2.12 renames many legacy keys (e.g.
   `generate-ff-custom-text` → `Custom Text`). Update them.
3. **NiFi Registry → GitLab** (optional, no downtime, any time later): [RUNBOOK.md §6](RUNBOOK.md#6-nifi-registry-200-m4--gitlab-flow-registry-client-after-the-upgrade-no-downtime).
   It needs only internal network access to GitLab.
4. **Clean up after 1–2 weeks** of stable running, on each node:
   `sudo rm -rf /data/soft/nifi/nifi-2.0.0-M4 /data/soft/nifi/.staging` and old backups in `/data/backups/nifi`. Keep the
   bundle tarball until then.

## Phase 7 — Rollback

Trigger: nodes don't connect, VERIFY FAILED and not fixable in the window, or data problems after resume.

```bash
./nifi-upgrade.sh -c nifi-upgrade.conf rollback        # type 'yes'
```

On each node, the script:
1. Stops NiFi and moves the data directories 2.12 touched to `*.failed-2.12.0-<time>`.
2. Restores the backup taken in step 5.2 (checksum verified) and points the link back to 2.0.0-M4.
3. Starts NiFi. The cluster comes back with the components that were running before.

Restore ZooKeeper from the `ZK_BACKUP_CMD` copy as well if cluster-scope state must go back.

Not undone by a rollback: data already delivered by 2.12, and commits already pushed to a flow registry.

## Phase 8 — Where to look when something goes wrong

| Where | What |
|---|---|
| `runs/<date>-2.0.0-M4-to-2.12.0/upgrade.log` | everything the orchestrator did |
| `runs/.../<node>.<step>.log` | node-side output of each step |
| `runs/.../baseline.json`, `baseline.post.json` | what was recorded before and found after |
| node: `/data/soft/nifi/upgrade-report-2.0.0-M4-to-2.12.0.txt` | configuration carry-over report |
| node: `/data/soft/nifi/nifi-data/logs/nifi-app.log`, `nifi-bootstrap.log` | NiFi startup, Python, cluster join |
| node: `journalctl -u nifi` | service start/stop, JVM errors |
| node: `df -h` | a full disk stops NiFi — keep ≥ 20 % free on data and log filesystems |

**`500 java.net.SocketTimeoutException: timeout` from an API call** (e.g. `ABORT: record failed`). The node that
received the request asked the other nodes and waited longer than `nifi.cluster.node.read.timeout` (default
`5 secs`). The scripts retry such reads 6 times (`TIMEOUT_RETRIES`) and list controller services one process group
at a time. When a group's listing still times out, `record` fetches that group's referenced services one by one. A
service that doesn't answer even on its own is printed as `ERROR these controller services do not answer ...` with
its id and the processor that uses it: that service is the slow part (an external system it can't reach, DNS,
Kerberos). Fix or disable it, then re-run. If it still happens, raise the timeouts in the **staged** 2.12.0 config on every node before the window.
The new version then starts with them:

```bash
sudo sed -i -E 's/^(nifi\.cluster\.node\.(connection|read)\.timeout)=.*/\1=30 secs/' /data/soft/nifi/nifi-2.12.0/conf/nifi.properties
grep -E '^nifi\.cluster\.node\.(connection|read)\.timeout' /data/soft/nifi/nifi-2.12.0/conf/nifi.properties
```

Set the same in the running 2.0.0-M4 config too, followed by a rolling restart, only if `record` still fails. The
first `record` runs before anything is stopped: when it fails, the cluster is untouched and you can simply re-run
`upgrade`.

---

**Tested vs not tested.** The scripts were tested end to end on a single node, including upgrade, rollback,
re-upgrade and the GitLab migration (see RUNBOOK §8). The bundle script was tested with a small Apache artifact
and a sample `requirements.txt`.

**Not yet tested:**
- a full run against this 3-node RHEL 9 cluster;
- `dnf download` of the Python 3.12 RPMs (`-p`);
- the offline `DIST_ZIP` path in cluster mode.

Rehearse on a staging copy of the cluster first.
