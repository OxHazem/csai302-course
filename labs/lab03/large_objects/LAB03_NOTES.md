Create `LAB03_NOTES.md` and copy the following into it. This version is based on the actual execution order in the three Python scripts you provided.

```markdown
# LAB03 — Architecture and Code Flow

## 1. Architecture

```text
 Python Scripts
 (upload.py / download.py)
       |                    |
       | SQL over TLS       | S3 API (HTTP)
       | port 5434           | port 9000
       v                    v
  PostgreSQL              RustFS
  (lab03.documents)       (lab03 bucket)
       |                    |
       v                    v
 PostgreSQL Volume        RustFS Volume
 (metadata)               (file bytes)
```

PostgreSQL stores document metadata, including the student ID, filename,
file size, SHA-256 checksum, bucket, and object key. RustFS stores the
actual file bytes. The Python scripts connect to PostgreSQL using TLS
with certificate verification (`sslmode="verify-full"`), while the S3
client connects to RustFS through its S3-compatible API.

## 2. Upload: `upload.py 1 report.pdf`

1. `path.read_bytes()` reads the PDF, and `hashlib.sha256()` calculates
   its checksum. The content type is determined using `mimetypes.guess_type()`.
2. A unique key is generated:
   `students/1/<uuid>-report.pdf`
3. `s3.put_object()` uploads the file bytes to the `lab03` bucket in RustFS.
4. PostgreSQL executes an `INSERT INTO lab03.documents ... RETURNING id`
   statement, storing the metadata and returning the new document ID.
5. `upload()` returns `(doc_id, key, len(data))`, and the script prints
   the document ID, size, and S3 location.

## 3. Failure: Student 99 Does Not Exist

The first successful operation can be `s3.put_object()`, which uploads
the file before PostgreSQL checks the student reference. The SQL `INSERT`
then fails if student 99 violates the foreign-key constraint.
The `except` block attempts `s3.delete_object()` to remove the uploaded
object, then re-raises the exception.

Cleanup may fail if RustFS is unavailable or deletion is denied, leaving
an orphaned object in storage.

## 4. Download: `download.py <document_id>`

1. PostgreSQL executes a `SELECT` to retrieve `file_name`, `bucket`,
   `object_key`, and `sha256` for the requested document ID.
2. If no row exists, the script exits with `no document with id ...`.
3. `s3.get_object()` retrieves the object's bytes from RustFS.
4. `hashlib.sha256(data).hexdigest()` calculates the downloaded checksum
   and compares it with the stored checksum. A mismatch causes the script
   to exit without saving the file.
5. If the checksum matches, the script creates the `downloads/` directory
   if necessary and saves the bytes using `out.write_bytes(data)`.
   It then prints the download location and confirms the checksum.
```

**Important:** The architecture diagram assumes the usual PostgreSQL and RustFS volume arrangement. Since you haven't provided the Docker Compose file, verify the actual volume names and port mappings against your lab configuration.



** Part D

1. What does sslmode="verify-full" check that sslmode="require" does not?

verify-full verifies the server's TLS certificate against the trusted CA and checks that the server's hostname matches the certificate. require requires an encrypted connection but does not perform the same full certificate and hostname verification.

2. Why does upload.py delete an S3 object after a failed SQL insert? Why is this not an atomic transaction across both systems?

It deletes the uploaded object using s3.delete_object() to avoid leaving an orphaned file in RustFS when the SQL insert fails. This is not an atomic transaction because PostgreSQL and RustFS are separate systems that do not share a single transaction. If the cleanup fails, the object may remain in RustFS even though no database record was created.