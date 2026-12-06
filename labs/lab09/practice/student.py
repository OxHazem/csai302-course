"""Practice 9 — an in-memory sharded, replicated vector store.

Pieces (each one is a section below):

* a consistent-hash ring with ``vnodes`` points per node        -> ``placement``
* ``replication`` copies per document, a write quorum           -> ``upsert`` / ``upsert_many``
* two-phase commit for batches (capacity votes)                  -> ``_two_phase_commit``
* crash failures and anti-entropy repair                         -> ``fail`` / ``recover``
* membership changes with rebalancing                            -> ``add_node`` / ``remove_node``
* scatter-gather exact k-NN by cosine similarity                 -> ``search``

Versions: the store is used from one process, so the coordinator hands out versions from a
single counter (a logical clock). "Newer" simply means "larger version number".
"""

from __future__ import annotations

import bisect
import hashlib
import math
from dataclasses import dataclass

import numpy as np


class Unavailable(Exception):
    """Not enough live replicas to accept a write, or none to serve a read."""


class TransactionAborted(Exception):
    """A batch was rolled back; none of its documents were written."""


# --------------------------------------------------------------------------- helpers
def _stable_hash(key: str) -> int:
    """64-bit position on the ring. blake2b is the same in every run (unlike hash())."""
    return int.from_bytes(hashlib.blake2b(key.encode("utf-8"), digest_size=8).digest(), "big")


def _is_int(value) -> bool:
    return isinstance(value, (int, np.integer)) and not isinstance(value, (bool, np.bool_))


@dataclass(frozen=True)
class Copy:
    """One stored version of a document. Frozen, so nodes can share the same object safely."""
    version: int
    vector: np.ndarray  # unit length, read-only
    text: str


class Node:
    """One machine: its documents, an up/down flag, and the participant side of 2PC."""

    def __init__(self, name: str):
        self.name = name
        self.up = True
        self.docs: dict[str, Copy] = {}
        self.pending: dict[int, dict[str, Copy]] = {}  # tx id -> staged share of a batch
        self._cache: tuple[list[str], np.ndarray] | None = None

    # storage
    def put(self, doc_id: str, copy: Copy) -> None:
        self.docs[doc_id] = copy
        self._cache = None

    def drop(self, doc_id: str) -> None:
        if self.docs.pop(doc_id, None) is not None:
            self._cache = None

    def matrix(self, dim: int) -> tuple[list[str], np.ndarray]:
        """Sorted ids and the matching (n, dim) matrix of unit vectors, rebuilt only after a change."""
        if self._cache is None:
            ids = sorted(self.docs)
            mat = (np.stack([self.docs[d].vector for d in ids]) if ids
                   else np.empty((0, dim)))
            self._cache = (ids, mat)
        return self._cache

    # two-phase commit, participant side
    def prepare(self, tx: int, share: dict[str, Copy], capacity: int | None) -> bool:
        """Phase 1: vote YES (and stage the share) or NO if it would overflow the node."""
        new_ids = sum(1 for d in share if d not in self.docs)  # a replacement adds nothing
        if capacity is not None and len(self.docs) + new_ids > capacity:
            return False
        self.pending[tx] = share
        return True

    def commit(self, tx: int) -> None:
        for doc_id, copy in self.pending.pop(tx).items():
            self.put(doc_id, copy)

    def abort(self, tx: int) -> None:
        self.pending.pop(tx, None)


# --------------------------------------------------------------------------- the store
class ShardedVectorStore:
    """Consistent-hash placement, replicas with a write quorum, scatter-gather k-NN, 2PC batches."""

    def __init__(self, nodes, dim: int, *, replication: int = 3, write_quorum: int = 2,
                 vnodes: int = 64, capacity: int | None = None):
        names = list(nodes)
        if any(not isinstance(n, str) or not n for n in names):
            raise ValueError("node names must be non-empty strings")
        if len(set(names)) != len(names):
            raise ValueError("node names must be distinct")
        if not _is_int(dim) or dim <= 0:
            raise ValueError("dim must be a positive integer")
        if not (_is_int(replication) and _is_int(write_quorum)):
            raise ValueError("replication and write_quorum must be integers")
        if not 1 <= write_quorum <= replication <= len(names):
            raise ValueError("need 1 <= write_quorum <= replication <= len(nodes)")
        if not _is_int(vnodes) or vnodes <= 0:
            raise ValueError("vnodes must be a positive integer")
        if capacity is not None and (not _is_int(capacity) or capacity < 0):
            raise ValueError("capacity must be None or a non-negative integer")

        self.dim = int(dim)
        self.replication = int(replication)
        self.write_quorum = int(write_quorum)
        self.vnodes = int(vnodes)
        self.capacity = capacity

        self._nodes: dict[str, Node] = {}
        self._ring: list[tuple[int, str]] = []  # sorted (position, node name)
        self._positions: list[int] = []         # the positions alone, for bisect
        self._placement_cache: dict[str, list[str]] = {}
        self._written: set[str] = set()         # every id that was ever committed
        self._clock = 0                         # version counter
        self._next_tx = 1
        self.last_transaction: dict | None = None  # votes and decision of the last 2PC

        for name in names:
            self._nodes[name] = Node(name)
            self._ring_add(name)

    # ------------------------------------------------------------------ the ring
    def _ring_add(self, name: str) -> None:
        for i in range(self.vnodes):
            bisect.insort(self._ring, (_stable_hash(f"{name}#{i}"), name))
        self._ring_changed()

    def _ring_remove(self, name: str) -> None:
        self._ring = [point for point in self._ring if point[1] != name]
        self._ring_changed()

    def _ring_changed(self) -> None:
        self._positions = [pos for pos, _ in self._ring]
        self._placement_cache.clear()

    def placement(self, doc_id: str) -> list[str]:
        """The ``replication`` distinct nodes met walking clockwise from the doc's hash.

        Depends only on the ring, never on which nodes are up. The first one is the primary.
        """
        self._check_id(doc_id)
        cached = self._placement_cache.get(doc_id)
        if cached is not None:
            return list(cached)
        start = bisect.bisect_right(self._positions, _stable_hash(doc_id))
        chosen: list[str] = []
        for step in range(len(self._ring)):
            name = self._ring[(start + step) % len(self._ring)][1]
            if name not in chosen:
                chosen.append(name)
                if len(chosen) == self.replication:
                    break
        self._placement_cache[doc_id] = chosen
        return list(chosen)

    # ------------------------------------------------------- membership and failures
    def _node(self, name: str) -> Node:
        try:
            return self._nodes[name]
        except (KeyError, TypeError):
            raise KeyError(f"unknown node {name!r}") from None

    def fail(self, name: str) -> None:
        """Crash, not a lost disk: the node keeps its documents but serves nothing."""
        self._node(name).up = False

    def recover(self, name: str) -> int:
        """Bring the node back and run anti-entropy for every document it should hold.

        Returns the number of copies written (to this node or to other live replicas).
        """
        node = self._node(name)
        node.up = True
        todo = set(node.docs)  # includes copies it may no longer be placed on (see results.md)
        todo.update(d for d in self._written if name in self.placement(d))
        return sum(self._reconcile(d) for d in sorted(todo))

    def add_node(self, name: str) -> int:
        if not isinstance(name, str) or not name:
            raise ValueError("node name must be a non-empty string")
        if name in self._nodes:
            raise ValueError(f"node {name!r} already exists")
        self._nodes[name] = Node(name)
        self._ring_add(name)
        return self._rebalance()

    def remove_node(self, name: str) -> int:
        """Decommission a node: hand its copies to the new owners, then forget it."""
        leaving = self._node(name)
        if len(self._nodes) - 1 < self.replication:
            raise ValueError("removing this node would leave fewer nodes than replication")
        # Take it off the ring first, so it is never a target, but keep it in _nodes while we
        # rebalance: if it is up, its copies are valid sources for the hand-over.
        self._ring_remove(name)
        if leaving.up:
            stuck = [d for d in sorted(leaving.docs) if self._only_reachable_copy(leaving, d)
                     and not any(self._nodes[n].up for n in self.placement(d))]
            if stuck:  # nobody live could receive them: refuse instead of losing data
                self._ring_add(name)
                raise Unavailable(f"cannot hand over {stuck[:3]}: all their new owners are down")
        moved = self._rebalance()
        del self._nodes[name]
        return moved

    def live_nodes(self) -> list[str]:
        return sorted(n for n, node in self._nodes.items() if node.up)

    def _only_reachable_copy(self, node: Node, doc_id: str) -> bool:
        """True if no other live node holds this document at the same or a newer version."""
        mine = node.docs[doc_id].version
        return not any(other is not node and other.up and doc_id in other.docs
                       and other.docs[doc_id].version >= mine for other in self._nodes.values())

    def _rebalance(self) -> int:
        return sum(self._reconcile(d) for d in sorted(self._written))

    def _reconcile(self, doc_id: str) -> int:
        """Make every live placement node hold the newest live version of ``doc_id``.

        Then drop the copies held by live nodes that are no longer in the placement — but only
        if some live placement node now has the document, so a copy is never thrown away
        while it is the only reachable one (then only older strays are dropped).
        Returns the number of copies written.
        """
        holders = [n for n in self._nodes.values() if n.up and doc_id in n.docs]
        if not holders:
            return 0  # nothing reachable to copy from; a later recover will fix it
        newest = max((n.docs[doc_id] for n in holders), key=lambda c: c.version)
        targets = [self._nodes[x] for x in self.placement(doc_id) if self._nodes[x].up]
        written = 0
        for node in targets:
            current = node.docs.get(doc_id)
            if current is None or current.version < newest.version:
                node.put(doc_id, newest)
                written += 1
        if targets:
            placed = {node.name for node in targets}
            for node in holders:
                if node.name not in placed:
                    node.drop(doc_id)
        else:
            # No live owner: keep the newest stray copies, but an older stray is only a
            # source of stale answers, so drop it.
            for node in holders:
                if node.docs[doc_id].version < newest.version:
                    node.drop(doc_id)
        return written

    # ------------------------------------------------------------------ validation
    @staticmethod
    def _check_id(doc_id) -> None:
        if not isinstance(doc_id, str) or not doc_id:
            raise ValueError("document id must be a non-empty string")

    def _check_vector(self, vector) -> np.ndarray:
        try:
            v = np.asarray(vector, dtype=np.float64)
        except (TypeError, ValueError):
            raise ValueError("vector must contain numbers") from None
        if v.shape != (self.dim,):
            raise ValueError(f"vector must have exactly {self.dim} numbers")
        if not np.all(np.isfinite(v)):
            raise ValueError("vector must be finite")
        norm = float(np.linalg.norm(v))
        if norm == 0.0 or not math.isfinite(norm):
            raise ValueError("vector must not be all zeros")
        unit = v / norm
        unit.setflags(write=False)
        return unit

    # ------------------------------------------------------------------------ data
    def upsert(self, doc_id: str, vector, text: str = "") -> list[str]:
        """A one-item atomic batch (so the same quorum and capacity rules apply)."""
        return self.upsert_many([(doc_id, vector, text)])[doc_id]

    def upsert_many(self, items) -> dict[str, list[str]]:
        # 1. validate everything before touching anything
        batch: list[tuple[str, np.ndarray, str]] = []
        seen: set[str] = set()
        for item in items:
            try:
                doc_id, vector, *rest = item
            except (TypeError, ValueError):
                raise ValueError("each item must be (doc_id, vector, text)") from None
            if len(rest) > 1:
                raise ValueError("each item must be (doc_id, vector, text)")
            text = rest[0] if rest else ""
            self._check_id(doc_id)
            if not isinstance(text, str):
                raise ValueError("text must be a string")
            if doc_id in seen:
                raise ValueError(f"duplicate id {doc_id!r} in one batch")
            seen.add(doc_id)
            batch.append((doc_id, self._check_vector(vector), text))
        if not batch:
            return {}

        # 2. quorum check for every document, still before writing anything
        targets: dict[str, list[str]] = {}
        for doc_id, _, _ in batch:
            live = [n for n in self.placement(doc_id) if self._nodes[n].up]
            if len(live) < self.write_quorum:
                raise Unavailable(f"{doc_id!r}: {len(live)} live replicas < write quorum "
                                  f"{self.write_quorum}")
            targets[doc_id] = live

        # 3. two-phase commit across every involved node
        copies = {}
        for doc_id, vector, text in batch:
            self._clock += 1
            copies[doc_id] = Copy(self._clock, vector, text)
        self._two_phase_commit(targets, copies)
        self._written.update(copies)
        return targets

    def _two_phase_commit(self, targets: dict[str, list[str]], copies: dict[str, Copy]) -> None:
        tx = self._next_tx
        self._next_tx += 1
        shares: dict[str, dict[str, Copy]] = {}
        for doc_id, nodes in targets.items():
            for name in nodes:
                shares.setdefault(name, {})[doc_id] = copies[doc_id]

        # Phase 1: every participant votes; YES voters stage their share.
        votes = {name: self._nodes[name].prepare(tx, share, self.capacity)
                 for name, share in sorted(shares.items())}
        decision = "COMMIT" if all(votes.values()) else "ABORT"
        self.last_transaction = {"tx": tx, "votes": votes, "decision": decision,
                                 "shares": {n: sorted(s) for n, s in shares.items()}}

        # Phase 2: the coordinator's decision goes to every participant.
        for name in shares:
            if decision == "COMMIT":
                self._nodes[name].commit(tx)
            else:
                self._nodes[name].abort(tx)
        if decision == "ABORT":
            no = sorted(n for n, v in votes.items() if not v)
            raise TransactionAborted(f"transaction {tx} aborted: {', '.join(no)} voted NO")

    def get(self, doc_id: str):
        """Newest text among the live copies; None if never written; Unavailable if unreachable."""
        self._check_id(doc_id)
        if doc_id not in self._written:
            return None
        found = [n.docs[doc_id] for n in self._nodes.values() if n.up and doc_id in n.docs]
        if not found:
            raise Unavailable(f"no live node holds {doc_id!r}")
        return max(found, key=lambda c: c.version).text

    def search(self, query, k: int) -> dict:
        """Scatter the query to every live node, gather each local top-k, merge by newest version."""
        q = self._check_vector(query)
        if not _is_int(k) or k <= 0:
            raise ValueError("k must be a positive integer")
        k = int(k)

        best: dict[str, tuple[int, float]] = {}  # doc -> (version, score) of the newest answer
        asked = distances = 0
        live_ids: set[str] = set()
        for node in self._nodes.values():
            if not node.up:
                continue
            asked += 1
            live_ids.update(node.docs)
            ids, mat = node.matrix(self.dim)
            if not ids:
                continue
            scores = mat @ q
            distances += len(ids)
            # ids are sorted, so a stable sort on -score breaks ties by doc_id
            for i in np.argsort(-scores, kind="stable")[:k]:
                doc_id = ids[i]
                version = node.docs[doc_id].version
                if doc_id not in best or version > best[doc_id][0]:
                    best[doc_id] = (version, float(scores[i]))

        merged = sorted(((d, s) for d, (_, s) in best.items()), key=lambda p: (-p[1], p[0]))
        return {
            "results": merged[:k],
            "complete": self._written <= live_ids,
            "nodes_asked": asked,
            "distances": distances,
        }

    def copies(self) -> dict[str, list[str]]:
        return {name: sorted(node.docs) for name, node in self._nodes.items()}

    # ------------------------------------------------- read-only extras (not in the API)
    def versions(self, doc_id: str) -> dict[str, tuple[int, str, bool]]:
        """{node: (version, text, node_is_up)} for every node that holds a copy. For reports."""
        return {name: (node.docs[doc_id].version, node.docs[doc_id].text, node.up)
                for name, node in sorted(self._nodes.items()) if doc_id in node.docs}

    def node_vectors(self, name: str) -> tuple[list[str], np.ndarray]:
        """Sorted ids and a copy of their unit vectors on one node (for experiment.py)."""
        ids, mat = self._node(name).matrix(self.dim)
        return list(ids), mat.copy()
