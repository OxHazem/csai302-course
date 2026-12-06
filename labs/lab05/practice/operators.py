"""Lab 5 Practice: the lab's query operators, rebuilt on a grade sheet.

Read executors.py first. Scan, VectorScan, collect and collect_batches are given;
complete the parts marked TODO.
"""
from collections import defaultdict
import numpy as np


# ---------- Part 2: Volcano (one row per next() call) ----------

class Scan:
    def __init__(self, rows):
        self.rows = rows

    def open(self):
        self.iterator = iter(self.rows)

    def next(self):
        return next(self.iterator, None)

    def close(self):
        self.iterator = iter(())


class Filter:
    def __init__(self, child, predicate):
        self.child, self.predicate = child, predicate

    def open(self):
        self.child.open()

    def next(self):
        """Return the next child row for which predicate(row) is true, or None at the end."""
        # One call may pull many child rows: it skips every row that does not match.
        while (row := self.child.next()) is not None:
            if self.predicate(row):
                return row
        return None

    def close(self):
        self.child.close()


class Project:
    def __init__(self, child, columns):
        self.child, self.columns = child, columns

    def open(self):
        self.child.open()

    def next(self):
        """Return the next child row keeping only self.columns, or None at the end."""
        row = self.child.next()
        return None if row is None else {c: row[c] for c in self.columns}

    def close(self):
        self.child.close()


class Limit:
    """SQL LIMIT n: return at most n rows, then stop asking the child for more."""
    def __init__(self, child, n):
        if n < 0:
            raise ValueError("n must be nonnegative")
        self.child, self.n = child, n

    def open(self):
        """Open the child and reset the number of rows returned so far."""
        self.child.open()
        self.returned = 0

    def next(self):
        """Return None once n rows were returned, without calling the child again."""
        if self.returned >= self.n:
            return None  # check BEFORE asking the child, so it reads exactly n rows
        row = self.child.next()
        if row is not None:
            self.returned += 1
        return row

    def close(self):
        self.child.close()


def collect(operator):
    """Always release the operator tree, including when a predicate fails."""
    operator.open()
    try:
        result = []
        while (row := operator.next()) is not None:
            result.append(row)
        return result
    finally:
        operator.close()


# ---------- Part 3: vectorized (one batch of columns per next_batch() call) ----------

class VectorScan:
    def __init__(self, columns, batch_size=1024):
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        self.columns = {k: np.asarray(v) for k, v in columns.items()}
        lengths = {len(v) for v in self.columns.values()}
        if len(lengths) > 1:
            raise ValueError("column lengths must agree")
        self.length = next(iter(lengths), 0)
        self.batch_size = batch_size

    def open(self):
        self.offset = 0

    def next_batch(self):
        if self.offset >= self.length:
            return None
        start = self.offset
        self.offset = min(start + self.batch_size, self.length)
        return {k: v[start:self.offset] for k, v in self.columns.items()}

    def close(self):
        self.offset = self.length


class VectorFilter:
    def __init__(self, child, predicate):
        self.child, self.predicate = child, predicate

    def open(self):
        self.child.open()

    def next_batch(self):
        """Return the next non-empty filtered batch, or None at the end.
        predicate(batch) must give one Boolean per row, otherwise raise ValueError.
        """
        while (batch := self.child.next_batch()) is not None:
            mask = np.asarray(self.predicate(batch))
            length = len(next(iter(batch.values())))
            if mask.dtype != np.bool_ or mask.shape != (length,):
                raise ValueError("predicate must return one Boolean per row")
            if mask.any():  # skip a batch with no match: never return an empty batch
                return {k: v[mask] for k, v in batch.items()}
        return None

    def close(self):
        self.child.close()


class VectorProject:
    def __init__(self, child, columns):
        self.child, self.columns = child, columns

    def open(self):
        self.child.open()

    def next_batch(self):
        """Return the next child batch keeping only self.columns, or None at the end."""
        batch = self.child.next_batch()
        return None if batch is None else {k: batch[k] for k in self.columns}

    def close(self):
        self.child.close()


def collect_batches(operator):
    operator.open()
    try:
        result = []
        while (batch := operator.next_batch()) is not None:
            result.extend(dict(zip(batch, values)) for values in zip(*batch.values()))
        return result
    finally:
        operator.close()


# ---------- Part 4: hash join ----------

def hash_join(left, right, bucket_count=16):
    """Inner equijoin of integer keys; return every (left_index, right_index) pair.

    Build: put each left position in bucket key % bucket_count, and keep each bucket's
    keys in one NumPy array. Probe: for each right key, compare it with the whole
    bucket at once (keys == key) and emit every match.
    """
    if bucket_count <= 0:
        raise ValueError("bucket_count must be positive")
    left, right = np.asarray(left, dtype=np.int64), np.asarray(right, dtype=np.int64)
    if left.ndim != 1 or right.ndim != 1:
        raise ValueError("keys must be one-dimensional integer arrays")

    # Build: group the left positions by bucket, then store each bucket as two arrays,
    # the keys (contiguous, for a fast vector compare) and their original positions.
    table = defaultdict(list)
    for i, key in enumerate(left):
        table[int(key) % bucket_count].append(i)  # Python % is never negative: -1 % 16 == 15
    buckets = {}
    for bucket, positions in table.items():
        indices = np.asarray(positions, dtype=np.int64)
        buckets[bucket] = (np.ascontiguousarray(left[indices]), indices)

    # Probe: one vector comparison per right key against its whole bucket. Different keys
    # can share a bucket, so `keys == key` keeps only the real matches; duplicates in the
    # bucket give one pair each.
    result = []
    for j, key in enumerate(right):
        bucket = buckets.get(int(key) % bucket_count)
        if bucket is not None:
            keys, indices = bucket
            result.extend((int(i), j) for i in indices[keys == key])
    return result
