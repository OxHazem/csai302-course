"""A small, visibility-focused MVCC model for the Lab 7 code trace."""

# MVCC = Multi-Version Concurrency Control.
# Instead of overwriting a value, every commit ADDS a new version of it.
# Each transaction reads from a "snapshot": it only sees versions that were
# committed before it began. This lets readers and writers work at the same
# time without seeing each other's unfinished changes.

from dataclasses import dataclass, field


# frozen=True -> once a Version is created it can never be changed.
# Committed history is never edited, only appended to.
@dataclass(frozen=True)
class Version:
    """One committed value. Initial values use commit sequence zero."""

    value: int                    # the stored number
    commit_seq: int               # the commit sequence number that created this version
    writer_tx: int | None = None  # ID of the transaction that wrote it (None for initial data)


# Not frozen, because a transaction's state and pending writes change while it runs.
@dataclass
class Transaction:
    """State captured by one transaction in the teaching model."""

    tx_id: int          # unique transaction ID (1, 2, 3, ...)
    snapshot_seq: int   # the commit sequence at begin(); only versions <= this are visible
    state: str = "active"  # "active", "committed", or "aborted"
    # Private, uncommitted writes: key -> value. Only this transaction can see them.
    # default_factory gives each transaction its own new dict (not one shared dict).
    pending_writes: dict[str, int] = field(default_factory=dict)


class MiniMVCC:
    """An in-memory snapshot reader with staged writes and no conflict checks.

    This model demonstrates version visibility. Two transactions can write the
    same key from old snapshots and both commit; the later commit wins.
    """

    def __init__(self, initial: dict[str, int] | None = None) -> None:
        # Default starting data if none is given.
        if initial is None:
            initial = {"A": 100, "B": 50}

        # key -> list of all committed versions of that key (oldest first).
        self.versions: dict[str, list[Version]] = {}
        for key, value in initial.items():
            self._validate_key(key)
            self._validate_value(value)
            # Initial values are stored as version 0.
            self.versions[key] = [Version(value=value, commit_seq=0)]

        # tx_id -> Transaction object, for every transaction ever started.
        self.transactions: dict[int, Transaction] = {}
        # Global counter: goes up by 1 each time a transaction commits writes.
        self.commit_seq = 0
        # The ID the next begin() will hand out.
        self._next_tx_id = 1

    @staticmethod
    def _validate_key(key: object) -> None:
        # Keys must be non-empty strings like "A" or "B".
        if not isinstance(key, str) or not key:
            raise ValueError("keys must be non-empty strings")

    @staticmethod
    def _validate_value(value: object) -> None:
        # Values must be ints. bool is rejected separately because in Python
        # True/False are a subclass of int and would otherwise pass.
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("values must be integers")

    def _active_transaction(self, tx_id: int) -> Transaction:
        # Look up a transaction and make sure it is still running.
        # Using a committed/aborted/unknown transaction is an error.
        transaction = self.transactions.get(tx_id)
        if transaction is None or transaction.state != "active":
            raise RuntimeError(f"transaction {tx_id} is unknown or not active")
        return transaction

    def begin(self) -> int:
        """Start a transaction whose snapshot is the current commit sequence."""
        tx_id = self._next_tx_id
        self._next_tx_id += 1
        # The snapshot is taken HERE: the transaction will only ever see
        # versions committed at or before the current commit_seq.
        self.transactions[tx_id] = Transaction(tx_id, self.commit_seq)
        return tx_id

    def read(self, tx_id: int, key: str) -> int | None:
        """Read a private write first, then the newest version in the snapshot."""
        self._validate_key(key)
        transaction = self._active_transaction(tx_id)

        # 1) Read-your-own-writes: if this transaction already wrote the key,
        #    return that private value.
        if key in transaction.pending_writes:
            return transaction.pending_writes[key]

        # 2) Otherwise keep only the versions that existed when the snapshot
        #    was taken. Anything committed later is invisible.
        visible = [
            version
            for version in self.versions.get(key, [])
            if version.commit_seq <= transaction.snapshot_seq
        ]
        # Key does not exist (or did not exist yet in this snapshot).
        if not visible:
            return None
        # 3) Return the newest of the visible versions.
        return max(visible, key=lambda version: version.commit_seq).value

    def write(self, tx_id: int, key: str, value: int) -> None:
        """Stage a value privately; it becomes visible to others only at commit."""
        self._validate_key(key)
        self._validate_value(value)
        transaction = self._active_transaction(tx_id)
        # Only stored in this transaction's private dict; committed history
        # is not touched until commit().
        # NOTE: there is no conflict check here or in commit(), so a stale
        # writer can overwrite a newer value (the "later commit wins" gap).
        transaction.pending_writes[key] = value

    def commit(self, tx_id: int) -> int:
        """Publish staged values at one sequence, or finish a read-only transaction."""
        transaction = self._active_transaction(tx_id)
        if transaction.pending_writes:
            # All writes of this transaction share ONE new sequence number,
            # so they become visible together.
            next_seq = self.commit_seq + 1
            # Sorted so versions are appended in a repeatable (key) order.
            for key, value in sorted(transaction.pending_writes.items()):
                # setdefault creates an empty list for brand-new keys.
                self.versions.setdefault(key, []).append(
                    Version(value=value, commit_seq=next_seq, writer_tx=tx_id)
                )
            self.commit_seq = next_seq
        # A read-only transaction (no writes) does not advance commit_seq.
        transaction.pending_writes.clear()
        transaction.state = "committed"
        return self.commit_seq

    def rollback(self, tx_id: int) -> None:
        """Discard staged values and close the transaction."""
        transaction = self._active_transaction(tx_id)
        # Throw away private writes; nothing was ever added to self.versions.
        transaction.pending_writes.clear()
        transaction.state = "aborted"


def main() -> None:
    """Print a repeatable interleaving used in the lab guide."""
    store = MiniMVCC()  # starts with A = 100, B = 50 at sequence 0

    # T1 and T2 both take their snapshot at sequence 0.
    first = store.begin()
    second = store.begin()
    print(f"T{first} and T{second} begin at sequence {store.commit_seq}.")
    print(f"T{first} reads A = {store.read(first, 'A')}")  # 100

    # T1 stages A = 80 privately; only T1 can see it.
    store.write(first, "A", 80)
    print(f"T{first} stages A = 80 and reads its own write: {store.read(first, 'A')}")  # 80
    print(f"T{second} reads A before T{first} commits: {store.read(second, 'A')}")  # 100

    # T1 commits: A = 80 becomes a new version at sequence 1.
    print(f"T{first} commits at sequence {store.commit(first)}")

    # T2's snapshot is still 0, so it keeps seeing the old value.
    print(f"T{second} still reads its snapshot value: {store.read(second, 'A')}")  # 100

    # T3 starts after the commit, so its snapshot is 1 and it sees 80.
    third = store.begin()
    print(f"T{third} begins at sequence {store.transactions[third].snapshot_seq}")
    print(f"T{third} reads A = {store.read(third, 'A')}")  # 80

    # Read-only commits do not change the sequence number.
    print(f"Read-only T{second} commits at sequence {store.commit(second)}")
    print(f"T{third} commits at sequence {store.commit(third)}")


# Run the demo only when this file is executed directly (not when imported by tests).
if __name__ == "__main__":
    main()
