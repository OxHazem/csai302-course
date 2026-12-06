# Lab 5 Practice — Results

Completed files: `school.py` (Part 1) and `operators.py` (Parts 2–4).
All commands are run from the repository root.

## 1. Output of `school.py` (SQLite in memory)

```
$ .venv/bin/python labs/lab05/practice/school.py
Lookup: ['Sara']
Injection input returns: []
Grades >= 80: [('Sara', 'CSAI302', 85), ('Omar', 'CSAI302', 91)]
Access denied: 'student' cannot perform 'report'
New enrollment id: 6
```

The optional `--postgres` runs were not done: the course database was not running on this
machine (port 5432 closed). Question 6 is still answered below from how PostgreSQL works.

## 2. Output of `compare.py`

```
$ cd labs/lab05/practice && ../../../.venv/bin/python compare.py
Volcano                  0.025395 s; 11139 results
Vectorized               0.006422 s; 11139 results
Dictionary hash join     0.001929 s; 5000 results
NumPy bucket hash join   0.011575 s; 5000 results
All results agree.
```

## 3. Output of `test_student.py`

```
$ .venv/bin/python labs/lab05/practice/test_student.py -v
test_against_nested_loop (__main__.HashJoinTests) ... ok
test_bad_bucket_count (__main__.HashJoinTests) ... ok
test_add_enrollment_and_rollback (__main__.SchoolTests) ... ok
test_enrollment_columns (__main__.SchoolTests) ... ok
test_find_student_binds_the_name (__main__.SchoolTests) ... ok
test_permissions (__main__.SchoolTests) ... ok
test_seed_runs_twice (__main__.SchoolTests) ... ok
test_top_grades_binds_the_minimum (__main__.SchoolTests) ... ok
test_bad_predicate (__main__.VectorTests) ... ok
test_no_empty_batches (__main__.VectorTests) ... ok
test_same_result_as_volcano (__main__.VectorTests) ... ok
test_filter_and_project (__main__.VolcanoTests) ... ok
test_limit_stops_early (__main__.VolcanoTests) ... ok

----------------------------------------------------------------------
Ran 13 tests in 0.039s

OK
```

## 4. Short answers

**1. Why does `"' OR 1=1 --"` return no students?**
`select(Student).where(Student.name == name)` sends the SQL as
`... WHERE name = ?` and sends the value separately as a bound parameter. The database
never parses the value as SQL, so the quote, `OR 1=1` and `--` are just characters in a
string. The query looks for a student whose name is literally `' OR 1=1 --`. There is none,
so the result is `[]`. Injection only works when user input is pasted into the SQL text.

**2. Why can `:minimum` not be used for a column name, e.g. `ORDER BY :column`? What instead?**
A bound parameter can only stand for a **value**. The database parses and plans the SQL
before the parameters are filled in, so table and column names must already be in the text.
`ORDER BY :column` would sort by a constant string, the same for every row, so the order
would not change. A column name has to be part of the SQL. The safe way is an
**allow-list**: map the user's choice to a fixed set of known columns (for example
`{"grade": Enrollment.grade, "id": Enrollment.id}`) and reject anything else. Then use the
chosen ORM column in `.order_by(...)`, or the fixed string. The user's text itself never
goes into the SQL.

**3. Why does `Limit` read only 3 rows from the scan, while `Filter` may read many rows for one `next()`?**
`Limit.next()` checks `returned >= n` **before** it calls the child. After the third row it
returns `None` without asking the scan again, so `CountingScan.calls == 3`. This is the
advantage of the pull-based (Volcano) model: the consumer decides when to stop, and nothing
is produced that nobody asked for. `Filter.next()` must return one **matching** row, so it
keeps pulling child rows and dropping those that fail the predicate. If matches are rare,
one call to `next()` can read many rows.

**4. Why must `hash_join` compare `keys == key` instead of returning the whole bucket?**
A bucket is chosen by `key % bucket_count`, and many different keys share a bucket. With 16
buckets, `-1`, `15` and `31` all land in bucket 15 (Python's `%` is never negative). The
bucket only says "these keys *might* be equal". Returning the whole bucket would join `15`
with `-1` and `31`, which is wrong. The vector comparison `keys == key` keeps only the
positions whose key is really equal. If a key appears several times, each copy matches, so
duplicates still give every pair.

**5. In the `compare.py` output, which join was faster, and why?**
The **dictionary** hash join: 0.0019 s against 0.0116 s for the NumPy bucket join, so about
6× faster. The dictionary groups **exact** keys, so each probe is one hash lookup that
returns exactly the matching positions. The bucket join groups by `key % 256`. Each probe
does a Python dict lookup, then calls into NumPy to build a Boolean array (`keys == key`),
then indexes `indices[mask]`, then converts the results to Python ints. With 2,000 left keys
in 256 buckets, a bucket holds only about 8 keys. NumPy's fixed cost per call (creating
arrays, dispatch) is far larger than comparing 8 numbers, so vectorizing such tiny buckets
does not pay off. Vectorization pays off when each NumPy call does a lot of work. The scan
pipeline shows that: the vectorized filter/project (0.0064 s) beat the row-at-a-time Volcano
pipeline (0.0254 s), about 4× faster, because each call processes a batch of 1,024 rows.

**6. (`--postgres` twice) Why does the second run print a different new enrollment id, although the first was rolled back?**
Not run here (no database). The reason: in PostgreSQL the `id` comes from a **sequence**
(`SERIAL`/identity). `nextval()` is deliberately **not transactional**. Once a number is
handed out it is never given back, even if the transaction that took it rolls back.
Otherwise concurrent transactions would have to wait for each other to know which numbers
are free. So the first run used one value, rolled back, and left a gap. The second run gets
the next value. Ids are unique but not gap-free.
SQLite in memory starts from an empty database each time, so it always prints 6.

## 5. Notes on the implementation

- `authorize` uses `PERMISSIONS.get(self.role, set())`, so an unknown role gets the empty
  set and is refused everything (deny by default). Every service method calls `authorize`
  first, before it touches the database.
- `add_enrollment` validates the grade **before** adding anything, then calls `flush()`.
  The INSERT is sent and the database assigns the id, but nothing is committed. The demo's
  `rollback()` therefore removes it (the test checks the count goes 6 → 5).
- `seed` runs in one transaction (`session.begin()`) and inserts only if there is no student
  yet, so running it twice does not duplicate rows. Students are flushed before the
  enrollments, so the foreign keys have a target. The enrollment ids are left to the
  database, which numbers them 1..5.
- `top_grades("0 OR 1=1")` returns `[]` because the string is bound as a value. SQLite
  compares the integer `grade` with a text value, and an integer is always smaller than
  text, so nothing matches. Nothing is ever executed as SQL.
