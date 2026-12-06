"""Practice 8: a recoverable multi-key page store.

What survives a crash (durable):
    * ``_disk``           data pages on disk: {page_id: DiskPage(values, page_lsn)}
    * the durable log     every record in ``_log`` with lsn <= ``_flushed_lsn``
    * ``_master_lsn``     LSN of the last complete checkpoint's CKPT_BEGIN
    * ``_audit``          the hash-chained audit trail
    * ``_next_tx_id``     a durable transaction-ID counter (like a control file)

What a crash destroys (volatile):
    * the log tail (records with lsn > ``_flushed_lsn``)
    * ``_buffer``         the buffer pool: {page_id: Frame}
    * ``_txns``           the active transaction table (ATT)
    * ``crash_points``    injected failure points

Buffer policy is steal / no-force, made safe by the WAL rule. Recovery is ARIES:
analysis -> redo (repeat history) -> undo with compensation log records (CLRs).
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import json
from dataclasses import dataclass, field

BEGIN = "BEGIN"
UPDATE = "UPDATE"
COMMIT = "COMMIT"
ABORT = "ABORT"
CLR = "CLR"
END = "END"
CKPT_BEGIN = "CKPT_BEGIN"
CKPT_END = "CKPT_END"
REDOABLE = (UPDATE, CLR)

GENESIS_HASH = "0" * 64
DEFAULT_PAGES = {"P1": {"alice": 100, "bob": 50}, "P2": {"carol": 70, "dave": 30}}


class SimulatedCrash(Exception):
    """Raised at an injected crash point (see crash_points in STUDENT_TASK.md)."""


# ----------------------------------------------------------------- small records
@dataclass
class DiskPage:
    """A page as stored on disk: every key's value plus the page LSN."""

    values: dict[str, int]
    page_lsn: int = 0


@dataclass
class Frame:
    """A page held in the buffer pool."""

    values: dict[str, int]
    page_lsn: int
    dirty: bool = False
    rec_lsn: int | None = None  # first LSN that dirtied the frame since it was last clean


@dataclass
class TxEntry:
    """One row of the active transaction table (ATT)."""

    tx_id: int
    user: str | None
    status: str  # "running", "committed", or "aborting"
    last_lsn: int
    first_lsn: int | None = None  # the LSN of this transaction's BEGIN record
    savepoints: dict[int, int] = field(default_factory=dict)  # token -> lastLSN at savepoint


# ------------------------------------------------------------------------ store
class RecoverableStore:
    """A multi-key page store with WAL, savepoints, ARIES recovery, truncation, and auditing."""

    def __init__(self, pages: dict[str, dict[str, int]] | None = None):
        self.crash_points: set[str] = set()
        if pages is None:
            pages = DEFAULT_PAGES
        if not isinstance(pages, dict):
            raise ValueError("pages must be a dict of {page_id: {key: int}}")

        # durable state
        self._disk: dict[str, DiskPage] = {}
        self._key_page: dict[str, str] = {}  # catalog: which page holds each key
        for page_id, values in pages.items():
            self._check_name(page_id, "page id")
            if not isinstance(values, dict):
                raise ValueError(f"page {page_id!r} must map keys to integers")
            for key, value in values.items():
                self._check_name(key, "key")
                self._check_value(value)
                if key in self._key_page:
                    raise ValueError(f"key {key!r} appears on more than one page")
                self._key_page[key] = page_id
            self._disk[page_id] = DiskPage(dict(values), 0)

        self._log: list[dict] = []  # present log records, contiguous LSNs, oldest first
        self._next_lsn = 1
        self._flushed_lsn = 0
        self._master_lsn = 0
        self._audit: list[dict] = []
        self._next_tx_id = 1

        # volatile state
        self._buffer: dict[str, Frame] = {}
        self._txns: dict[int, TxEntry] = {}
        self._crashed = False
        self._next_savepoint = 1

        # statistics for the experiment
        self.records_written = 0

    # ================================================================ validation
    @staticmethod
    def _check_name(name: object, what: str) -> None:
        """Page ids, keys, and users must be non-empty strings."""
        if not isinstance(name, str) or not name:
            raise ValueError(f"{what} must be a non-empty string")

    @staticmethod
    def _check_value(value: object) -> None:
        """Values must be real integers; bool is a subclass of int, so reject it explicitly."""
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("values must be integers")

    def _require_up(self) -> None:
        """Most methods are illegal between crash() and a completed recover()."""
        if self._crashed:
            raise RuntimeError("the system has crashed; call recover() first")

    def _active(self, tx_id: int) -> TxEntry:
        """Return the ATT entry of a running transaction, or raise RuntimeError."""
        self._require_up()
        entry = self._txns.get(tx_id) if isinstance(tx_id, int) else None
        if entry is None or entry.status != "running":
            raise RuntimeError(f"transaction {tx_id!r} is unknown or no longer running")
        return entry

    def _page_of(self, key: str) -> str:
        """Validate a key and return the page that holds it."""
        self._check_name(key, "key")
        if key not in self._key_page:
            raise KeyError(key)
        return self._key_page[key]

    def _crash_point(self, name: str) -> None:
        """Fire an injected crash point once, if it is armed."""
        if name in self.crash_points:
            self.crash_points.discard(name)
            raise SimulatedCrash(name)

    # ======================================================================= log
    def _append(self, kind: str, **fields) -> dict:
        """Append one record to the (volatile) log tail and return it."""
        record = {
            "lsn": self._next_lsn, "kind": kind, "tx": None, "prev": None, "page": None,
            "key": None, "before": None, "after": None, "undo_next": None,
        }
        record.update(fields)
        self._log.append(record)
        self._next_lsn += 1
        self.records_written += 1
        return record

    def _first_lsn(self) -> int:
        """LSN of the oldest record still present (or the next LSN if the log is empty)."""
        return self._log[0]["lsn"] if self._log else self._next_lsn

    def _get(self, lsn: int) -> dict:
        """Look a record up by LSN. LSNs are contiguous, so this is an index computation."""
        index = lsn - self._first_lsn()
        if lsn < 1 or not 0 <= index < len(self._log):
            raise KeyError(f"log record {lsn} is not present")
        return self._log[index]

    def _scan(self, start: int):
        """Yield the present records with lsn >= start, oldest first."""
        for index in range(max(start - self._first_lsn(), 0), len(self._log)):
            yield self._log[index]

    def _force(self, up_to: int) -> None:
        """Make the log durable through LSN ``up_to`` (never beyond the last record)."""
        last = self._next_lsn - 1
        self._flushed_lsn = max(self._flushed_lsn, min(up_to, last))

    # =============================================================== buffer pool
    def _fetch(self, page_id: str) -> Frame:
        """Return the buffered frame of a page, reading it from disk on a miss."""
        frame = self._buffer.get(page_id)
        if frame is None:
            stored = self._disk[page_id]
            frame = Frame(dict(stored.values), stored.page_lsn)
            self._buffer[page_id] = frame
        return frame

    def _apply(self, page_id: str, key: str, value: int, lsn: int) -> None:
        """Change one key in the buffered page and stamp the page with ``lsn``."""
        frame = self._fetch(page_id)
        frame.values[key] = value
        frame.page_lsn = lsn
        if not frame.dirty:  # recLSN is the *first* change since the page was clean
            frame.dirty = True
            frame.rec_lsn = lsn

    def _dirty_page_table(self) -> dict[str, int]:
        """The DPT: {page_id: recLSN} for every dirty buffered page."""
        return {p: f.rec_lsn for p, f in sorted(self._buffer.items()) if f.dirty}

    # ========================================================== normal operation
    def begin(self, user: str) -> int:
        """Log BEGIN with the user and add the transaction to the ATT."""
        self._require_up()
        self._check_name(user, "user")
        tx_id = self._next_tx_id
        self._next_tx_id += 1  # durable counter: never reused, even after a crash
        record = self._append(BEGIN, tx=tx_id, user=user)
        self._txns[tx_id] = TxEntry(tx_id, user, "running", record["lsn"], record["lsn"])
        return tx_id

    def read(self, tx_id: int, key: str) -> int:
        """Return the key's current value through the buffer pool."""
        self._active(tx_id)
        page_id = self._page_of(key)
        return self._fetch(page_id).values[key]

    def write(self, tx_id: int, key: str, value: int) -> int:
        """Log an UPDATE (before and after image), then apply it to the buffered page."""
        entry = self._active(tx_id)
        page_id = self._page_of(key)
        self._check_value(value)
        frame = self._fetch(page_id)
        record = self._append(
            UPDATE, tx=tx_id, prev=entry.last_lsn, page=page_id, key=key,
            before=frame.values[key], after=value,
        )
        self._apply(page_id, key, value, record["lsn"])  # log first, then the page
        entry.last_lsn = record["lsn"]
        return record["lsn"]

    def savepoint(self, tx_id: int) -> int:
        """Return a token that marks the transaction's current position (its lastLSN)."""
        entry = self._active(tx_id)
        token = self._next_savepoint
        self._next_savepoint += 1  # tokens are unique across all transactions
        entry.savepoints[token] = entry.last_lsn
        return token

    def rollback_to(self, tx_id: int, savepoint: int) -> int:
        """Undo, newest first, every effective update made after the savepoint."""
        entry = self._active(tx_id)
        if isinstance(savepoint, bool) or savepoint not in entry.savepoints:
            raise ValueError(f"savepoint {savepoint!r} is unknown or was released")
        mark = entry.savepoints[savepoint]
        written = self._rollback(entry, stop_after=mark)
        # release savepoints created after the target; the target itself stays usable
        entry.savepoints = {t: lsn for t, lsn in entry.savepoints.items() if t <= savepoint}
        return written

    def commit(self, tx_id: int) -> int:
        """Force the log through COMMIT, write the audit entries, then write END."""
        entry = self._active(tx_id)
        record = self._append(COMMIT, tx=tx_id, prev=entry.last_lsn)
        self._force(record["lsn"])  # the transaction is durable from here on
        entry.status = "committed"
        entry.last_lsn = record["lsn"]
        self._crash_point("commit:after-log-flush")
        self._audit_commit(tx_id, entry.user, record["lsn"])
        self._append(END, tx=tx_id, prev=record["lsn"])
        del self._txns[tx_id]
        return record["lsn"]

    def abort(self, tx_id: int) -> None:
        """Roll back the whole transaction with CLRs, write END and an ABORT audit entry."""
        entry = self._active(tx_id)
        record = self._append(ABORT, tx=tx_id, prev=entry.last_lsn)
        entry.status = "aborting"
        entry.last_lsn = record["lsn"]
        self._rollback(entry, stop_after=0)
        self._finish_rollback(entry, "ABORT")

    # ---------------------------------------------------------------- undo help
    def _undo_record(self, record: dict, entry: TxEntry) -> tuple[int | None, dict | None]:
        """Undo one record of ``entry``'s chain. Returns (next LSN to visit, CLR or None).

        UPDATE -> write a CLR that restores ``before``; continue at the update's prev.
        CLR    -> already compensated; jump to its undo_next (never undo twice).
        BEGIN  -> nothing older; stop.
        other  -> (ABORT) continue at prev.
        """
        kind = record["kind"]
        if kind == UPDATE:
            clr = self._append(
                CLR, tx=entry.tx_id, prev=entry.last_lsn, page=record["page"],
                key=record["key"], before=record["after"], after=record["before"],
                undo_next=record["prev"],
            )
            self._apply(record["page"], record["key"], record["before"], clr["lsn"])
            entry.last_lsn = clr["lsn"]
            return record["prev"], clr
        if kind == CLR:
            return record["undo_next"], None
        if kind == BEGIN:
            return None, None
        return record["prev"], None

    def _rollback(self, entry: TxEntry, stop_after: int) -> int:
        """Walk the undo chain from lastLSN and undo every record with lsn > stop_after."""
        written = 0
        lsn = entry.last_lsn
        while lsn is not None and lsn > stop_after:
            lsn, clr = self._undo_record(self._get(lsn), entry)
            written += clr is not None
        return written

    def _finish_rollback(self, entry: TxEntry, event: str) -> None:
        """END record, audit entry (ABORT or RECOVERY_ROLLBACK), drop from the ATT."""
        self._append(END, tx=entry.tx_id, prev=entry.last_lsn)
        self._audit_append(event, entry.tx_id, self._user_of(entry))
        del self._txns[entry.tx_id]

    def _effective_updates(self, last_lsn: int) -> list[dict]:
        """UPDATE records still in effect on a chain ending at ``last_lsn``, oldest first."""
        updates = []
        lsn: int | None = last_lsn
        while lsn is not None:
            record = self._get(lsn)
            if record["kind"] == UPDATE:
                updates.append(record)
                lsn = record["prev"]
            elif record["kind"] == CLR:
                lsn = record["undo_next"]  # skip everything this CLR compensated
            elif record["kind"] == BEGIN:
                lsn = None
            else:
                lsn = record["prev"]
        return updates[::-1]

    # =================================================================== storage
    def flush_log(self) -> None:
        """Make every log record durable. Allowed while crashed."""
        self._force(self._next_lsn - 1)

    def flush_page(self, page_id: str) -> bool:
        """Obey the WAL rule (log through pageLSN first), then write the whole page to disk."""
        self._require_up()
        self._check_name(page_id, "page id")
        if page_id not in self._disk:
            raise KeyError(page_id)
        frame = self._buffer.get(page_id)
        if frame is None or not frame.dirty:
            return False
        self._force(frame.page_lsn)  # WAL: the log describing the page goes first
        self._disk[page_id] = DiskPage(dict(frame.values), frame.page_lsn)
        frame.dirty = False
        frame.rec_lsn = None
        return True

    def checkpoint(self) -> int:
        """Write a fuzzy checkpoint (ATT + DPT copies) and update the master record."""
        self._require_up()
        begin = self._append(CKPT_BEGIN)
        att = [
            {"tx": t, "user": e.user, "status": e.status, "last_lsn": e.last_lsn,
             "first_lsn": e.first_lsn}
            for t, e in sorted(self._txns.items())
        ]
        end = self._append(CKPT_END, att=att, dpt=self._dirty_page_table())
        self._force(end["lsn"])
        self._master_lsn = begin["lsn"]  # only after CKPT_END is durable
        return begin["lsn"]

    def truncate_log(self) -> int:
        """Discard log records recovery can no longer need; return the first LSN kept."""
        self._require_up()
        first = self._first_lsn()
        if not self._master_lsn:
            return first  # no checkpoint yet: analysis would need the whole log
        candidates = [
            self._master_lsn,             # the checkpoint and everything after it
            self._flushed_lsn + 1,        # never drop a record that is not durable
            *self._dirty_page_table().values(),  # redo may start at the oldest recLSN
            *(e.first_lsn for e in self._txns.values() if e.first_lsn is not None),
        ]
        keep_from = max(min(candidates), first)
        del self._log[: keep_from - first]
        return keep_from

    def crash(self) -> None:
        """Lose all volatile state: the log tail, the buffer pool, the ATT, crash_points."""
        self._log = [r for r in self._log if r["lsn"] <= self._flushed_lsn]
        self._next_lsn = self._flushed_lsn + 1  # lost LSNs may be reused
        self._buffer.clear()
        self._txns.clear()
        self.crash_points.clear()
        self._crashed = True

    # ================================================================== recovery
    def recover(self, undo_limit: int | None = None) -> dict:
        """Run ARIES restart: analysis, redo, then undo of all losers."""
        if not self._crashed:
            raise RuntimeError("recover() is only valid after crash()")
        if undo_limit is not None and (
            isinstance(undo_limit, bool) or not isinstance(undo_limit, int) or undo_limit < 0
        ):
            raise ValueError("undo_limit must be a non-negative integer or None")
        # restart from disk + log; anything left by an earlier, incomplete pass is rebuilt
        self._buffer.clear()
        self._txns.clear()

        report = {
            "winners": [], "losers": [], "redo_applied": [], "clrs_written": [],
            "complete": False, "analysis_start": None, "analysis_scanned": 0,
            "redo_start": None, "redo_examined": 0, "redo_skipped": [], "audit_repaired": [],
        }
        dpt = self._analysis(report)
        self._redo(report, dpt)
        self._undo(report, undo_limit)
        if report["complete"]:
            self.flush_log()
            self._crashed = False
        return report

    def _analysis(self, report: dict) -> dict[str, int]:
        """Rebuild the ATT and DPT from the master checkpoint; finish winners, mark losers."""
        start = self._master_lsn or self._first_lsn()
        report["analysis_start"] = start
        att: dict[int, TxEntry] = {}
        dpt: dict[str, int] = {}
        for record in self._scan(start):
            report["analysis_scanned"] += 1
            kind = record["kind"]
            if kind == CKPT_END:
                for row in record["att"]:
                    att.setdefault(row["tx"], TxEntry(
                        row["tx"], row["user"], row["status"], row["last_lsn"], row["first_lsn"]))
                for page_id, rec_lsn in record["dpt"].items():
                    dpt.setdefault(page_id, rec_lsn)
                continue
            if record["tx"] is None:
                continue  # CKPT_BEGIN
            tx_id = record["tx"]
            entry = att.setdefault(tx_id, TxEntry(tx_id, None, "running", record["lsn"]))
            entry.last_lsn = record["lsn"]
            if kind == BEGIN:
                entry.user, entry.first_lsn = record["user"], record["lsn"]
            elif kind == COMMIT:
                entry.status = "committed"
            elif kind == ABORT:
                entry.status = "aborting"
            elif kind == END:
                del att[tx_id]
            if kind in REDOABLE:
                dpt.setdefault(record["page"], record["lsn"])

        self._txns = att
        for tx_id, entry in sorted(att.items()):
            if entry.status == "committed":
                # COMMIT is durable but END is not: repair the audit trail once, then END.
                if not self._audit_has("COMMIT", tx_id):
                    commit = self._get(entry.last_lsn)
                    self._audit_commit(tx_id, self._user_of(entry), commit["lsn"])
                    report["audit_repaired"].append(tx_id)
                self._append(END, tx=tx_id, prev=entry.last_lsn)
                del self._txns[tx_id]
                report["winners"].append(tx_id)
            else:
                if entry.status == "running":
                    abort = self._append(ABORT, tx=tx_id, prev=entry.last_lsn)
                    entry.status = "aborting"
                    entry.last_lsn = abort["lsn"]
                report["losers"].append(tx_id)
        return dpt

    def _redo(self, report: dict, dpt: dict[str, int]) -> None:
        """Repeat history from the oldest recLSN, using the three ARIES skip tests."""
        if not dpt:
            return
        # records older than the first present LSN were truncated, which is only
        # allowed once their effects are on disk, so the scan may start later
        start = max(min(dpt.values()), self._first_lsn())
        report["redo_start"] = start
        for record in self._scan(start):
            if record["kind"] not in REDOABLE:
                continue
            report["redo_examined"] += 1
            page_id, lsn = record["page"], record["lsn"]
            if page_id not in dpt:
                report["redo_skipped"].append((lsn, "not in DPT"))
                continue
            if lsn < dpt[page_id]:
                report["redo_skipped"].append((lsn, "LSN < recLSN"))
                continue
            frame = self._fetch(page_id)
            if frame.page_lsn >= lsn:
                report["redo_skipped"].append((lsn, "pageLSN >= LSN"))
                continue
            frame.values[record["key"]] = record["after"]
            frame.page_lsn = lsn
            if not frame.dirty:
                frame.dirty = True
                frame.rec_lsn = dpt[page_id]
            report["redo_applied"].append(lsn)

    def _undo(self, report: dict, undo_limit: int | None) -> None:
        """Undo all losers in one pass, always taking the largest LSN still to undo."""
        heap = [-entry.last_lsn for entry in self._txns.values()]
        heapq.heapify(heap)
        while heap:
            if undo_limit is not None and len(report["clrs_written"]) >= undo_limit:
                return  # simulate a failure during recovery; complete stays False
            record = self._get(-heapq.heappop(heap))
            entry = self._txns[record["tx"]]
            next_lsn, clr = self._undo_record(record, entry)
            if clr is not None:
                report["clrs_written"].append(clr["lsn"])
            if next_lsn is None:
                self._finish_rollback(entry, "RECOVERY_ROLLBACK")
            else:
                heapq.heappush(heap, -next_lsn)
        report["complete"] = True

    # ===================================================================== audit
    @staticmethod
    def _digest(body: dict) -> str:
        """SHA-256 of the canonical JSON form of an entry without its hash."""
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def _audit_append(self, event: str, tx_id: int, user: str | None, **detail) -> dict:
        """Append one hash-chained audit entry."""
        body = {
            "seq": len(self._audit) + 1, "event": event, "tx": tx_id,
            "user": user if user is not None else "unknown", **detail,
            "prev_hash": self._audit[-1]["hash"] if self._audit else GENESIS_HASH,
        }
        entry = {**body, "hash": self._digest(body)}
        self._audit.append(entry)
        return entry

    def _audit_has(self, event: str, tx_id: int) -> bool:
        return any(e["event"] == event and e["tx"] == tx_id for e in self._audit)

    def _audit_commit(self, tx_id: int, user: str | None, commit_lsn: int) -> None:
        """One UPDATE entry per update still in effect (oldest first), then COMMIT."""
        if self._audit_has("COMMIT", tx_id):
            return  # idempotent: safe to call again after any number of crashes
        commit = self._get(commit_lsn)
        for record in self._effective_updates(commit["prev"]):
            self._audit_append(
                "UPDATE", tx_id, user, key=record["key"], page=record["page"],
                before=record["before"], after=record["after"], lsn=record["lsn"],
            )
        self._audit_append("COMMIT", tx_id, user, lsn=commit_lsn)

    def _user_of(self, entry: TxEntry) -> str:
        """The user given to begin(); fall back to the BEGIN record if the ATT lacks it."""
        if entry.user is None:
            for record in self._log:
                if record["kind"] == BEGIN and record["tx"] == entry.tx_id:
                    entry.user = record["user"]
                    break
        return entry.user if entry.user is not None else "unknown"

    def audit_entries(self) -> list[dict]:
        """Return copies of the audit entries, so callers cannot change the store."""
        return copy.deepcopy(self._audit)

    def verify_audit(self, entries: list[dict] | None = None) -> int | None:
        """Return the seq of the first entry whose hash or prev_hash is wrong, or None."""
        if entries is None:
            entries = self._audit
        previous = GENESIS_HASH
        for position, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                return position
            body = {k: v for k, v in entry.items() if k != "hash"}
            try:
                digest = self._digest(body)
            except (TypeError, ValueError):
                digest = None
            if body.get("prev_hash") != previous or digest != entry.get("hash"):
                return entry.get("seq", position)
            previous = entry["hash"]
        return None

    # ================================================================ inspection
    def snapshot(self) -> dict[str, int]:
        """Current value of every key: buffered pages override disk."""
        values: dict[str, int] = {}
        for page_id, stored in self._disk.items():
            frame = self._buffer.get(page_id)
            values.update(frame.values if frame is not None else stored.values)
        return values

    def disk_snapshot(self) -> dict[str, int]:
        """Value of every key as stored on disk."""
        values: dict[str, int] = {}
        for stored in self._disk.values():
            values.update(stored.values)
        return values

    def log_records(self) -> list[dict]:
        """Return copies of the log that is still present, oldest first."""
        return copy.deepcopy(self._log)

    # extra read-only helpers used by the experiment and the report
    @property
    def flushed_lsn(self) -> int:
        return self._flushed_lsn

    @property
    def master_lsn(self) -> int:
        return self._master_lsn
