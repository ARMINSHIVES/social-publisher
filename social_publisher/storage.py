"""Temporary public copy of a video for Instagram's video_url (Meta cURLs the file itself; ig_content_publishing).

Any S3-compatible bucket works; config.toml [bucket] names it. The object lives only until Meta has fetched it: it is
deleted once the container reaches FINISHED or fails, and the signed URL expires after url_ttl_s anyway.
"""
import uuid
from pathlib import Path

from . import config, vault


class Bucket:
    def __init__(self, cfg: dict | None = None):
        cfg = cfg or config.load()["bucket"]
        if not cfg.get("endpoint_url"):
            raise RuntimeError("bucket.endpoint_url is empty in config.toml (see the README's bucket setup)")
        key, sec = vault.secret("R2_ACCESS_KEY_ID"), vault.secret("R2_SECRET_ACCESS_KEY")
        if not key or not sec:
            raise RuntimeError("R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY missing from Credential Manager")
        import boto3   # heavy; only needed on a real Instagram publish
        self.s3 = boto3.client("s3", endpoint_url=cfg["endpoint_url"], aws_access_key_id=key,
                               aws_secret_access_key=sec, region_name=cfg.get("region", "auto"))
        self.name, self.ttl = cfg["name"], int(cfg.get("url_ttl_s", 3600))

    def put(self, path: Path) -> tuple[str, str]:
        """Upload under a random key; returns (key, signed GET URL)."""
        key = f"tmp/{uuid.uuid4().hex}{path.suffix}"
        self.s3.upload_file(str(path), self.name, key, ExtraArgs={"ContentType": "video/mp4"})
        url = self.s3.generate_presigned_url("get_object", Params={"Bucket": self.name, "Key": key},
                                             ExpiresIn=self.ttl)
        return key, url

    def delete(self, key: str) -> None:
        self.s3.delete_object(Bucket=self.name, Key=key)
