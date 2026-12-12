# ZooKeeper as a systemd service on the NiFi nodes (RHEL 9)

ZooKeeper runs on the same 3 hosts as NiFi: one ensemble member per node (10.0.10.11/.11/.12). This guide moves
a ZooKeeper that is already installed and running (started by hand with `zkServer.sh start`) under systemd, with
[`zookeeper.service`](zookeeper.service), and starts NiFi after it.

```
nifi-01 (10.0.10.11)          nifi-02 (10.0.10.12)          nifi-03 (10.0.10.13)
  nifi.service  ──┐             nifi.service  ──┐             nifi.service  ──┐
  zookeeper.service  myid=1     zookeeper.service  myid=2     zookeeper.service  myid=3
        └────────── 2888 (followers ↔ leader) / 3888 (leader election) ──────────┘
NiFi: nifi.zookeeper.connect.string=10.0.10.11:2181,10.0.10.12:2181,10.0.10.13:2181
```

**Quorum rule:** the ensemble works while 2 of 3 members are up. Do every step below on **one node at a time**,
and check the member is back (step 6) before the next node. Never stop ZooKeeper on two nodes at once. NiFi
loses its cluster coordinator and its cluster-scope state when ZooKeeper has no quorum.

Paths used below (adjust them, in the unit too, if your install is elsewhere):

| Path | Content |
|---|---|
| `/data/soft/zookeeper/apache-zookeeper-<version>-bin/` | unpacked release, `conf/zoo.cfg` |
| `/data/soft/zookeeper/current` | symlink to the active release |
| `/data/soft/zookeeper/zk-data/data` | `dataDir`: snapshots and `myid` |
| `/data/soft/zookeeper/zk-data/datalog` | `dataLogDir`: transaction logs |
| `/data/soft/zookeeper/zk-data/logs` | `ZOO_LOG_DIR` |

---

## 1. Find out how ZooKeeper runs today (read-only, every node)

```bash
ps -eo user,pid,args | grep '[o]rg.apache.zookeeper.server.quorum.QuorumPeerMain'
```

Note from that line:
- the **user** (first column);
- the **java binary** (the start of the command), so you can use the same JDK in `JAVA_HOME`;
- the **config file** (the last argument, usually `.../conf/zoo.cfg`);
- `-Dzookeeper.log.dir=...`, the current log directory.

Then look at the config and the member's id:

```bash
ZK_CFG=/data/soft/zookeeper/current/conf/zoo.cfg        # the config file from the ps output
grep -Ev '^\s*(#|$)' "$ZK_CFG"
cat "$(sudo awk -F= '$1=="dataDir"{print $2}' "$ZK_CFG")/myid"     # 1, 2 or 3; must match server.N for this host
ls /data/soft/zookeeper/
```

And make sure NiFi does **not** start its embedded ZooKeeper, which would take port 2181 too:

```bash
grep -E '^nifi\.(state\.management\.embedded\.zookeeper\.start|zookeeper\.connect\.string)=' /data/soft/nifi/current/conf/nifi.properties
# expected: ...embedded.zookeeper.start=false  and  connect string = the 3 nodes on 2181
```

---

## 2. Check `zoo.cfg` (every node)

The three files must have the same `server.N` lines. Each host's `myid` holds its own N. **Use IPs in the
`server.N` lines**, not hostnames: in the production run the hosts were renamed while `zoo.cfg` still named the old
hosts, which is fragile and was part of a long outage. With IPs, ZooKeeper doesn't care about names. If there is a
`dynamicConfigFile=` line, the `server.N` lines live in that file instead. Recommended content:

```properties
tickTime=2000
initLimit=10
syncLimit=5
clientPort=2181
dataDir=/data/soft/zookeeper/zk-data/data
dataLogDir=/data/soft/zookeeper/zk-data/datalog
server.1=10.0.10.11:2888:3888
server.2=10.0.10.12:2888:3888
server.3=10.0.10.13:2888:3888
# listen on all addresses of this host: if its own name resolves to 127.0.0.1 (a common /etc/hosts line), the
# member would otherwise bind loopback only and the others can't reach it
quorumListenOnAllIPs=true
# keep 5 snapshots, purge every 24 h (otherwise dataDir grows without limit)
autopurge.snapRetainCount=5
autopurge.purgeInterval=24
# the AdminServer listens on 8080 by default; not needed, and the port may be used by something else on the node
admin.enableServer=false
# four-letter words used for the checks below (srvr is also what zkServer.sh status uses)
4lw.commands.whitelist=srvr,ruok,mntr
```

**Keep your existing `dataDir`/`dataLogDir`** if they are elsewhere: then only change the paths in the unit and in
step 3. Moving them is optional. To move them, stop the member (step 5), `mv` the directories, change `zoo.cfg`,
and start it again.

Changes to `zoo.cfg` take effect when the member restarts in step 5.

---

## 3. Service user, ownership, SELinux (every node, no downtime)

```bash
# service user (skip if ZooKeeper already runs as a dedicated user; then use that user in the unit)
getent passwd zookeeper || sudo useradd -r -M -d /data/soft/zookeeper -s /sbin/nologin zookeeper

sudo mkdir -p /data/soft/zookeeper/zk-data/{data,datalog,logs}
sudo chown -R zookeeper:zookeeper /data/soft/zookeeper/zk-data
# the install itself can stay owned by root; the service only needs to read it
sudo chmod -R o+rX /data/soft/zookeeper/apache-zookeeper-*-bin

# symlink to the release (skip if it exists)
ls -d /data/soft/zookeeper/apache-zookeeper-*-bin
sudo ln -sfn /data/soft/zookeeper/apache-zookeeper-3.9.3-bin /data/soft/zookeeper/current   # your version
```

If the current user isn't `zookeeper`, the `chown` above changes the data files while ZooKeeper still runs. That is
harmless: the running process keeps its open files. It only matters at the next start, which is under systemd as
`zookeeper`.

**SELinux** (enforcing): systemd may only run scripts with the `bin_t` label. Files under `/data` get
`default_t`, and the service then fails with `status=203/EXEC ... Permission denied`, the same issue as NiFi
([UPGRADE-GUIDE-RHEL9.md §0.4](../UPGRADE-GUIDE-RHEL9.md#04-selinux-rhel-9-enforcing)):

```bash
sudo semanage fcontext -a -t bin_t '/data/soft/zookeeper/apache-zookeeper-[^/]+/bin(/.*)?'
sudo semanage fcontext -a -f l -t bin_t '/data/soft/zookeeper/current'
sudo restorecon -Rv /data/soft/zookeeper
ls -dZ /data/soft/zookeeper/current /data/soft/zookeeper/current/bin/zkServer.sh     # both ...:bin_t:...
```

After every later `ln -sfn` (a ZooKeeper upgrade), run `sudo restorecon /data/soft/zookeeper/current`.

**Firewall:** 2181 must be open for the NiFi nodes, and 2888/3888 between the 3 nodes. It already is if the
ensemble works today. Otherwise:

```bash
# a zone that only the 3 nodes fall into, with the ZooKeeper ports open
sudo firewall-cmd --permanent --new-zone=zk
for ip in 10.0.10.11 10.0.10.12 10.0.10.13; do sudo firewall-cmd --permanent --zone=zk --add-source=$ip; done
sudo firewall-cmd --permanent --zone=zk --add-port=2181/tcp --add-port=2888/tcp --add-port=3888/tcp
sudo firewall-cmd --reload && sudo firewall-cmd --zone=zk --list-all
```

---

## 4. Install the unit (every node, no downtime)

Copy [`zookeeper.service`](zookeeper.service) and check the values in it against step 1: `User`, `JAVA_HOME`,
paths, and the config file in `ExecStart`.

```bash
sudo cp zookeeper.service /etc/systemd/system/zookeeper.service
sudo systemd-analyze verify /etc/systemd/system/zookeeper.service     # no output = fine
sudo -u zookeeper /usr/lib/jvm/jre-21-openjdk/bin/java -version         # the JAVA_HOME from the unit
sudo systemctl daemon-reload
sudo systemctl enable zookeeper          # enable only; don't start yet: the manual process still holds 2181
```

`ZK_SERVER_HEAP=1024` (MB) is enough for NiFi's use of ZooKeeper. NiFi on the same host keeps its own heap from
`bootstrap.conf`; leave room for both.

### Start NiFi after ZooKeeper

```bash
sudo mkdir -p /etc/systemd/system/nifi.service.d
sudo tee /etc/systemd/system/nifi.service.d/zookeeper.conf >/dev/null <<'EOF'
[Unit]
# start the local ZooKeeper first and stop it last (on reboot NiFi disconnects cleanly while ZK still runs)
Wants=zookeeper.service
After=zookeeper.service
EOF
sudo systemctl daemon-reload
```

Use `Wants`, **not** `Requires` or `BindsTo`. With those, a `systemctl restart zookeeper` would also stop
NiFi. NiFi tolerates a single ZooKeeper member being down, because its connect string lists all three.
`systemctl stop nifi`, which `nifi-upgrade.sh` uses, doesn't touch ZooKeeper.

---

## 5. Switch to systemd (one node at a time, followers first, the leader last)

Find out which node is the leader:

```bash
for ip in 10.0.10.11 10.0.10.12 10.0.10.13; do
  echo -n "$ip "; ssh nifi@$ip "echo srvr | timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/2181; cat >&3; cat <&3' | grep Mode"
done
# 10.0.10.11 Mode: follower    10.0.10.12 Mode: leader    10.0.10.13 Mode: follower
```

`nc` works too if installed: `echo srvr | nc 127.0.0.1 2181`. Then on each node in turn, followers first:

```bash
# 1. stop the manually started member, as the user it runs as (step 1)
sudo -u <current-user> /data/soft/zookeeper/current/bin/zkServer.sh stop
ps -eo pid,args | grep '[Q]uorumPeerMain' || echo stopped

# 2. start it under systemd
sudo systemctl start zookeeper
systemctl status zookeeper --no-pager
```

When the leader stops, the other two elect a new leader within a few seconds. NiFi may log a short
`ConnectionLoss`/`Suspended` and reconnects on its own.

---

## 6. Check the member before the next node

```bash
journalctl -u zookeeper -n 30 --no-pager        # no exceptions; "FOLLOWING" or "LEADING"
echo ruok | timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/2181; cat >&3; cat <&3'; echo   # imok
echo srvr | timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/2181; cat >&3; cat <&3'         # Mode: follower|leader
sudo -u zookeeper JAVA_HOME=/usr/lib/jvm/jre-21-openjdk /data/soft/zookeeper/current/bin/zkServer.sh status
```

After all 3 nodes: exactly one `Mode: leader` and two `Mode: follower`. Then check NiFi's data in ZooKeeper and the
cluster:

```bash
ZK_ROOT=$(grep -oP '^nifi\.zookeeper\.root\.node=\K.*' /data/soft/nifi/current/conf/nifi.properties)   # often not /nifi
/data/soft/zookeeper/current/bin/zkCli.sh -server 127.0.0.1:2181 ls "$ZK_ROOT"   # [components, leaders]
grep -iE 'zookeeper|coordinator' /data/soft/nifi/nifi-data/logs/nifi-app.log | tail -5
```

In the NiFi UI → Cluster, all 3 nodes are connected.

### Reboot test (optional, one node, outside business hours)

```bash
sudo reboot
# after boot:
systemctl is-active zookeeper nifi                # active / active
systemctl show -p ExecMainStartTimestamp zookeeper nifi    # ZooKeeper started first
```

---

## 7. Daily operation

| Task | Command |
|---|---|
| status / logs | `systemctl status zookeeper`, `journalctl -u zookeeper -f` (plus files in `zk-data/logs` if `logback.xml` writes them) |
| restart one member | `sudo systemctl restart zookeeper`, then step 6 before touching another node |
| NiFi upgrade | ZooKeeper keeps running. `nifi-upgrade.sh` stops only `nifi` |
| ZooKeeper upgrade (3.8 → 3.9) | unpack the new release next to the old one, copy `conf/zoo.cfg` (and `java.env`/`logback.xml` if changed), `ln -sfn` + `restorecon` the symlink, `systemctl restart zookeeper`, one node at a time |

**ZooKeeper backup for the NiFi upgrade** (`ZK_BACKUP_CMD` in `nifi-upgrade.conf`). The script runs it after all
NiFi nodes are stopped, so nothing writes to ZooKeeper. Every member holds the same data, so one node's copy is
enough:

```bash
ZK_BACKUP_CMD='ssh nifi@10.0.10.11 "sudo tar -czf /data/backups/zk-pre-nifi-2.12.0.tgz -C /data/soft/zookeeper/zk-data data datalog"'
```

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `status=203/EXEC ... Permission denied` | SELinux label of the script or the symlink | §3 SELinux; `ausearch -m avc -ts recent` |
| `status=1`, journal: `Address already in use` (2181) | the manual process still runs, or NiFi's embedded ZooKeeper is on | `ps` from §1; `nifi.state.management.embedded.zookeeper.start=false` |
| `Address already in use` (8080) | AdminServer | `admin.enableServer=false` |
| `AccessDeniedException` / `Unable to access datadir` | data or log dirs not owned by `zookeeper` | `chown -R zookeeper:zookeeper /data/soft/zookeeper/zk-data` |
| `Invalid config ... myid file is missing` | no `myid` in `dataDir` | `echo N \| sudo -u zookeeper tee .../data/myid`, N = this host's `server.N` |
| member stays `Mode: standalone` or `not currently serving` | `server.N` lines differ, firewall on 2888/3888, or no quorum | compare `zoo.cfg` on the 3 nodes; `ss -tlnp \| grep -E '2888\|3888'` (2888 listens on the leader only) |
| `srvr is not executed because it is not in the whitelist` | 4lw whitelist | `4lw.commands.whitelist=srvr,ruok,mntr` |
| `systemctl stop zookeeper` also stopped NiFi | drop-in uses `Requires`/`BindsTo` | `Wants` + `After` (§4) |
| after a host rename: members can't find each other, or NiFi heartbeats go to the old name | `server.N` by hostname; stale NiFi election entries | `server.N` by IP + `quorumListenOnAllIPs=true`, restart members one at a time; with NiFi stopped on all nodes `zkCli.sh deleteall "$ZK_ROOT/leaders"` (only `leaders`) |
| still started by hand (`zkServer.sh start`) | not under systemd yet | restart as the same user: `sudo -u <zk-user> bin/zkServer.sh stop && ... start`; never as root (root-owned files break the next start). A manual start does not survive a reboot — do §4–§5 |
