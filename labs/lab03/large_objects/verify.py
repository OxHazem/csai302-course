import hashlib
import sys
from botocore.exceptions import ClientError
from common import connect_db, s3_client
def verify_document(doc_id):
    with connect_db() as conn:
        row = conn.execute(
        "SELECT bucket, object_key, size_bytes, sha256 "
        "FROM lab03.documents WHERE id = %s",
        (doc_id,),
        ).fetchone()
    if row is None:
        return "NO_RECORD"
    bucket, key, expected_size, expected_hash = row

    try:
        response = s3_client().get_object(
                Bucket=bucket,
                Key=key,
            )
        data = response["Body"].read()
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "")
        if error_code in ("NoSuchKey", "NotFound", "404"):
            return "MISSING"
        raise

    actual_size = len(data)
    actual_hash = hashlib.sha256(data).hexdigest()


    if actual_size != expected_size or actual_hash != expected_hash:
        return "CORRUPTED"

    return "VALID"

    # TODO 1: Request the object from RustFS and read its bytes.
    # TODO 2: If the S3 error means not found, return MISSING.
    # Raise other ClientError exceptions again.
    # TODO 3: Compare byte length and SHA-256 with the row.
    # TODO 4: Return CORRUPTED or VALID.
if __name__ == "__main__":
    print(verify_document(int(sys.argv[1])))



