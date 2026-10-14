# Lab 2 Results

## 1. LRU vs. Clock Comparison

Buffer pool size: 3 frames

### Measured Statistics

| Trace | Policy | Hits | Misses | Hit Ratio |
|---|---|---:|---:|---:|
| short_trace | LRU | 1 | 5 | 16.67% |
| short_trace | Clock | 2 | 4 | 33.33% |
| hot_and_scan | LRU | 2 | 7 | 22.22% |
| hot_and_scan | Clock | 3 | 6 | 33.33% |

### Observations

Clock recorded more hits and fewer misses than LRU for both
traces in this experiment. However, this does not mean Clock
will always outperform LRU for every workload.

## 2. Page Persistence

Message written: `Hello from Lab 2!`

Message read after reopening the disk: `Hello from Lab 2!`

Persistence verification: PASSED

The message was successfully retrieved after closing the original
disk manager and reopening the same disk file with a new buffer pool.

## 3. Supplied Checks

Record the actual output from the supplied test suite here.

## 4. Conceptual Questions

### 1. How does LRU choose a victim, and how does Clock use its reference bits?

LRU chooses the eligible page that has not been used for the
longest time. Clock examines frames in circular order and uses
reference bits to give recently referenced pages another chance
before selecting a victim.

### 2. Can a pinned frame be evicted?

No. A pinned frame cannot be evicted because it is currently
in use. The buffer pool must find another eligible frame.

### 3. Why must a modified page be marked dirty?

A dirty flag indicates that a page has been modified in memory
and needs to be written to disk. This helps ensure that changes
are not lost when the page is flushed or evicted.

### 4. Which columns does each average function read?

average_gpa_row() reads complete rows containing id, name, and
gpa through store.scan().

average_gpa_column() reads only GPA values through
store.scan_column('gpa'), avoiding unnecessary columns.