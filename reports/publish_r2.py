"""Upload the reports built by build_all.py to Cloudflare R2 and write reports/published/manifest.json.

    reports/.venv/Scripts/python.exe reports/publish_r2.py            # every built city
    reports/.venv/Scripts/python.exe reports/publish_r2.py agra pune  # some cities

Needs R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET, in the environment or in
reports/.env (never committed). A file already in the bucket with the same size and MD5 is not sent again.
Commit and push reports/published/manifest.json afterwards: the backend on Render reads it.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
BUILT = os.path.join(HERE, "built")
MANIFEST = os.path.join(HERE, "published", "manifest.json")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def load_env():
    p = os.path.join(HERE, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def upload(s3, bucket, path, key, ctype):
    size, digest = os.path.getsize(path), md5(path)
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        if head["ContentLength"] == size and head.get("Metadata", {}).get("md5") == digest:
            return size, False
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
            raise
    s3.upload_file(path, bucket, key, ExtraArgs={"ContentType": ctype, "Metadata": {"md5": digest}})
    return size, True


def main():
    load_env()
    need = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing {', '.join(missing)} (set them in reports/.env)")
    bucket = os.environ["R2_BUCKET"]
    s3 = boto3.client("s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                      aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                      aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto",
                      config=Config(signature_version="s3v4", retries={"max_attempts": 5}))

    manifest = {"cities": {}}
    if os.path.exists(MANIFEST):
        with open(MANIFEST, encoding="utf-8") as fh:
            manifest = json.load(fh)
    wanted = sys.argv[1:] or sorted(os.listdir(BUILT))
    sent_bytes = 0
    for city in wanted:
        res_path = os.path.join(BUILT, city, "result.json")
        if not os.path.exists(res_path):
            print(f"{city}: not built, skipped")
            continue
        with open(res_path, encoding="utf-8") as fh:
            res = json.load(fh)
        folder, zpath = res["folder"], res["zip"]
        files = []
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".docx") or name.startswith("~$"):
                continue
            key = f"reports/{city}/{name}"
            size, sent = upload(s3, bucket, os.path.join(folder, name), key, DOCX)
            sent_bytes += size if sent else 0
            files.append({"name": name, "key": key, "size_bytes": size,
                          "kind": "comparison" if name.startswith("00_") else "waterbody"})
        zname = os.path.basename(zpath)
        zkey = f"reports/{city}/{zname}"
        zsize, sent = upload(s3, bucket, zpath, zkey, "application/zip")
        sent_bytes += zsize if sent else 0
        manifest["cities"][city] = {
            "city_name": res.get("city_name"), "built_at": res["built_at"], "seconds": res["seconds"],
            "total": res.get("total"), "failed": res.get("failed", []), "files": files,
            "zip": {"name": zname, "key": zkey, "size_bytes": zsize},
        }
        print(f"{city}: {len(files)} reports + ZIP in the bucket", flush=True)
    manifest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
    with open(MANIFEST, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1, ensure_ascii=False)
    print(f"Uploaded {sent_bytes / 1e9:.2f} GB. {len(manifest['cities'])} cities in {MANIFEST}")
    print("Now commit and push reports/published/manifest.json so Render picks it up.")


if __name__ == "__main__":
    main()
