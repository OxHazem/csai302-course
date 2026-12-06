# CSAI 302 — Labs 1, 2, 3 explained from zero (+ Mock Exam solved)

Companion to `EXAM_GUIDE_LABS_1-3.md` (the dense reference). This file explains the *why* first, then the code, then solves the TA's mock exam.

---

# LAB 1 — Database programming & secure access (PostgreSQL)

## Concepts you need first

- **Database**: tables of rows (like Excel sheets). **Schema** = a folder of tables (`lab01.orders`).
- **Primary key (PK)**: unique id of a row. **Foreign key (FK)**: a column pointing to another table's PK (`orders.customer_id → customers.id`).
- **Constraint**: a rule the DB enforces (`CHECK (quantity > 0)`, `UNIQUE`, `NOT NULL`).
- **Transaction**: a group of changes that either *all* happen or *none* happen (**atomic**). Every single SQL statement is atomic by itself.

The lab's mini shop: `customers → orders → order_items ← products`. `order_items` has `quantity` and `unit_price` (price frozen at order time). `products` has `stock`.

## 1) Function — "calculate and give me back a value"

```sql
CREATE OR REPLACE FUNCTION lab01.calculate_order_total(p_order_id bigint)
RETURNS numeric(12,2)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN (SELECT COALESCE(SUM(quantity * unit_price), 0)::numeric(12,2)
            FROM lab01.order_items WHERE order_id = p_order_id);
END; $$;
```

- `CREATE OR REPLACE` → re-running updates instead of erroring.
- `p_order_id`: the `p_` prefix avoids confusion with the column `order_id`.
- `RETURNS` → a function **must** return something.
- `$$ ... $$` → quote for the body.
- **`SUM` of zero rows = NULL, not 0.** `COALESCE(x, 0)` = "if x is NULL use 0". **Most common exam trap** (mock Q1: order 9).
- Use: `SELECT lab01.calculate_order_total(5);` — functions live *inside* queries.

## 2) Procedure — "do an action"

```sql
CREATE OR REPLACE PROCEDURE lab01.update_order_status(p_order_id bigint, p_new_status text)
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE lab01.orders SET status = p_new_status WHERE id = p_order_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Order % does not exist', p_order_id;
    END IF;
END; $$;
```

- Called with `CALL lab01.update_order_status(2,'paid');`
- `FOUND` = "did the last UPDATE/INSERT/DELETE touch ≥ 1 row?". If the id doesn't exist, UPDATE touches 0 rows and *silently succeeds*, so we check `NOT FOUND` and raise an error.
- `'refunded'` fails because of the table's `CHECK (status IN (...))`, not because of our code.
- `RAISE NOTICE` = print a message. `RAISE EXCEPTION` = error, aborts the statement.
- `OUT` parameters let a procedure give values back; call with `NULL` placeholders: `CALL get_order_summary(2, NULL, NULL)`.

| | Function | Procedure |
|---|---|---|
| Called by | `SELECT f(x)` (inside queries) | `CALL p(x)` |
| Returns | must return a value | nothing (OUT params possible) |
| Typical use | compute | perform an action |
| Can COMMIT/ROLLBACK inside | no | yes |

Function volatility: `IMMUTABLE` (same input → same output, no table reads), `STABLE` (reads tables, doesn't change them), `VOLATILE` (default, may change data / differ each call).

## 3) Trigger — "run this automatically when data changes"

Two pieces: (1) a function that `RETURNS trigger`, (2) `CREATE TRIGGER` that attaches it.

```sql
CREATE OR REPLACE FUNCTION lab01.reserve_product_stock() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE lab01.products
    SET stock = stock - NEW.quantity
    WHERE id = NEW.product_id AND stock >= NEW.quantity;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Insufficient stock';
    END IF;
    RETURN NEW;
END; $$;

CREATE TRIGGER trg_reserve_product_stock
BEFORE INSERT ON lab01.order_items
FOR EACH ROW EXECUTE FUNCTION lab01.reserve_product_stock();
```

- `NEW` = the row being inserted. (`OLD` = row before an UPDATE/DELETE. INSERT has only NEW; DELETE only OLD.)
- `BEFORE` runs before the row is stored; `RETURN NEW` = "go ahead", `RETURN NULL` = "silently skip this row". Forgetting `RETURN NEW` is a classic bug.
- `FOR EACH ROW` = once per row; `FOR EACH STATEMENT` = once per statement.
- `WHERE stock >= NEW.quantity` makes the check and the decrement **one atomic step** (row lock → safe against two buyers at once).
- **If the trigger raises an error, the WHOLE statement is rolled back** — including stock decrements already done by earlier rows of the same multi-row INSERT (mock Q3!).
- Why a trigger and not just a CHECK? A CHECK sees only one row of one table; a trigger can modify *another* table.

## 4) OLTP vs OLAP

| | OLTP | OLAP |
|---|---|---|
| Meaning | day-to-day transactions | analysis/reports |
| Query | `WHERE order_ref='ORD-1001'` (1 row) | joins + `GROUP BY` + `SUM` over everything |
| Storage best fit (Lab 2) | row store | column store |

`LEFT JOIN` keeps customers with no orders. `count(DISTINCT o.id)` avoids double counting orders with several items. `EXPLAIN` shows the plan; `EXPLAIN ANALYZE` **actually runs** the query.

## 5) SQL injection (Python + psycopg)

**Injection** = user input gets pasted into the SQL text, so the input can change the *meaning* of the query.

```python
# VULNERABLE: f-string
query = f"SELECT ... WHERE c.full_name = '{name}'"
```

Input `' OR '1'='1` makes it `WHERE full_name = '' OR '1'='1'` → condition always true → **all rows**.
Input `x' UNION SELECT email, full_name FROM customers --` → leaks another table (`--` comments out the rest; UNION needs same column count).

```python
# SAFE: placeholder + separate parameter tuple
connection.execute("SELECT ... WHERE c.full_name = %s", (name,))
```

- The SQL and the value are sent **separately**; the value is only ever *data*. The attack string is just a name nobody has → `[]`.
- `(name,)` — the comma makes it a tuple. `(name)` is just a string.
- `%s` is **not** Python `%` formatting. Never do `query % name`, `.format`, f-string, or `+`.
- Placeholders work only for **values**, not table/column names (identifiers must be known when the query is parsed). For dynamic identifiers: **allowlist** the allowed names (mock Q2.3) or `psycopg.sql.Identifier`.
- `ORDER BY %s` would sort by a constant string, not a column → useless/wrong.

---

# LAB 2 — Buffer pool, row vs column storage, encryption (pure Python, no PostgreSQL)

## Concepts first

- Disk is slow, RAM is fast. Databases read/write fixed-size **pages** (4096 bytes here). Page *n* sits at byte offset `n × 4096` in the file.
- The **buffer pool** is a cache of pages in RAM made of **frames** (slots). Request a page: in RAM → **hit** (fast); not → **miss**, read from disk. **Disk reads = misses.**
- If the pool is full, the **replacement policy** picks a **victim** to evict.

## BufferPoolManager state

| Thing | Meaning |
|---|---|
| `page_table` | dict page_id → frame_id ("where is page X in RAM?") |
| `pin_count` | how many users are using the frame now. **>0 ⇒ cannot be evicted** |
| `dirty` | page modified in RAM but not yet on disk |
| `hits / misses` | `hit_ratio = hits / (hits+misses)` |

Flow:
1. `fetch_page(id)`: hit → use; miss → get a free frame or evict a victim (**if victim is dirty, write it to disk first**), read page. Then `pin_count += 1`.
2. You modify the returned `bytearray` in place (`page[:2] = b"XB"`).
3. `unpin_page(id, is_dirty)`: `pin_count -= 1`; if `is_dirty=True` the dirty flag is set (never cleared by unpin).
4. `flush_all()`: write **only dirty pages** to disk, clear their dirty flags. Pages stay cached.

Key facts: pinned frames can't be evicted (all pinned ⇒ `RuntimeError`). If you forget to mark dirty, the change is **lost** on eviction/restart because the pool thinks the disk copy is current. Always unpin after fetch.

## Replacement policies

- **LRU**: evict the page unused for the longest time. Weak against **sequential flooding** (a big one-time scan pushes out hot pages).
- **Clock**: frames in a circle with a reference bit; hand sweeps: bit=1 → set 0 (second chance), bit=0 → evict. Cheap LRU approximation.
- **LRU-K (K=2)**: pages with fewer than K accesses have infinite distance → evicted first. Scan-resistant.
- **2Q**: A1 FIFO queue (seen once), Am LRU queue (seen ≥2). Evict from A1 first. Scan-resistant.
- Uniform random workload: all policies equal (≈ buffer size / #pages).

**Hand trace practice (LRU, 3 frames, `0 1 2 0 3 1`)**: miss,miss,miss,hit(0),miss (evict 1),miss (evict 2) → 1 hit, 5 misses.

## Row store vs column store

Student record = 4 B id + 20 B name + 4 B gpa = **28 B**.

- **Row store (NSM)**: whole rows packed together. Rows/page = `(4096−2) // 28 = 146`. 200,000 rows → 1370 pages.
- **Column store (DSM)**: each column has its own pages. GPA/page = `(4096−2)//4 = 1023`.
- `AVG(gpa)`: row store reads ALL pages; column store reads only gpa pages (~7× fewer) → **column = OLAP**.
- Fetch one full row: row store 1 page; column store 1 page *per column* (tuple reconstruction) → **row = OLTP**.
- **Formula pattern**: `per_page = (page_size − header) // item_size` (integer division, rows can't span pages); `pages = ceil(count / per_page)`.

## Page encryption (AES-256-GCM)

Slot on disk = **12 B nonce + 4096 B ciphertext + 16 B tag = 4124 B**.

- **GCM** = authenticated encryption: confidentiality (secret) **and** integrity (tamper detection via the tag).
- **Nonce**: fresh random value per write, stored beside the data (not secret).
- **AAD (additional authenticated data)** = the page id: authenticated but not encrypted. Copying page 1's valid ciphertext into page 0's slot fails (**swap/relocation attack**) because the page id doesn't match.
- Tamper any byte → decrypt raises `InvalidTag`.
- Encryption is *at rest*: data is **plaintext in the buffer pool**; decrypt only happens on a disk read (miss), encrypt on a disk write. So a higher hit ratio ⇒ less overhead, and **a cached page never notices disk tampering until it is re-read from disk**.

---

# LAB 3 — Shared disk, object storage, TLS (Docker)

## Part 1: Shared-disk architecture

| Architecture | Shares |
|---|---|
| Shared-memory | RAM + disk (one big machine) |
| **Shared-disk** | disk only; each node has its own RAM/buffer pool |
| Shared-nothing | nothing; data partitioned across nodes |

Lab: `node1` and `node2` (two PostgreSQL servers) mount **one Docker volume**. node1 inserts rows, is stopped; node2 starts on the same volume and **sees the rows with no copying** → fast failover. Then node2 adds a row, node1 restarts and sees it.

**Only one node at a time!** Plain PostgreSQL has no distributed lock manager and no cache coordination: two servers writing the same files at once → stale cached pages, lost updates, **corrupted data**. Real shared-disk systems (Oracle RAC, Aurora) add a lock manager + cache coherence.

## Part 2: Object storage (S3-like, RustFS via boto3)

- **Bucket** = container; **object** = key (flat name) + bytes + metadata. `a/b/c.txt` is one name; "folders" are just prefixes.
- No partial update — you PUT the whole object again under the same key (silently overwrites).
- Operations: create bucket, `put_object`, `list_objects_v2(Prefix=)`, `head_object` (metadata only), `get_object`, presigned URL (temporary no-credential link with signature + expiry), `delete_object`.
- Accessed over HTTP, not SQL. Cheap/scalable for big files; no transactions or queries.

## Part 3: Pointer pattern (big files in S3, metadata in PostgreSQL)

`documents` table stores: file_name, size, **sha256**, `bucket`, `object_key` (UNIQUE) — **not** the bytes.

Upload: compute sha256 → unique key (uuid) → **PUT object first** → INSERT row; if INSERT fails → **delete the object** (compensating action).
Download: look up row → GET object → recompute sha256 and compare (detects changed bytes).

Why not BYTEA in Postgres? Bloats DB, backups, buffer pool. Cost of the pattern: **two systems, no shared transaction**, so inconsistencies:

| Failure | Result |
|---|---|
| crash after PUT, before INSERT | **orphan object** (bytes, no row) |
| object deleted externally | **dangling reference** (row, no bytes) |
| INSERT fails and cleanup works | neither exists (clean) |
| bytes modified | sha256 mismatch → detected on download |

Fix for orphans: a reconciliation worker that only inspects unreferenced objects older than a **grace period** and confirms the upload is inactive.

## Part 4: TLS

TLS gives **encryption + server authentication (certificate) + integrity**. A **CA** signs the server certificate; clients trust the CA's cert; the server proves identity with its private key (key file must be mode 600 or Postgres refuses to start). Cert has SAN (names it is valid for: `localhost`, `127.0.0.1`).

`pg_hba.conf` (first match wins): `hostssl ... scram-sha-256` allowed, `hostnossl ... reject` → plain connections refused. SCRAM never sends the password itself.

| sslmode | Encrypts | Checks CA | Checks host name |
|---|---|---|---|
| disable | no | no | no |
| require | yes | no | no |
| verify-ca | yes | yes | no |
| **verify-full** | yes | yes | **yes** |

Only `verify-full` stops an impostor/man-in-the-middle. Without TLS, a sniffer sees SQL text and results in clear text; with TLS only gibberish.

---

# MOCK EXAM — solutions

### Q1 (order_total)
Order 7 = 2×10 + 1×25 = **45**. Order 9 has no rows → SUM = NULL → COALESCE → **0**. After UPDATE (qty of the price-10 row becomes 4): 4×10 + 25 = **65**.
(a) **45, 0, 65** (b) no rows match, `SUM` returns NULL and `COALESCE(...,0)` converts it to 0.

### Q2
2.1 **B** — `WHERE username = '' OR '1'='1'` is always true. 2.2 **A** — `%s` with a parameter tuple. 2.3 **C** — identifiers can't be bound as values; allowlist the two names.

### Q3 (trigger, stock = 6)
(a) Row (10,2): stock 6≥2 → stock becomes 4, row accepted. Row (10,5): stock 4 < 5 → UPDATE matches 0 rows → `NOT FOUND` → exception 'Insufficient stock'.
(b) The exception aborts the **whole statement**, undoing the first row and its stock decrement: **stock = 6, 0 rows inserted**.
(c) Statement 2: 4 ≤ 6 → **succeeds**, final stock **2**.

### Q4 (pages)
(a) Row = 4+20+4 = 28 B. Rows/page = (4096−2)//28 = 4094//28 = **146**. Pages = ceil(1200/146) = ceil(8.22) = **9**.
(b) GPA = 4 B → (4096−2)//4 = **1023** per page → ceil(1200/1023) = **2** pages.

### Q5 (dirty flag)
- Round 1: page becomes `XB`, unpinned dirty → flush writes `XB`, dirty cleared.
- Round 2: page cached becomes `XY`, but unpinned with `is_dirty=False` → not dirty → flush skips it.

(a) cached: **XY**. (b) disk: **XB**. (c) after restart: **XB** — the second change was never marked dirty, so it was never written, and the restart loses it.

### Q6 (encryption)
(a) 12 + 4096 + 16 = **4124 bytes**.
(b) Step 4 hits the buffer pool; the plaintext copy is served from RAM, with no disk read and no decryption/tag check, so the tampering is not noticed yet.
(c) After restart the buffer is empty → page read from disk → GCM tag verification fails → **`InvalidTag` exception** (integrity violation detected; page is rejected).
(d) Binding the page id as AAD prevents **swap/relocation attacks**: an attacker copying a valid encrypted slot of another page (or an old valid copy from another location) into page 4's slot — decryption with AAD=4 fails.

### Q7 (TLS)
(a) **A: cannot** (server accepts only TLS; `disable` is rejected). **B: can** (encrypts, no identity check). **C: can**. **D: cannot** (certificate is for db.example.org, hostname other.example.org mismatches in verify-full).
(b) **C** (verify-full with trusted CA and matching hostname). It matters because it proves you're talking to the real server, preventing man-in-the-middle/impostor servers that could capture credentials or data. B is encrypted but could be connected to an attacker.

### Q8 (shared-disk failover)
(a) **45** (40 + 5) — node A sees all records.
(b) Both nodes use the same persistent storage; the data files are the single source of truth, so the data is already there (that is what makes shared-disk failover fast).
(c) **Bad idea.** Ordinary PostgreSQL has no distributed lock manager or cache coherence: each server has its own buffer pool, so they'd serve stale pages, overwrite each other's changes (lost updates) and could corrupt WAL/data files. Only run one at a time (or use software built for shared-disk with a cluster lock manager).

### Q9 (S3 + PostgreSQL)
9.1 **A** (A = orphan object; B = neither; C = dangling reference).
9.2 **B** (hash mismatch detected, download can be rejected; TLS protects transit, not stored bytes; DB doesn't track S3 changes).
9.3 **D** (grace period > 10 min, confirm upload inactive, then reconcile or delete).

---

# Last-night checklist

- `SUM` of nothing = NULL → `COALESCE`.
- Function `SELECT`, procedure `CALL`; trigger = function + `CREATE TRIGGER`; `RETURN NEW`.
- Trigger error → whole statement rolled back (all rows, all side effects).
- Injection: `%s` + tuple; identifiers → allowlist.
- Per-page math: `(4096 − header)//size`, then ceil.
- Dirty flag not set → change lost. Unpin always. Pinned = not evictable.
- Slot = 12 + 4096 + 16 = 4124. Cache hides tampering; restart reveals (InvalidTag). AAD stops swaps.
- Shared-disk: one node at a time. Object-first-then-row; orphan vs dangling; sha256 detects changes.
- sslmode: only `verify-full` checks the hostname.
