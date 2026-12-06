"""Starter API for Practice 7. Complete the methods without changing their signatures."""

from dataclasses import dataclass, field


class WriteConflict(Exception):
    """A committed change is newer than this transaction's snapshot."""


# Marker for "this key is deleted". Used both in pending changes and in
# committed history, so a delete is just another version of the key.
class _Tombstone:
    def __repr__(self) -> str:
        return "TOMBSTONE"


TOMBSTONE = _Tombstone()

# Which operations each trusted application role may perform.
# begin/read/commit/rollback are allowed for every known role.
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "reader": frozenset(),
    "writer": frozenset({"write"}),
    "admin": frozenset({"write", "delete"}),
}


@dataclass(frozen=True)
class StoredVersion:
    """One committed version. `value` is an int, or TOMBSTONE for a delete."""

    value: object
    commit_seq: int
    writer_tx: int | None = None


@dataclass
class TxState:
    """A transaction: its role, snapshot, state, and private staged changes."""

    tx_id: int
    role: str
    snapshot_seq: int
    state: str = "active"  # "active", "committed", or "aborted"
    # key -> int value, or TOMBSTONE for a staged delete
    pending: dict[str, object] = field(default_factory=dict)


class SnapshotStore:
    """Snapshot store with role checks, tombstones, and atomic conflict handling."""

    def __init__(self, initial: dict[str, int] | None = None):
        self._commit_seq = 0
        self._next_tx_id = 1
        self._versions: dict[str, list[StoredVersion]] = {}
        self._transactions: dict[int, TxState] = {}

        if initial is None:
            initial = {"A": 100, "B": 50}
        # Validate everything first so a bad input leaves no half-built store.
        for key, value in initial.items():
            self._validate_key(key)
            self._validate_value(value)
        for key, value in initial.items():
            self._versions[key] = [StoredVersion(value=value, commit_seq=0)]

    # ----- validation helpers -------------------------------------------------

    @staticmethod
    def _validate_key(key: object) -> None:
        if not isinstance(key, str) or not key:
            raise ValueError("keys must be non-empty strings")

    @staticmethod
    def _validate_value(value: object) -> None:
        # bool is a subclass of int in Python, so reject it explicitly.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("values must be integers")

    def _active(self, tx_id: int) -> TxState:
        tx = self._transactions.get(tx_id)
        if tx is None or tx.state != "active":
            raise RuntimeError(f"transaction {tx_id} is unknown or not active")
        return tx

    @staticmethod
    def _require(tx: TxState, operation: str) -> None:
        if operation not in ROLE_PERMISSIONS[tx.role]:
            raise PermissionError(f"role {tx.role!r} may not {operation}")

    # ----- public API ---------------------------------------------------------

    def begin(self, role: str) -> int:
        if role not in ROLE_PERMISSIONS:
            raise PermissionError(f"unknown role {role!r}")
        tx_id = self._next_tx_id
        self._next_tx_id += 1
        # The snapshot is the commit sequence at the moment of begin().
        self._transactions[tx_id] = TxState(tx_id, role, self._commit_seq)
        return tx_id

    def read(self, tx_id: int, key: str) -> int | None:
        self._validate_key(key)
        tx = self._active(tx_id)

        # Read-your-own-writes (including your own staged delete).
        if key in tx.pending:
            staged = tx.pending[key]
            return None if staged is TOMBSTONE else staged

        # Newest committed version that existed when the snapshot was taken.
        newest = None
        for version in self._versions.get(key, []):
            if version.commit_seq <= tx.snapshot_seq:
                newest = version  # history is appended in commit order
        if newest is None or newest.value is TOMBSTONE:
            return None
        return newest.value

    def write(self, tx_id: int, key: str, value: int) -> None:
        self._validate_key(key)
        self._validate_value(value)
        tx = self._active(tx_id)
        self._require(tx, "write")
        tx.pending[key] = value

    def delete(self, tx_id: int, key: str) -> None:
        self._validate_key(key)
        tx = self._active(tx_id)
        self._require(tx, "delete")
        # Deleting a missing key is allowed; it still "touches" the key.
        tx.pending[key] = TOMBSTONE

    def commit(self, tx_id: int) -> int:
        tx = self._active(tx_id)

        # Read-only transaction: nothing to publish, sequence does not move.
        if not tx.pending:
            tx.state = "committed"
            return self._commit_seq

        # First-committer-wins: check EVERY touched key before publishing
        # anything, so a conflict on one key prevents a partial commit.
        for key in tx.pending:
            history = self._versions.get(key, [])
            if history and history[-1].commit_seq > tx.snapshot_seq:
                tx.pending.clear()
                tx.state = "aborted"
                raise WriteConflict(
                    f"transaction {tx_id}: key {key!r} changed after snapshot "
                    f"{tx.snapshot_seq} (now at {history[-1].commit_seq})"
                )

        # No conflicts: publish all changes at one new sequence number.
        next_seq = self._commit_seq + 1
        for key, value in sorted(tx.pending.items()):
            self._versions.setdefault(key, []).append(
                StoredVersion(value=value, commit_seq=next_seq, writer_tx=tx_id)
            )
        self._commit_seq = next_seq
        tx.pending.clear()
        tx.state = "committed"
        return next_seq

    def rollback(self, tx_id: int) -> None:
        tx = self._active(tx_id)
        tx.pending.clear()
        tx.state = "aborted"
