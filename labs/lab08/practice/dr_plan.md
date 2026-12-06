# Disaster Recovery Plan — CampusPay

## 1. Scope and architecture

CampusPay holds student wallets, top-ups, and payments. This plan covers the
PostgreSQL tier (two shards), its backups and WAL archive, the payment
coordinator's two-phase-commit (2PC) state, the audit trail, and the steps that
move clients between sites. Out of scope: the card-acquirer top-up gateway, and
the redundancy of the app servers themselves (they are stateless and redeployed
from images in either site).

```
            CAMPUS DATA CENTER (site C)                      CLOUD REGION, other country (site R)
 +------------------------------------------------+      +--------------------------------------+
 |  Shard A (wallets A-M)                          |      |                                      |
 |   a-c1 PRIMARY ==sync==> a-c2 STANDBY           |      |   a-r1 STANDBY (async, priority 2)   |
 |        \______________ async WAL _____________________>|                                      |
 |                                                 |      |                                      |
 |  Shard B (wallets N-Z)                          |      |                                      |
 |   b-c1 PRIMARY ==sync==> b-c2 STANDBY           |      |   b-r1 STANDBY (async, priority 2)   |
 |        \______________ async WAL _____________________>|                                      |
 |                                                 |      |                                      |
 |  etcd x3 (rack 1, rack 2, rack 3; own UPS)      |      |  object storage bucket (versioned,   |
 |  Patroni on every DB node, HW watchdog          |      |  object lock): base backups, WAL     |
 |  pay-api (stateless) + 2PC coordinator          |      |  archive, daily audit exports        |
 |  HAProxy -> current leader of each shard        |      |  standby pay-api image, DNS failover |
 +------------------------------------------------+      +--------------------------------------+
        clients -> payments.campus DNS (TTL 60 s) -> HAProxy in the active site
```

- Every shard has its own Patroni cluster: a primary and a synchronous standby
  on different racks and power feeds in the campus, plus an asynchronous standby
  in the cloud region.
- The **2PC coordinator** lives in `pay-api`. It writes its decisions to the
  `coord.decisions` table on **shard A**, so the decisions are replicated and
  backed up exactly like shard A. Each participant also writes a row in its own
  `pay.legs` table (gid plus *both* legs of the payment) inside the prepared
  transaction, so each shard alone can prove what a payment was.
- The audit trail (`audit.events`, append-only, hash-chained as in Lab 8) is
  written in the same transaction as the payment, on the shard that owns the
  wallet.

## 2. Recovery objectives

| Tier / event | RPO | RTO | Reason |
|---|---|---|---|
| Payments, one server fails (any DB node) | **0** | **15 min** (aim: < 2 min) | `synchronous_commit = on` with a campus synchronous standby: a commit is acknowledged only after a second machine has flushed it. Patroni promotes automatically within the campus. |
| Payments, campus data center lost | **≤ 60 s** | **2 h** | The cloud standbys are async (the cross-country round trip is too slow for every commit). Lag is alerted at 15 s and paged at 30 s, and the WAL archive has `archive_timeout = 30s` as a second bound. Promotion is manual (see §8), so we budget human time. |
| Cross-shard payment in doubt | 0 (no payment half-applied) | 15 min | Prepared transactions are WAL-logged and survive failover. The coordinator log decides them (§3, F6). |
| Logical corruption (bad deploy, wrong bulk update) | Back to the last consistent restore point before the error (≤ 5 min), then good work is re-applied from the audit trail | 6 h | Replication copies mistakes instantly, so only PITR from backups helps. Both shards must go back to *one* point (§7, R3). |
| Audit records | 0 | 24 h to query | They commit with the payment, so they have the payment's RPO. Daily exports are kept 5 years + 1 month under object lock (Finance requirement). |
| Backup copies themselves (ransomware) | ≤ 24 h of backup history | 24 h | Object lock in compliance mode means even an admin credential cannot delete backups within retention. |

## 3. Failure scenarios

| # | Failure | Detection | Response | Expected RPO / RTO |
|---|---|---|---|---|
| F1 | PostgreSQL process crash on a primary | Patroni health check; postmaster restarts | Local crash recovery replays WAL from the last checkpoint's redo point (Lab 8 redo). Patroni fails over instead if the restart takes more than 60 s. | 0 / < 2 min |
| F2 | Primary host lost (hardware, kernel panic) | Leader key in etcd not renewed for 30 s | Watchdog has already reset the old primary. Patroni promotes the sync standby (`a-c2`), HAProxy follows the new leader, and `a-r1` follows the new timeline. | 0 / ~1 min |
| F3 | Synchronous standby lost | `pg_stat_replication.sync_state` shows no `sync`; commit latency rises | `synchronous_standby_names = 'FIRST 1 (a_c2, a_r1)'` makes the cloud standby synchronous automatically. RPO stays 0 at about +40 ms per commit. Rebuild `a-c2` within 4 h. | 0 / 0 (slower commits) |
| F4 | Campus–cloud network partition | Lag alarms on `a-r1` and `b-r1`; probes from both sides | Nothing is promoted. Campus keeps etcd quorum and keeps serving. If F3 is active at the same time, commits stall; see §5 for the degrade decision. | 0 / 0 |
| F5 | Whole campus data center lost (fire, power, flood) | All campus nodes and etcd unreachable from the cloud; campus ops confirms by phone | **R2** site failover: fence, promote `a-r1` and `b-r1`, reconcile 2PC, move DNS. | ≤ 60 s / 2 h |
| F6 | In-doubt 2PC payment after a crash or failover | `pg_prepared_xacts` not empty 60 s after restart, or an age alarm | Resolve each gid with the rule in §7 R4: if `coord.decisions` says COMMIT, or *any* participant already committed, then `COMMIT PREPARED` everywhere. Otherwise `ROLLBACK PREPARED` (presumed abort). | 0 / 15 min |
| F7 | Logical corruption: a deploy double-debits wallets for 20 min | Finance reconciliation job (sum of wallets ≠ ledger), student complaints, audit review | **R3** PITR of both shards into a *new* cluster to the last restore point before the deploy. Export the correct payments made after it from the audit trail, review, and re-apply. | ≤ 5 min (+ manual replay) / 6 h |
| F8 | Ransomware or stolen admin credential deletes backups or data | Object-lock denial events, missing WAL in the archive, `pg_stat_archiver.failed_count` > 0 | Isolate the credentials, rotate keys, restore from locked objects into a clean account, PITR as in R3. | ≤ 24 h / 24 h |
| F9 | Cloud region lost | Lag / connection alarms for the r1 standbys and the bucket | No client impact. Writes stay synchronous inside the campus. RPO for a *later* campus loss is now large: write backups to a temporary campus NAS until the region returns. | 0 / 0 |
| F10 | Data-page corruption on a primary (checksum failure) | `data_checksums` errors in the log | Treat as F2: fail over to the sync standby, rebuild the bad node from a fresh base backup. Never "fix" it with `zero_damaged_pages`. | 0 / ~2 min |

## 4. Backup and WAL-archiving strategy

- **Continuous WAL archiving** from every primary to the cloud bucket
  (`archive_mode = on`, `archive_command` with checksums, or pgBackRest).
  `archive_timeout = 30s` limits archive lag when traffic is quiet. The archive
  is a second, independent path to the cloud besides streaming replication.
- **Base backups:** a nightly full backup per shard, taken from the campus sync
  standby so it does not load the primary, plus incremental backups every
  6 hours. Each one is checksummed and encrypted with keys held in a KMS outside
  the database account.
- **Consistent restore points:** every 5 minutes a job pauses new 2PC *decisions*
  for a few milliseconds (a short advisory lock the coordinator must hold to log
  COMMIT). While paused it calls `pg_create_restore_point('cp_<timestamp>')` on
  shard B and then on shard A. The pause guarantees that no payment is decided
  "between" the two restore points (§7 R3).
- **Retention:** 35 days of base backups + WAL (point-in-time recovery window).
  Monthly full backups for 13 months. Daily audit exports (`COPY audit.events` +
  the last chain hash) kept **5 years + 1 month** under object lock in
  compliance mode. Bucket versioning is on.
- **3-2-1:** live data in the campus, a second copy in the cloud standby, backups
  in object storage on another medium in another country, immutable. The cloud
  copy is abroad, so Legal confirms that cross-border storage of student
  financial data is allowed; data is encrypted in transit (TLS) and at rest.
- **Proof:** a backup counts only once a restore test has succeeded (see §10).

## 5. Replication settings

```ini
# on each primary (shard A shown; shard B is the same with b_ names)
synchronous_commit          = on
synchronous_standby_names   = 'FIRST 1 (a_c2, a_r1)'   # campus standby first, cloud second
wal_level                   = replica
max_wal_senders             = 10
max_slot_wal_keep_size      = 200GB    # a dead standby cannot fill the primary's disk
wal_keep_size               = 8GB
archive_mode                = on
archive_timeout             = 30s
checkpoint_timeout          = 10min    # restart replay time vs. write load (Lab 8 experiment)
max_prepared_transactions   = 200      # 2PC
data_checksums              = on       # set at initdb
```

- **Normal state:** `a-c2` is `sync` and `a-r1` is `potential`. A commit waits
  for the campus standby only (< 1 ms).
- **Sync standby fails (F3):** PostgreSQL automatically picks the next name, so
  `a-r1` becomes synchronous. Commits stay RPO 0 but take about +40 ms. That is
  acceptable for wallet payments, and an alert tracks it.
- **Both standbys unreachable** (F3 + F4): commits block. Patroni does *not*
  silently fall back to async (`synchronous_mode_strict = true`). Payments wait,
  and top-ups are queued in the app. After 10 minutes the incident commander and
  the Finance on-call may jointly decide to run async (`synchronous_commit =
  local`). The decision is logged in the incident record, because single-server
  RPO is no longer 0 from that moment.
- **Lag targets for the cloud standbys:** alert at 15 s replay lag, page at 30 s,
  and declare an "RPO at risk" incident at 45 s.

## 6. Split-brain prevention without a third site

- **All three etcd members are in the campus**, on separate racks and power.
  Automatic failover therefore only ever happens *inside* the campus, where
  quorum lives. The cloud nodes have `nofailover: true` in Patroni and can never
  promote themselves.
- A partition (F4) cannot create two primaries: the campus keeps quorum, and the
  cloud has no vote.
- **Cross-site promotion is a human decision**, made with two-person approval
  (incident commander + DB lead). It requires *either* confirmation through two
  independent channels that the campus is down (campus facilities by phone, and
  the ISP or university network operations), *or* explicit fencing:
  1. campus network ops shut the campus DB VLAN uplink / BGP announcement, and
  2. the campus HAProxy and DB nodes are powered off through out-of-band
     management, where it is reachable.
- **Epoch guard:** the active site is recorded in an object `active-site.json` in
  the bucket, updated only with a conditional write (`If-Match` on its ETag), and
  each change increases an `epoch`. `pay-api` checks it at startup and every
  30 s, and refuses writes if it is not in the active site. A campus that comes
  back after a failover therefore cannot start taking payments.
- Returning campus nodes stay with Patroni paused and are rebuilt as standbys of
  the cloud (`pg_rewind`, or a fresh base backup). They are never started as
  primaries.

## 7. Runbooks

### R2 — Site failover to the cloud region (F5)

1. **Declare** the incident (incident commander). Confirm the campus is lost and
   will not return within 2 h, or fence it as in §6. Freeze deploys.
2. **Record the data-loss point** for each shard on `a-r1` and `b-r1`:
   `pg_last_wal_receive_lsn()`, `pg_last_wal_replay_lsn()`,
   `pg_last_xact_replay_timestamp()`. Compare with the last archived WAL segment
   in the bucket. If the archive is newer, replay it first (`restore_command`)
   so as little as possible is lost.
3. **Update the epoch object** to `{"active": "cloud", "epoch": n+1}` (conditional
   write).
4. **Promote** both standbys: `SELECT pg_promote();` on `a-r1`, then `b-r1`.
   Each starts a new timeline.
5. **Reconcile 2PC across the shards** (R4). The two async standbys lagged by
   different amounts, so one shard may hold a commit the other never received.
6. Start `pay-api` from the image in the cloud region. Point DNS
   `payments.campus` at the cloud load balancer (TTL 60 s).
7. **Verify:** sum of wallets = ledger total per shard, the audit chain verifies
   (`verify_audit` job), and test payments on both shards and across shards
   succeed.
8. Report the actual RPO per shard (from step 2) to Finance and Communications.
   Payments acknowledged after that point are re-entered from card-acquirer
   records or student reports.
9. Set up new standbys and backups in the cloud. When the campus returns, rebuild
   it as standbys and later switch back in a maintenance window.

### R3 — Point-in-time recovery of both shards to one consistent point (F7, F8)

1. Find the bad event's start time from the audit trail and the deploy log.
   Choose the **last `cp_<timestamp>` restore point before it**. The same name
   exists on both shards.
2. Restore the newest base backup *before* that point for each shard into a **new**
   cluster (never overwrite production, which is evidence and holds the good
   work since then).
3. Set `restore_command` (from the archive), `recovery_target_name =
   'cp_<timestamp>'`, and `recovery_target_action = 'pause'` on both. Start them
   and wait until both report they have reached the target.
4. Inspect `pg_prepared_xacts` on both. At the restore point no payment was
   *being decided* (decisions were paused while the points were taken). So every
   prepared gid either has a COMMIT row in shard A's `coord.decisions`
   (→ `COMMIT PREPARED` on both) or not (→ `ROLLBACK PREPARED` on both). The two
   shards are now consistent with each other.
5. Run the money checks (wallet sums per shard = ledger, every cross-shard gid
   present on both sides or on neither).
6. **Re-apply good work:** export the payments from the audit trail of the
   damaged production system that happened after the restore point and are not
   caused by the bad deploy. Finance reviews them, and they are re-applied as new
   transactions with a `DR_REPLAY` audit tag.
7. Promote the restored clusters (`pg_wal_replay_resume()`), switch traffic (with
   the epoch object if the site changes), keep the damaged cluster read-only for
   the investigation, then rebuild the standbys.

### R4 — Resolving in-doubt 2PC payments (F6, step 5 of R2)

For each gid found in `pg_prepared_xacts` or in `pay.legs` on either shard:

| State found | Action |
|---|---|
| `coord.decisions` says COMMIT | `COMMIT PREPARED` on every shard where it is prepared. If a shard lacks the leg entirely (it lagged), re-create the leg from the `pay.legs` row on the other shard. |
| One shard has the leg **committed** | The transaction was decided COMMIT, because participants only commit after the decision. Commit or re-create it on the other shard. |
| Prepared only, no decision, no commit anywhere | `ROLLBACK PREPARED` on all (presumed abort; no client was told "paid"). |

Every action writes an audit event `TWO_PC_RESOLVED` with the gid and the rule used.

## 8. Monitoring signals

| Signal | Threshold |
|---|---|
| `pg_stat_replication` write/flush/replay lag for `*-r1` | warn 15 s, page 30 s |
| `sync_state` — no `sync` standby for a shard | page immediately |
| `pg_stat_archiver.failed_count` increasing; age of last archived WAL | page if > 2 min |
| `pg_prepared_xacts` count > 0 and older than 60 s | page |
| Replication slot retained WAL (`pg_replication_slots`) | warn 50 GB |
| Patroni leader changes, etcd member health / quorum | page on any change |
| Commit latency p99 (shows F3 fallback to the cloud sync standby) | warn > 50 ms |
| Nightly backup job success, restore-test result | page on failure |
| `verify_audit` (hash-chain check) daily job | page on any broken `seq` |
| Data checksum failures in the server log | page |
| Finance reconciliation: wallet totals vs. ledger | page on mismatch |

## 9. Roles

| Role | Responsibility |
|---|---|
| Incident commander (on-call SRE lead) | Declares incidents, approves site failover (with the DB lead), owns timelines and communication with the other roles |
| DB on-call engineer | Runs R2/R3/R4, records LSNs and timestamps, rebuilds nodes |
| DB lead | Second approver for promotion and for degrading to async |
| Finance controller | Accepts measured data loss, approves replayed payments and 2PC fixes, owns 5-year audit retention |
| Security officer | Credential rotation, ransomware response, object-lock policy |
| Campus network / facilities | Confirms site status, performs network fencing and power-off |
| Communications (university IT) | Messages to students and staff, status page |

## 10. Test schedule

| Frequency | Test | Pass criterion |
|---|---|---|
| Daily (automated) | `verify_audit` on yesterday's export; a checksum check of last night's backup | No broken entry; checksums match |
| Weekly (automated) | Restore one shard's latest backup + WAL into a scratch cluster | Starts, row counts and wallet sums match production at that LSN |
| Monthly | PITR drill of **both** shards to the same `cp_` restore point (R3, steps 2–5) | Cross-shard check passes; time measured against the 6 h RTO |
| Quarterly | Campus failover: kill a primary (F2) and a sync standby (F3) under load | RTO < 15 min, no lost acknowledged payment (compare client log vs. DB) |
| Quarterly | 2PC drill: crash the coordinator between PREPARE and COMMIT on test wallets | R4 resolves every gid within 15 min |
| Twice a year | Full site failover to the cloud in a maintenance window (R2), then fail back | RTO ≤ 2 h, measured RPO ≤ 60 s, epoch guard blocks the old site |
| Yearly | Ransomware tabletop + a restore from the locked bucket using a clean account | Restore completes, and no one could delete locked objects |

## 11. Connection to the ARIES lab

The plan is ARIES spread over several machines. The **WAL rule** and **force at
commit** become `synchronous_commit = on`: a commit is acknowledged only when its
log record is durable, and here "durable" means on two servers. That is why a
single-server failure has RPO 0. **Redo / repeating history** is what every
standby does all the time: it replays the primary's WAL by **LSN**, and the
difference between the primary's LSN and `pg_last_wal_replay_lsn()` *is* the RPO
of a site failover, just as records after `flushedLSN` were the part lost in
`crash()`. **Checkpoints** set how far crash recovery must replay
(`checkpoint_timeout`). As the experiment showed, a long-running transaction —
or a stuck replication slot or 2PC prepared transaction — pins the WAL just as it
pinned `truncate_log()`, which is why prepared transactions and slot sizes are
monitored. **CLRs** guaranteed that nothing is undone twice even when recovery
itself crashed. R4 follows the same idea: each in-doubt payment is resolved
once, using a durable decision (the coordinator log, like a COMMIT record), and
the resolution is logged so that a second crash during reconciliation repeats no
work. Finally, the **audit trail** is kept separate from the WAL in both
designs: WAL is recycled after checkpoints and backups expire after 35 days, but
the hash-chained audit export is kept for 5 years.
