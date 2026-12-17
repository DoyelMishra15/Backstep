"""Empty S3 buckets completely (every object version and delete marker) and prove they are empty.

``aws s3 rm --recursive`` only deletes current versions. On a versioned bucket (the SAM-managed artifact bucket is
one) that leaves old versions and delete markers behind, and deleting the bucket's stack then fails or the bucket
survives. This module removes everything under a prefix, reports what it removed, and raises if anything is left.

    python -m backstep.teardown empty BUCKET --whole-bucket     # a bucket this project owns
    python -m backstep.teardown empty BUCKET --prefix STACK/    # only this project's files in a shared bucket

An empty prefix is refused unless ``--whole-bucket`` is given, so a shared bucket cannot be emptied by accident.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Optional, Sequence

from backstep.errors import BackstepError


class TeardownError(BackstepError):
    """The bucket could not be emptied, or objects remain after deletion."""


def _owner(account: Optional[str]) -> dict[str, str]:
    return {"ExpectedBucketOwner": account} if account else {}


def _listing(s3: Any, bucket: str, prefix: str, account: Optional[str]) -> list[dict[str, str]]:
    objects: list[dict[str, str]] = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix, **_owner(account)):
        for entry in (*page.get("Versions", []), *page.get("DeleteMarkers", [])):
            objects.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
    return objects


def empty_bucket(
    s3: Any, bucket: str, *, prefix: str = "", whole_bucket: bool = False, account: Optional[str] = None, batch: int = 1000,
) -> dict[str, int]:
    if not prefix and not whole_bucket:
        raise TeardownError("refusing to empty a whole bucket without --whole-bucket (pass --prefix to remove only this project's files)")
    if not 1 <= batch <= 1000:
        raise TeardownError("batch must be between 1 and 1000")
    objects = _listing(s3, bucket, prefix, account)
    deleted = 0
    for start in range(0, len(objects), batch):
        chunk = objects[start:start + batch]
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True}, **_owner(account))
        errors = response.get("Errors", [])
        if errors:
            first = errors[0]
            raise TeardownError(f"{len(errors)} object(s) could not be deleted, e.g. {first.get('Key')}: {first.get('Code')} {first.get('Message')}")
        deleted += len(chunk)
    left = _listing(s3, bucket, prefix, account)
    if left:
        raise TeardownError(f"{len(left)} object version(s) remain in s3://{bucket}/{prefix} after deletion, e.g. {left[0]['Key']}")
    return {"deleted": deleted, "remaining": 0}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import boto3

    parser = argparse.ArgumentParser(prog="python -m backstep.teardown")
    sub = parser.add_subparsers(dest="command", required=True)
    empty = sub.add_parser("empty", help="delete every version and delete marker under a prefix and verify")
    empty.add_argument("bucket")
    empty.add_argument("--prefix", default="")
    empty.add_argument("--whole-bucket", action="store_true")
    empty.add_argument("--region")
    args = parser.parse_args(argv)
    try:
        session = boto3.session.Session(region_name=args.region)
        account = session.client("sts").get_caller_identity()["Account"]
        result = empty_bucket(session.client("s3"), args.bucket, prefix=args.prefix, whole_bucket=args.whole_bucket, account=account)
    except BackstepError as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    print(f"s3://{args.bucket}/{args.prefix}: deleted {result['deleted']} object version(s); verified empty")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
