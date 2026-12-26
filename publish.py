"""
PTTStar GitHub Actions Publisher

本檔案為獨立的發布腳本，供 `starahsu/PTTStar-Publisher` Repo 使用。
不得 import `publish/publish_pttstar.py`；以下既有常數與函式皆複製自
`publish/publish_pttstar.py`（baseSHA: c283933363e3dcd5abdbe24274a9c47f37c183a2）
並維持原邏輯：
- 常數：BUCKET_UPDATE, BUCKET_DOWNLOAD, DOMAIN_UPDATE, DOMAIN_DOWNLOAD,
  MAX_PURGE_PER_REQUEST, _VERSION_RE
- 函式：compute_file_sha256, normalize_relative_path, resolve_release_path,
  iter_release_files (shared platform_artifacts allowlist),
  validate_release_directory, version_from_tag, _normalize_version_token,
  parse_version_txt, version_to_filename, validate_manifest_matches_release,
  get_upload_headers, make_s3_client, upload_to_r2, upload_scattered_files,
  get_urls_to_purge, purge_cloudflare_cache
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote

import boto3
import requests

from botocore.exceptions import ClientError

if __package__:
    from . import v2_base
    from .platform_artifacts import (
        INDEX_NAME, validate_index, verify_artifact, iter_windows_release_files,
        validate_windows_manifest_path, WINDOWS_QT_RELEASE_DIRS, WINDOWS_QT_RETIRED_FILES,
        WEBSITE_FILES, WEBSITE_PURGE_URLS,
    )
else:
    import v2_base
    from platform_artifacts import (
        INDEX_NAME, validate_index, verify_artifact, iter_windows_release_files,
        validate_windows_manifest_path, WINDOWS_QT_RELEASE_DIRS, WINDOWS_QT_RETIRED_FILES,
        WEBSITE_FILES, WEBSITE_PURGE_URLS,
    )

# ============================================================
# 可信常數（寫死於程式內，不接受 Release 指定）
# ============================================================
SOURCE_REPO = "starahsu/PTTStar"

BUCKET_UPDATE = "pttstar-update"
BUCKET_DOWNLOAD = "pttstar-download"
BUCKET_WEBSITE = "pttstar-website"
DOMAIN_UPDATE = "https://update.ptt-star.com"
DOMAIN_DOWNLOAD = "https://download.ptt-star.com"

MAX_PURGE_PER_REQUEST = 30

# 版本格式：例如 4.0.0、4.0.0 Beta 9、4.0.0 RC 1、DELETED
_VERSION_RE = r"(?:\d+\.\d+\.\d+(?:\s+(?:Beta|RC)(?:\s+\d+)?)?|DELETED)"

REQUEST_TIMEOUT = 30
DOWNLOAD_TIMEOUT = (15, 120)


# ============================================================
# 複製自 publish/publish_pttstar.py 的基礎工具與驗證函式
# ============================================================
def compute_file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_relative_path(raw_path):
    if not isinstance(raw_path, str):
        raise ValueError("路徑必須是字串")

    path = raw_path.strip().replace("\\", "/")
    if not path:
        raise ValueError("路徑不可為空")
    if path.startswith("/"):
        raise ValueError(f"不允許絕對路徑：{raw_path}")
    if re.match(r"^[A-Za-z]:", path):
        raise ValueError(f"不允許磁碟機路徑：{raw_path}")
    if any(ord(ch) < 32 for ch in path):
        raise ValueError(f"路徑包含控制字元：{raw_path}")
    if any(ch in path for ch in '<>:"|?*'):
        raise ValueError(f"路徑包含不允許的字元：{raw_path}")

    parts = path.split("/")

    if any(" " in part for part in parts):
        raise ValueError(f"路徑不允許包含空白：{raw_path}")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"不允許不安全的路徑：{raw_path}")
    if any(part.endswith((" ", ".")) for part in parts):
        raise ValueError(f"路徑元件不可用空白或句點結尾：{raw_path}")

    reserved_names = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    for part in parts:
        stem = part.split(".", 1)[0].upper()
        if stem in reserved_names:
            raise ValueError(f"不允許 Windows 保留裝置名稱：{raw_path}")

    return "/".join(parts)


def resolve_release_path(release_dir, rel_path):
    root = Path(release_dir).resolve()
    normalized = normalize_relative_path(str(rel_path))
    full_path = root.joinpath(*normalized.split("/")).resolve()
    try:
        full_path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"路徑超出 Release 目錄：{rel_path}") from exc
    return full_path


def iter_release_files(release_dir):
    yield from iter_windows_release_files(release_dir)


def validate_release_directory(release_dir):
    release_dir = Path(release_dir).resolve()
    if not release_dir.is_dir():
        raise FileNotFoundError(f"發布中止：Release 目錄不存在：{release_dir}")
    exe_path = release_dir / "PTTStar.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"發布中止：找不到 PTTStar.exe：{exe_path}")
    return release_dir


def version_from_tag(tag):
    m = re.fullmatch(r"v(\d+\.\d+\.\d+)-beta\.(\d+)", tag, re.IGNORECASE)
    if m:
        return f"{m.group(1)} Beta {m.group(2)}"
    m = re.fullmatch(r"v(\d+\.\d+\.\d+)-rc\.(\d+)", tag, re.IGNORECASE)
    if m:
        return f"{m.group(1)} RC {m.group(2)}"
    m = re.fullmatch(r"v(\d+\.\d+\.\d+)", tag)
    if m:
        return m.group(1)
    raise ValueError(f"不支援的 Git Tag 格式：{tag}")


def _normalize_version_token(fv: str) -> str:
    if re.fullmatch(r"DELETED", fv, re.IGNORECASE):
        return "DELETED"
    # "4.0.0 Beta" → "4.0.0 Beta 1"（與 C++ 端 IsNewerVersion 的解析一致）
    m = re.fullmatch(r"(\d+\.\d+\.\d+)\s+(Beta|RC)", fv, re.IGNORECASE)
    if m:
        label = "RC" if m.group(2).upper() == "RC" else m.group(2).capitalize()
        return f"{m.group(1)} {label} 1"
    return fv


def parse_version_txt(path, *, bridge=False, previous_manifest=False):
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"找不到：{path}")
    with open(path, "r", encoding="utf-8-sig") as f:
        lines = [l.strip() for l in f if l.strip()]
    if not lines:
        raise ValueError("version.txt 空檔案")
    latest = lines[0]
    version_to_filename(latest)

    # 第一遍：SHA256 對照表
    sha256_map = {}
    for line in lines[1:]:
        if not line.startswith("#SHA256 "):
            continue
        parts = line[8:].split()
        if len(parts) != 2:
            raise ValueError(f"SHA256 格式錯誤：{line}")
        raw_path, digest = parts
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"SHA256 格式錯誤：{line}")
        rel = normalize_relative_path(raw_path)
        key = rel.casefold()
        if key in sha256_map:
            raise ValueError(f"重複 SHA256 路徑：{rel}")
        sha256_map[key] = digest.lower()

    # 第二遍：檔案記錄
    entries, seen = [], set()
    for line in lines[1:]:
        if line.startswith("#SHA256 "):
            continue
        if line.startswith("#"):
            continue
        m = re.fullmatch(rf"(.+?)\s+({_VERSION_RE})", line, re.IGNORECASE)
        if not m:
            raise ValueError(f"version.txt 格式錯：{line}")
        raw_path = m.group(1).strip()
        fv = _normalize_version_token(m.group(2).strip())
        rel = normalize_relative_path(raw_path)
        validate_windows_manifest_path(rel, fv, bridge=bridge, previous_manifest=previous_manifest)
        key = rel.casefold()
        if key in seen:
            raise ValueError(f"重複路徑：{rel}")
        seen.add(key)
        sha256 = sha256_map.get(key)
        if fv != "DELETED" and sha256 is None:
            raise ValueError(f"缺少 SHA256：{rel}")
        entries.append({"path": rel, "version": fv, "sha256": sha256})

    # 交叉驗證：每個 SHA256 必須對應到非 DELETED 的檔案記錄
    orphan = set(sha256_map.keys()) - seen
    if orphan:
        raise ValueError(
            f"孤立 SHA256 記錄（無對應檔案）：{', '.join(sorted(orphan))}"
        )

    deleted_with_hash = [
        e["path"] for e in entries
        if e["version"] == "DELETED" and e["sha256"] is not None
    ]
    if deleted_with_hash:
        raise ValueError(
            f"DELETED 記錄不應帶 SHA256：{', '.join(deleted_with_hash)}"
        )

    return latest, entries


def version_to_filename(version_str):
    v = version_str.strip()
    m = re.fullmatch(r"(\d+\.\d+\.\d+)\s+(Beta|RC)\s*(\d+)", v, re.IGNORECASE)
    if m:
        return f"{m.group(1)}-{m.group(2).lower()}.{m.group(3)}"
    if re.fullmatch(r"\d+\.\d+\.\d+", v):
        return v
    raise ValueError(f"不支援的版本：{v}")


def validate_manifest_matches_release(version_txt_path, release_dir):
    latest, entries = parse_version_txt(version_txt_path)
    release_dir = validate_release_directory(release_dir)

    manifest = {e["path"].casefold(): e["path"] for e in entries if e["version"] != "DELETED"}

    for e in entries:
        if e["version"] == "DELETED":
            continue
        p = resolve_release_path(release_dir, e["path"])
        if not p.is_file():
            raise FileNotFoundError(f"清單檔案不存在：{p}")
        actual = compute_file_sha256(p)
        if actual != e["sha256"]:
            raise RuntimeError(
                f"SHA256 不符：{e['path']}\n"
                f"  清單: {e['sha256']}\n"
                f"  實際: {actual}"
            )

    actual_files = {r.casefold(): r for _, r, _ in iter_release_files(release_dir)}
    missing = sorted(set(actual_files) - set(manifest))
    extra = sorted(set(manifest) - set(actual_files))

    if missing:
        raise RuntimeError(
            "解壓目錄有檔案不在清單裡：\n"
            + "\n".join(f"  - {actual_files[k]}" for k in missing)
        )
    if extra:
        raise RuntimeError(
            "清單有檔案但解壓目錄不存在：\n"
            + "\n".join(f"  - {manifest[k]}" for k in extra)
        )

    print(f"✅ Manifest 驗證通過：{len(actual_files)} 個檔案，SHA256 全部相符")


def get_upload_headers(local_path):
    ext = Path(local_path).suffix.lower()
    types = {
        ".zip": "application/zip",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".wav": "audio/wav",
        ".html": "text/html; charset=utf-8",
        ".htm": "text/html; charset=utf-8",
        ".xml": "application/xml; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".ico": "image/x-icon",
        ".svg": "image/svg+xml",
    }
    return (types.get(ext, "application/octet-stream"), "no-cache")


def make_s3_client(r2_endpoint_url, r2_access_key_id, r2_secret_access_key):
    return boto3.client(
        service_name="s3",
        endpoint_url=r2_endpoint_url,
        aws_access_key_id=r2_access_key_id,
        aws_secret_access_key=r2_secret_access_key,
        region_name="auto",
    )


def upload_to_r2(s3_client, bucket, local_path, r2_key, dry_run=False):
    local_path = Path(local_path)
    if bucket == BUCKET_WEBSITE and (r2_key not in WEBSITE_FILES or local_path.name != r2_key):
        raise ValueError("Unapproved website upload key")
    if not local_path.is_file():
        raise FileNotFoundError(f"準備上傳的檔案不存在：{local_path}")
    if not r2_key or r2_key.startswith("/"):
        raise ValueError(f"不合法 key：{r2_key}")
    if dry_run:
        print(f"🟡 [Dry-Run] 模擬上傳 [{bucket}] {r2_key}")
        return
    ct, cc = get_upload_headers(local_path)
    if bucket == BUCKET_WEBSITE:
        ct, cc = "text/html; charset=utf-8", "no-store"
    s3_client.upload_file(
        str(local_path),
        bucket,
        r2_key,
        ExtraArgs={"ContentType": ct, "CacheControl": cc},
    )
    print(f"⬆️  [{bucket}] {r2_key}")


V2_LATEST = "v2/latest.json"


def _v2_head(s3, bucket, key):
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _v2_get(s3, bucket, key, limit):
    try:
        result = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None, None
        raise
    body = result["Body"]
    try:
        if result["ContentLength"] > limit:
            raise ValueError("oversize published object: " + key)
        data = body.read(limit + 1)
        if len(data) != result["ContentLength"] or len(data) > limit:
            raise ValueError("wrong published object length: " + key)
        return data, result["ETag"]
    finally:
        body.close()


def assert_v1_not_frozen(s3):
    """The old release route is allowed only before bridge activation."""
    if _v2_head(s3, BUCKET_UPDATE, V2_LATEST) is not None:
        raise RuntimeError("V1 publishing frozen: signed V2 catalog exists")
    raw, _ = _v2_get(s3, BUCKET_UPDATE, "version.txt", v2_base.META_LIMIT)
    if raw is not None:
        lines = raw.decode("utf-8-sig").splitlines()
        if any(line.strip().lower().startswith("pttstarupdate.exe ") for line in lines):
            raise RuntimeError("V1 publishing frozen: bridge manifest exists")


def _v2_matches(s3, bucket, key, data, head):
    if head is None:
        return False
    if head["ContentLength"] != len(data):
        return False
    metadata = head.get("Metadata", {})
    if "sha256" in metadata:
        return metadata["sha256"] == v2_base.sha(data)
    # Older objects may have no SHA metadata. Do not assume a multipart ETag
    # is a SHA; verify actual bytes rather than rewriting an existing object.
    raw, _ = _v2_get(s3, bucket, key, len(data))
    return raw == data


def _v2_put(s3, bucket, key, data, *, etag=None, immutable=False, content_type="application/octet-stream"):
    condition = {"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type,
                  CacheControl="public, max-age=31536000, immutable" if immutable else "no-store",
                  Metadata={"sha256": v2_base.sha(data)}, **condition)
    head = _v2_head(s3, bucket, key)
    if not _v2_matches(s3, bucket, key, data, head):
        raise RuntimeError("uploaded object verification failed: " + key)


def publish_v2_release(s3, package, output, version, sign, verify, *, previous_zip=None,
                       compatibility_or_security=False, bridge_dir=None, expected_prior_v1=None,
                       website_files=None, website_checksums=None, purge=None, dry_run=False, expected_catalog_sha256=None,
                       require_base_website=False):
    """Opt-in signed release in the existing Publisher. No key loading or new service.

    `previous_zip` is the exact approved current immutable base on R2, cached
    locally; `bridge_dir` is the one-time validated legacy scatter staging.
    The caller supplies the existing trusted signing provider and cache purge
    function. Dry-run performs read-only remote preflight, never put or purge.
    """
    if not dry_run and purge is None:
        raise ValueError("existing targeted purge callback required")
    old_catalog, old_etag = _v2_get(s3, BUCKET_UPDATE, V2_LATEST, v2_base.META_LIMIT)
    existing = old_catalog is not None
    bridge_attempt = bridge_dir is not None
    if existing:
        old, entries = v2_base.read_catalog(old_catalog, verify)
        if (expected_catalog_sha256 is not None and v2_base.sha(old_catalog) != expected_catalog_sha256
                and old["latest"] != version):
            raise ValueError("approved previous catalog changed")
    elif expected_catalog_sha256 is not None:
        raise ValueError("approved previous catalog missing")
    if existing and not bridge_attempt:
        if expected_prior_v1 is not None or previous_zip is None:
            raise ValueError("signed route is active; V1 bridge frozen and current base required")
        serial = old["serial"] if old["latest"] == version else old["serial"] + 1
        path = Path(previous_zip)
        if v2_base.safe_entry(path).st_size > v2_base.TOTAL_LIMIT + 4 * v2_base.META_LIMIT:
            raise ValueError("oversize previous base")
        previous = path.read_bytes()
        base, base_serial, _ = v2_base.verify_base(previous, verify)
        if (path.name != "PTTStar-" + v2_base.slug(base["version"]) + ".zip"
                or base_serial > old["serial"] or base["version"] not in entries
                or entries[base["version"]]["manifest_sha256"] != v2_base.sha(v2_base.encode(base))
                or not _v2_matches(s3, BUCKET_DOWNLOAD, path.name, previous,
                                   _v2_head(s3, BUCKET_DOWNLOAD, path.name))):
            raise ValueError("previous base is not the verified published object")
    else:
        if bridge_dir is None or not isinstance(expected_prior_v1, bytes) or previous_zip is not None:
            raise ValueError("first V2 release requires exact approved V1 bridge and prior manifest")
        prior_lines = expected_prior_v1.decode("utf-8-sig").splitlines()
        if (not prior_lines or v2_base.version_order(version) <= v2_base.version_order(prior_lines[0].strip())
                or any(line.strip().lower().startswith("pttstarupdate.exe ") for line in prior_lines)):
            raise ValueError("bridge must advance a non-bridge V1 manifest")
        if existing and (old["serial"] != 1 or old["latest"] != version or len(entries) != 1):
            raise ValueError("V1 bridge already frozen by a later catalog")
        serial = 1
    raw_stage = v2_base.package_files(package)
    result = v2_base.build_base(package, output, version, serial, sign, verify,
                                previous_zip=previous_zip, previous_catalog=old_catalog,
                                compatibility_or_security=compatibility_or_security)
    catalog = result["catalog"]
    checked, entries = v2_base.read_catalog(catalog, verify)
    target = result["manifest"]
    root = Path(output)
    manifest_key = "v2/manifests/" + v2_base.slug(version) + ".json"
    manifest_bytes = (root / manifest_key).read_bytes()
    payload = v2_base.verified(manifest_bytes, verify)
    if (checked["latest"] != version or v2_base.strict_json(payload) != target
            or entries[version]["manifest_sha256"] != v2_base.sha(payload)):
        raise ValueError("signed catalog/manifest mismatch")
    immutable = {}
    for item in target["files"]:
        key = "v2/blobs/" + item["sha256"] + ".gz"
        raw = raw_stage[item["path"]]
        gz = (root / key).read_bytes()
        if (len(gz) != item["compressed_size"] or len(raw) != item["size"]
                or v2_base.sha(raw) != item["sha256"]):
            raise ValueError("staged blob/manifest mismatch")
        decoder = zlib.decompressobj(31)
        if (decoder.decompress(gz, len(raw) + 1) != raw or not decoder.eof
                or decoder.unused_data or decoder.unconsumed_tail):
            raise ValueError("invalid staged blob")
        immutable[(BUCKET_UPDATE, key)] = (gz, "application/gzip")
    immutable[(BUCKET_UPDATE, manifest_key)] = (manifest_bytes, "application/json; charset=utf-8")
    if result["base_zip"] is not None:
        path = result["base_zip"]
        if require_base_website and not website_files:
            raise ValueError("new base requires approved website download link")
        raw = path.read_bytes()
        _, _, fixed = v2_base.verify_base(raw, verify)
        if any(fixed[rel] != v2_base.sha(raw_stage[rel]) for rel in v2_base.FIXED):
            raise ValueError("base fixed files changed during staging")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            state = v2_base.strict_json(archive.read("PTTStar-" + v2_base.slug(version) + "/" + v2_base.STATE))
        if state["catalog"].encode("ascii") != catalog or state["manifest"].encode("ascii") != manifest_bytes:
            raise ValueError("base state differs from exact activation catalog")
        immutable[(BUCKET_DOWNLOAD, path.name)] = (raw, "application/zip")
    # Preflight every immutable dependency before writing any. A disagreement
    # means stop, not overwrite a content-addressed URL.
    missing = []
    for (bucket, key), (data, ct) in immutable.items():
        head = _v2_head(s3, bucket, key)
        if head is None:
            missing.append((bucket, key, data, ct))
        elif not _v2_matches(s3, bucket, key, data, head):
            raise ValueError("immutable published object conflict: " + key)
    mutable, urls = [], []
    if bridge_attempt:
        bridge = Path(bridge_dir)
        v2_base.safe_entry(bridge, True)
        if v2_base.package_files(bridge / "raw") != raw_stage:
            raise ValueError("bridge raw bytes differ from signed package")
        bridge_manifest = bridge / "version.txt"
        if v2_base.safe_entry(bridge_manifest).st_size > v2_base.META_LIMIT or len(expected_prior_v1) > v2_base.META_LIMIT:
            raise ValueError("oversize bridge manifest")
        bridge_version, records = parse_version_txt(bridge_manifest, bridge=True)
        bridge_bytes = bridge_manifest.read_bytes()
        active = {e["path"]: e["sha256"] for e in records if e["version"] != "DELETED"}
        if bridge_version != version or active != {p: v2_base.sha(b) for p, b in raw_stage.items()}:
            raise ValueError("bridge manifest does not match signed package")
        # Verify the bridge file-specific labels against the exact approved old
        # V1 manifest. A changed blob stamped as old could be skipped by Legacy.
        with tempfile.TemporaryDirectory(prefix="pttstar-bridge-prior-") as scratch:
            prior_path = Path(scratch) / "version.txt"
            prior_path.write_bytes(expected_prior_v1)
            prior_version, prior_records = parse_version_txt(prior_path, previous_manifest=True)
        prior_by_path = {e["path"].casefold(): e for e in prior_records}
        old_exe = prior_by_path.get("pttstar.exe")
        if (old_exe is None or old_exe["version"] == "DELETED"
                or old_exe["sha256"] == active["PTTStar.exe"]):
            raise ValueError("bridge requires an active, changed prior executable")
        retired = {e["path"].casefold() for e in records if e["version"] == "DELETED"}
        if retired != WINDOWS_QT_RETIRED_FILES.intersection(prior_by_path):
            raise ValueError("bridge retired tombstones differ from prior manifest")
        for e in records:
            rel, label = e["path"], e["version"]
            old_record = prior_by_path.get(rel.casefold())
            if (old_record and old_record["version"] != "DELETED"
                    and v2_base.version_order(old_record["version"]) > v2_base.version_order(prior_version)):
                raise ValueError("prior file version exceeds published version")
            if label == "DELETED":
                if old_record is None:
                    raise ValueError("bridge tombstone not in prior manifest")
                continue
            expected = version
            if (rel not in v2_base.FIXED and rel != "PTTStar.exe" and old_record
                    and old_record["version"] != "DELETED" and old_record["sha256"] == e["sha256"]):
                expected = old_record["version"]
            if label != expected or v2_base.version_order(label) > v2_base.version_order(version):
                raise ValueError("incorrect bridge file version: " + rel)
        prior, prior_etag = _v2_get(s3, BUCKET_UPDATE, "version.txt", v2_base.META_LIMIT)
        if prior not in (expected_prior_v1, bridge_bytes) or (existing and prior != bridge_bytes):
            raise ValueError("V1 prior manifest changed")
        for rel, data in sorted(raw_stage.items(), key=lambda item: (item[0] == "PTTStar.exe", item[0])):
            head = _v2_head(s3, BUCKET_UPDATE, rel)
            if not _v2_matches(s3, BUCKET_UPDATE, rel, data, head):
                if prior == bridge_bytes:
                    raise ValueError("frozen bridge raw object differs: " + rel)
                mutable.append((BUCKET_UPDATE, rel, data, head["ETag"] if head else None, get_upload_headers(rel)[0]))
        # Include all bridge-version paths even on exact retry: an earlier
        # activation may have written raw bytes, then failed before purge.
        urls.extend(DOMAIN_UPDATE + "/" + quote(e["path"], safe="/-._~")
                    for e in records if e["version"] in (version, "DELETED"))
        if prior != bridge_bytes:
            # Activate the frozen legacy route after the raw bytes, but before
            # the signed pointer. A pre-pointer interruption is retryable.
            mutable.append((BUCKET_UPDATE, "version.txt", bridge_bytes, prior_etag, "text/plain; charset=utf-8"))
        urls.append(DOMAIN_UPDATE + "/version.txt")
    if website_files is not None:
        if set(website_files) != set(WEBSITE_FILES) or set(website_checksums or {}) != set(WEBSITE_FILES):
            raise ValueError("exact approved website pair and checksums required")
        for name in WEBSITE_FILES:
            path = Path(website_files[name]); v2_base.safe_entry(path)
            if path.name != name or path.stat().st_size > v2_base.FILE_LIMIT:
                raise ValueError("invalid website asset")
            raw = path.read_bytes()
            if v2_base.sha(raw) != website_checksums[name]:
                raise ValueError("website checksum mismatch")
            if (require_base_website and name=="download.html" and result["base_zip"] is not None
                    and (DOMAIN_DOWNLOAD+"/"+result["base_zip"].name).encode() not in raw):
                raise ValueError("approved download page does not reference the new immutable base")
            head = _v2_head(s3, BUCKET_WEBSITE, name)
            if not _v2_matches(s3, BUCKET_WEBSITE, name, raw, head):
                mutable.append((BUCKET_WEBSITE, name, raw, head["ETag"] if head else None, "text/html; charset=utf-8"))
                urls.extend(WEBSITE_PURGE_URLS[:2] if name == "index.html" else WEBSITE_PURGE_URLS[2:])
    pointer_changed = old_catalog != catalog
    if website_files and not missing:
        # Resume after all immutable writes may mean HTML was already written
        # but its previous purge never ran. This is a bounded pair only.
        urls.extend(WEBSITE_PURGE_URLS)
    urls.append(DOMAIN_UPDATE + "/" + V2_LATEST)
    plan = {"immutable_uploads": [(b, k) for b, k, _, _ in missing],
            "mutable_uploads": [(b, k) for b, k, _, _, _ in mutable],
            "activate_latest": pointer_changed, "purge_urls": list(dict.fromkeys(urls)),
            "base_zip": result["base_zip"], "delta_bytes": result["delta_bytes"],
            "catalog_sha256": v2_base.sha(catalog), "catalog_serial": checked["serial"]}
    if dry_run:
        return plan
    for bucket, key, data, ct in missing:
        _v2_put(s3, bucket, key, data, immutable=True, content_type=ct)
    for bucket, key, data, etag, ct in mutable:
        _v2_put(s3, bucket, key, data, etag=etag, content_type=ct)
    if pointer_changed:
        _v2_put(s3, BUCKET_UPDATE, V2_LATEST, catalog, etag=old_etag, content_type="application/json; charset=utf-8")
    plan["purge_ok"] = purge(plan["purge_urls"])
    return plan


def upload_scattered_files(s3_client, version_txt_path, release_dir, dry_run=False):
    latest, entries = parse_version_txt(version_txt_path)
    print("🔍 驗證所有散佈檔案...")
    valid = []
    skipped = 0

    for e in entries:
        if e["version"] == "DELETED":
            continue
        p = resolve_release_path(release_dir, e["path"])
        if not p.is_file():
            raise FileNotFoundError(f"清單檔案不存在：{p}")
        actual = compute_file_sha256(p)
        if actual != e["sha256"]:
            raise RuntimeError(
                f"SHA256 不符：{e['path']}\n"
                f"  清單: {e['sha256']}\n"
                f"  實際: {actual}"
            )

        if e["version"] == latest:
            valid.append((e["path"], p))
        else:
            skipped += 1

    print(f"⬆️  上傳 {len(valid)} 個檔案（跳過 {skipped} 個未變更）...")
    up = []
    for rel, p in valid:
        upload_to_r2(s3_client, BUCKET_UPDATE, p, rel, dry_run)
        up.append(rel)
    return up


def get_urls_to_purge(version_txt_path, zip_keys):
    latest, entries = parse_version_txt(version_txt_path)
    urls = []
    for e in entries:
        if e["version"] != latest and e["version"] != "DELETED":
            continue
        enc = quote(e["path"], safe="/-._~")
        urls.append(f"{DOMAIN_UPDATE}/{enc}")
    for k in zip_keys:
        urls.append(f"{DOMAIN_DOWNLOAD}/{quote(k, safe='/-._~')}")
    urls.append(f"{DOMAIN_UPDATE}/version.txt")
    return list(dict.fromkeys(urls))


def purge_cloudflare_cache(urls, cf_zone_id=None, cf_api_token=None, dry_run=False):
    if not urls:
        print("🟡 沒有要 purge 的 URL")
        return True
    if dry_run:
        print(f"🟡 [Dry-Run] 模擬 Purge {len(urls)} 個 URL")
        return True

    api = f"https://api.cloudflare.com/client/v4/zones/{cf_zone_id}/purge_cache"
    headers = {
        "Authorization": f"Bearer {cf_api_token}",
        "Content-Type": "application/json",
    }
    total_ok, all_ok = 0, True
    for start in range(0, len(urls), MAX_PURGE_PER_REQUEST):
        chunk = urls[start:start + MAX_PURGE_PER_REQUEST]
        try:
            r = requests.post(api, json={"files": chunk}, headers=headers, timeout=30)
            r.raise_for_status()
            res = r.json()
            if not res.get("success", False):
                raise RuntimeError(f"Cloudflare 失敗：{res}")
            total_ok += len(chunk)
            print(f"🧹 Purge {total_ok}/{len(urls)}")
        except requests.RequestException as exc:
            all_ok = False
            status = exc.response.status_code if exc.response is not None else "network_error"
            print(f"❌ Purge 批次失敗（{status}）")
        except Exception as exc:
            all_ok = False
            print(f"❌ Purge 批次失敗：{exc}")
    print(f"{'✅' if all_ok else '⚠️'} Purge 結果：{total_ok}/{len(urls)}")
    return all_ok


# ============================================================
# Publisher 專屬流程
# ============================================================
def _github_headers(source_token, accept="application/vnd.github+json"):
    return {
        "Authorization": f"Bearer {source_token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def fetch_release_by_tag(tag, source_token):
    url = f"https://api.github.com/repos/{SOURCE_REPO}/releases/tags/{quote(tag, safe='')}"
    try:
        r = requests.get(
            url,
            headers=_github_headers(source_token),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"取得 GitHub Release 連線失敗：{type(exc).__name__}") from None

    if r.status_code != 200:
        raise RuntimeError(f"取得 GitHub Release 失敗：HTTP {r.status_code}")

    try:
        release = r.json()
    except ValueError as exc:
        raise RuntimeError("GitHub Release 回應不是合法 JSON") from exc

    if release.get("draft") is not False:
        raise RuntimeError("Release 仍為 Draft 狀態，拒絕發布")
    if release.get("tag_name") != tag:
        raise RuntimeError(
            f"Release tag_name ({release.get('tag_name')}) 與指定 tag ({tag}) 不符"
        )

    print(
        f"✅ Release 驗證通過：id={release.get('id')}, "
        f"prerelease={release.get('prerelease')}, "
        f"published_at={release.get('published_at')}"
    )
    return release


def download_required_assets(release, fv, source_token, download_dir, required_names=None, *, max_sizes=None):
    if required_names is None:
        required_names = [
            f"PTTStar-{fv}.zip",
            "PTTStar-latest.zip",
            "version.txt",
            "SHA256SUMS.txt",
        ]
        if any(a.get("name") == INDEX_NAME for a in release.get("assets", [])):
            required_names.append(INDEX_NAME)
        if any(a.get("name") in WEBSITE_FILES for a in release.get("assets", [])):
            required_names.extend(WEBSITE_FILES)
    assets_by_name = {}
    for asset in release.get("assets", []):
        name = asset.get("name")
        if name in required_names:
            if name in assets_by_name:
                raise RuntimeError(f"Release 包含重複附件：{name}")
            assets_by_name[name] = asset

    missing = [name for name in required_names if name not in assets_by_name]
    if missing:
        raise RuntimeError(f"Release 缺少必要附件：{', '.join(missing)}")

    download_dir = Path(download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    downloaded = {}
    headers = _github_headers(source_token, accept="application/octet-stream")

    for name in required_names:
        asset = assets_by_name[name]
        asset_url = asset.get("url")
        if max_sizes is not None and (type(asset.get("size")) is not int or not 0<asset["size"]<=max_sizes[name]):
            raise ValueError("signed source asset size out of bounds: "+name)
        if not asset_url:
            raise RuntimeError(f"附件 {name} 缺少 API url")
        dest = download_dir / name
        try:
            with requests.get(
                asset_url,
                headers=headers,
                stream=True,
                timeout=DOWNLOAD_TIMEOUT,
            ) as r:
                if r.status_code != 200:
                    raise RuntimeError(f"下載附件 {name} 失敗：HTTP {r.status_code}")
                received = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            received += len(chunk)
                            if max_sizes is not None and received>asset["size"]:
                                raise ValueError("signed source asset exceeds declared size: "+name)
                            f.write(chunk)
                if max_sizes is not None and received!=asset["size"]:
                    raise ValueError("signed source asset length mismatch: "+name)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"下載附件 {name} 連線失敗：{type(exc).__name__}"
            ) from None
        print(f"⬇️  已下載：{name}（{dest.stat().st_size:,} bytes）")
        downloaded[name] = dest

    return downloaded


def parse_sha256sums(sha256sums_path):
    text = Path(sha256sums_path).read_text(encoding="utf-8-sig")
    parsed = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.fullmatch(r"([0-9a-fA-F]{64})\s+(.+)", line)
        if not m:
            raise ValueError(f"SHA256SUMS.txt 格式錯誤：{raw_line}")
        digest = m.group(1).lower()
        filename = m.group(2).strip()
        if filename in parsed:
            raise ValueError(f"SHA256SUMS.txt 重複項目：{filename}")
        parsed[filename] = digest
    return parsed


def verify_sha256sums(sha256sums_path, file_map):
    parsed = parse_sha256sums(sha256sums_path)
    for name, path in file_map.items():
        if name not in parsed:
            raise RuntimeError(f"SHA256SUMS.txt 缺少檔案：{name}")
        actual = compute_file_sha256(path)
        if actual != parsed[name]:
            raise RuntimeError(
                f"SHA256 不符：{name}\n"
                f"  預期: {parsed[name]}\n"
                f"  實際: {actual}"
            )

    print(f"✅ SHA256SUMS 驗證通過（{len(file_map)} 個檔案）")



def fetch_tag_commit(tag, source_token):
    """GitHub resolves lightweight and annotated tags to a source commit."""
    url = f"https://api.github.com/repos/{SOURCE_REPO}/commits/{quote(tag, safe='')}"
    r = requests.get(url, headers=_github_headers(source_token), timeout=REQUEST_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"Cannot resolve release tag: HTTP {r.status_code}")
    commit = r.json().get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError("Invalid release source commit")
    return commit


def verify_platform_assets(release, downloaded, tag, version, fv, source_token, download_dir):
    """Return optional download bucket files, never update-bucket entries."""
    if INDEX_NAME not in downloaded:
        # Legacy releases may have four assets, but a new index cannot be
        # silently omitted while its checksum remains in the release.
        sums = downloaded.get("SHA256SUMS.txt")
        if sums is not None and any(
            line.strip().endswith("  " + INDEX_NAME)
            for line in sums.read_text(encoding="utf-8-sig").splitlines()
        ):
            raise RuntimeError("Missing release-artifacts.json")
        if any(re.fullmatch(r"PTTStar-.*-(?:macos|linux)-(?:arm64|x64)\.(?:zip|dmg|tar\.gz)",
                            str(a.get("name", ""))) for a in release.get("assets", [])):
            raise RuntimeError("Platform assets require release-artifacts.json")
        return {}
    index_path = downloaded[INDEX_NAME]
    # Authenticate the index bytes against the existing asset checksum list
    # before using the index to choose which additional assets to retrieve.
    sums = downloaded["SHA256SUMS.txt"]
    verify_sha256sums(sums, {INDEX_NAME: index_path})
    commit = fetch_tag_commit(tag, source_token)
    entries = validate_index(json.loads(index_path.read_text(encoding="utf-8")),
                             tag, version, fv, commit)
    platform_names = [e["filename"] for e in entries if e["platform"] != "windows-x64"]
    extra = download_required_assets(release, fv, source_token, download_dir,
                                     required_names=platform_names)
    if extra:
        verify_sha256sums(sums, extra)
    for entry in entries:
        path = downloaded.get(entry["filename"]) or extra[entry["filename"]]
        verify_artifact(entry, path)
    extra[INDEX_NAME] = index_path
    return extra

def verify_website_assets(release, downloaded, platform_files):
    """New website releases pin both HTML files and every stage checksum."""
    sums = downloaded["SHA256SUMS.txt"]
    parsed = parse_sha256sums(sums)
    website = set(WEBSITE_FILES)
    if not (website.intersection(downloaded) or website.intersection(parsed)):
        return {}
    if not website.issubset(downloaded) or not website.issubset(parsed):
        raise RuntimeError("Website release requires index.html and download.html with both checksums")
    if INDEX_NAME not in platform_files:
        raise RuntimeError("Website release requires the formal platform index")
    expected = (set(downloaded) - {"SHA256SUMS.txt"}) | set(platform_files)
    if set(parsed) != expected:
        raise RuntimeError("Unexpected or missing checksum entry in website release")
    names = [asset.get("name") for asset in release.get("assets", [])]
    if (any(not isinstance(name, str) for name in names) or
            len(names) != len(set(names)) or set(names) != expected | {"SHA256SUMS.txt"}):
        raise RuntimeError("Unexpected, missing or duplicate website release attachment")
    files = {name: downloaded[name] for name in WEBSITE_FILES}
    verify_sha256sums(sums, files)
    return files


def preflight_website_access(s3_client):
    # Existing objects must be readable with the already configured R2 token.
    # Read access is not proof of write access; no probing mutation is made.
    for name in WEBSITE_FILES:
        try:
            s3_client.head_object(Bucket=BUCKET_WEBSITE, Key=name)
        except Exception:
            raise RuntimeError("Website preflight failed: " + name) from None


def extract_zip_safely(zip_path, fv, extract_root):
    root_prefix = f"PTTStar-{fv}/"
    extract_root = Path(extract_root).resolve()
    extract_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"ZIP 損壞：{bad}")

        members = zf.infolist()
        if not members:
            raise ValueError("ZIP 檔案為空")

        for info in members:
            # 拒絕符號連結
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError(f"ZIP 包含符號連結，拒絕解壓：{info.filename}")

            raw_name = info.filename
            if info.is_dir():
                if raw_name == root_prefix:
                    target_dir = (extract_root / f"PTTStar-{fv}").resolve()
                    target_dir.relative_to(extract_root)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    continue
                if not raw_name.startswith(root_prefix):
                    raise ValueError(f"ZIP 成員不在 {root_prefix} 之下：{raw_name}")
                norm_full = normalize_relative_path(raw_name.rstrip("/"))
                rel_part = raw_name[len(root_prefix):].rstrip("/")
                if normalize_relative_path(rel_part).casefold() not in WINDOWS_QT_RELEASE_DIRS:
                    raise ValueError(f"Unapproved Windows release directory: {rel_part}")
                target_dir = extract_root.joinpath(*norm_full.split("/")).resolve()
                target_dir.relative_to(extract_root)
                target_dir.mkdir(parents=True, exist_ok=True)
                continue

            if not raw_name.startswith(root_prefix):
                raise ValueError(f"ZIP 成員不在 {root_prefix} 之下：{raw_name}")
            norm_full = normalize_relative_path(raw_name)
            rel_part = raw_name[len(root_prefix):]
            if not rel_part:
                raise ValueError(f"ZIP 成員路徑無效：{raw_name}")
            validate_windows_manifest_path(normalize_relative_path(rel_part), "")

            target_file = extract_root.joinpath(*norm_full.split("/")).resolve()
            target_file.relative_to(extract_root)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target_file, "wb") as dst:
                shutil.copyfileobj(src, dst)

    release_dir = extract_root / f"PTTStar-{fv}"
    if not release_dir.is_dir():
        raise RuntimeError(f"解壓後找不到根目錄：{root_prefix}")
    return release_dir


def build_notes_from_release_body(body):
    notes = []
    prefix = ""
    for raw_line in (body or "").splitlines():
        stripped_full = raw_line.strip()
        if stripped_full.startswith("#"):
            if "新增" in stripped_full:
                prefix = "[新增] "
            elif "改善" in stripped_full:
                prefix = "[改善] "
            elif "修正" in stripped_full:
                prefix = "[修正] "
            else:
                prefix = ""
            continue

        stripped_left = raw_line.lstrip()
        if stripped_left.startswith("- ") or stripped_left.startswith("* "):
            raw_text = stripped_left[2:]
            norm_text = " ".join(raw_text.split())
            if any(ord(ch) < 32 for ch in norm_text):
                raise ValueError(f"Release note 包含控制字元：{raw_text!r}")
            if norm_text:
                notes.append(f"#NOTE {prefix}{norm_text}")

    if not notes:
        raise ValueError("Release body 中沒有任何清單項目，無法產生 #NOTE")
    return notes


def rebuild_version_txt_notes(version_txt_path, release_body):
    notes = build_notes_from_release_body(release_body)

    raw_bytes = Path(version_txt_path).read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_newline = text.endswith(("\r\n", "\n"))

    lines = text.splitlines()
    first_note_idx = None
    mandatory_idx = None
    filtered_lines = []

    for line in lines:
        s = line.strip()
        is_note = s == "#NOTE" or s.startswith("#NOTE ")
        if is_note:
            if first_note_idx is None:
                first_note_idx = len(filtered_lines)
            continue
        if s == "#MANDATORY" or s.startswith("#MANDATORY "):
            if mandatory_idx is None:
                mandatory_idx = len(filtered_lines)
        filtered_lines.append(line)

    if first_note_idx is not None:
        insert_idx = first_note_idx
    elif mandatory_idx is not None:
        insert_idx = mandatory_idx + 1
    else:
        insert_idx = 1 if filtered_lines else 0

    new_lines = (
        filtered_lines[:insert_idx] + notes + filtered_lines[insert_idx:]
    )
    new_text = newline.join(new_lines)
    if trailing_newline:
        new_text += newline

    out_bytes = new_text.encode("utf-8")
    if has_bom:
        out_bytes = b"\xef\xbb\xbf" + out_bytes
    Path(version_txt_path).write_bytes(out_bytes)

    print(f"✅ 已重建 #NOTE（共 {len(notes)} 行）：")
    for n in notes:
        print(f"   {n}")
    return notes


def build_publish_plan(version_txt_path, release_dir, fv, platform_files=None, website_files=None):
    latest, entries = parse_version_txt(version_txt_path)
    scattered = []
    for e in entries:
        if e["version"] == "DELETED":
            continue
        if e["version"] == latest:
            p = resolve_release_path(release_dir, e["path"])
            ct, _ = get_upload_headers(p)
            scattered.append((BUCKET_UPDATE, e["path"], ct))

    zip_names = [f"PTTStar-{fv}.zip", "PTTStar-latest.zip"]
    zips = [(BUCKET_DOWNLOAD, name, "application/zip") for name in zip_names]
    version_entry = (BUCKET_UPDATE, "version.txt", "text/plain; charset=utf-8")
    platform_files = platform_files or {}
    platforms = [(BUCKET_DOWNLOAD, name, get_upload_headers(path)[0])
                 for name, path in platform_files.items()]
    purge_urls = get_urls_to_purge(version_txt_path, zip_names + list(platform_files))
    website_files = website_files or {}
    websites = []
    if website_files:
        if set(website_files) != set(WEBSITE_FILES):
            raise ValueError("Unapproved website publish plan")
        websites = [(BUCKET_WEBSITE, name, "text/html; charset=utf-8") for name in WEBSITE_FILES]
        purge_urls.extend(WEBSITE_PURGE_URLS)

    return {
        "latest": latest,
        "scattered": scattered,
        "zips": zips,
        "platforms": platforms,
        "websites": websites,
        "version_entry": version_entry,
        "purge_urls": purge_urls,
        "zip_names": zip_names,
    }


def print_publish_plan(plan):
    print("\n" + "=" * 60)
    print(f"發布計畫（版本：{plan['latest']}）")
    print("=" * 60)
    print(f"(a) 散檔（共 {len(plan['scattered'])} 個）：")
    for bucket, key, ct in plan["scattered"]:
        print(f"    [{bucket}] {key}  ({ct})")
    print("(b) ZIP：")
    for bucket, key, ct in plan["zips"]:
        print(f"    [{bucket}] {key}  ({ct})")
    if plan.get("platforms"):
        print("(b2) Platform downloads and index (download bucket only):")
        for bucket, key, ct in plan["platforms"]:
            print(f"    [{bucket}] {key}  ({ct})")
    if plan.get("websites"):
        print("(b3) Website pages (no-store):")
        for bucket, key, ct in plan["websites"]:
            print(f"    [{bucket}] {key}  ({ct})")
    print("(c) 清單（最後上傳）：")
    vb, vk, vct = plan["version_entry"]
    print(f"    [{vb}] {vk}  ({vct})")
    print(f"(d) Purge URL（共 {len(plan['purge_urls'])} 個）：")
    for u in plan["purge_urls"]:
        print(f"    {u}")
    print("=" * 60)


def check_required_publish_env():
    if not os.getenv("R2_ENDPOINT_URL"):
        account_id = (os.getenv("ACCOUNT_ID") or os.getenv("R2_ACCOUNT_ID") or "").strip()
        if account_id:
            os.environ["R2_ENDPOINT_URL"] = f"https://{account_id}.r2.cloudflarestorage.com"

    required = [
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_ENDPOINT_URL",
        "CF_ZONE_ID",
        "CF_API_TOKEN",
    ]
    env_values = {}
    missing = []
    for name in required:
        val = os.getenv(name)
        if not val:
            missing.append(name)
        else:
            env_values[name] = val
    if missing:
        raise RuntimeError("缺少環境變數：" + ", ".join(missing))
    return env_values


def write_step_summary(tag, version_display, fv, plan, notes, dry_run, status_text):
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    mode = "Dry Run" if dry_run else "Publish"
    lines = [
        f"## PTTStar {mode}: `{tag}` ({version_display})",
        "",
        f"- **狀態**: {status_text}",
        f"- **散檔數量**: {len(plan['scattered'])}",
        f"- **ZIP**: `PTTStar-{fv}.zip`, `PTTStar-latest.zip`",
        f"- **Purge URL 數量**: {len(plan['purge_urls'])}",
        f"- **#NOTE 行數**: {len(notes)}",
    ]
    if not dry_run and status_text == "PUBLISH OK":
        lines.extend([
            "",
            "### 下載網址",
            f"- {DOMAIN_DOWNLOAD}/PTTStar-{fv}.zip",
            f"- {DOMAIN_DOWNLOAD}/PTTStar-latest.zip",
        ])
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _signed_source_package(s3, meta, assets, scratch, verify, stage):
    """Reconstruct the approved 37-file target from local delta + immutable origin."""
    records=stage.validate_inventory(meta["inventory"])
    version=meta["version"]; mode=meta["mode"]
    package=scratch/"package"; package.mkdir()
    output=scratch/"output"; output.mkdir()
    blob_dir=output/"v2"/"blobs"; blob_dir.mkdir(parents=True)
    base_path=None; base_data={}
    if mode!="bridge":
        old_raw,_=_v2_get(s3,BUCKET_UPDATE,V2_LATEST,v2_base.META_LIMIT)
        if old_raw is None: raise ValueError("approved previous catalog missing")
        old, entries=v2_base.read_catalog(old_raw,verify)
        retry=old["latest"]==version
        if not retry and v2_base.sha(old_raw)!=meta["prior_catalog_sha256"]:
            raise ValueError("approved previous catalog changed")
        mraw,_=_v2_get(s3,BUCKET_UPDATE,"v2/manifests/"+v2_base.slug(old["latest"])+".json",v2_base.META_LIMIT)
        if mraw is None: raise ValueError("prior latest manifest missing")
        previous=stage.trusted_manifest(mraw,entries,verify)
        if not retry and set(meta["blobs"]) & {f["sha256"] for f in previous["files"]}:
            raise ValueError("source delta includes unchanged known blob")
        if retry and any(records[f["path"]]["sha256"]!=f["sha256"] or records[f["path"]]["size"]!=f["size"] for f in previous["files"]):
            raise ValueError("published target differs from approved retry")
        ref=meta["previous_base"]
        base_raw,_=_v2_get(s3,BUCKET_DOWNLOAD,ref["filename"],v2_base.TOTAL_LIMIT+4*v2_base.META_LIMIT)
        if base_raw is None or v2_base.sha(base_raw)!=ref["sha256"]:
            raise ValueError("approved current base digest mismatch")
        base,_,fixed=v2_base.verify_base(base_raw,verify)
        if ref["filename"]!="PTTStar-"+v2_base.slug(base["version"])+".zip":
            raise ValueError("published base filename mismatch")
        base_path=scratch/ref["filename"]; base_path.write_bytes(base_raw)
        if mode=="delta":
            if any(records[p]["sha256"]!=fixed[p] for p in v2_base.FIXED):
                raise ValueError("fixed helper/license changed; explicit compatibility refresh required")
            with zipfile.ZipFile(io.BytesIO(base_raw)) as archive:
                prefix="PTTStar-"+v2_base.slug(base["version"])+"/"
                base_data={p:archive.read(prefix+p) for p in records}
    payload=stage.bounded_file(assets[stage.PAYLOAD],v2_base.TOTAL_LIMIT+4*v2_base.META_LIMIT)
    full=mode!="delta"
    prefix="PTTStar-"+v2_base.slug(version)+"/"
    supplied=stage.zip_contents(payload, {prefix+p for p in records} if full else {h+".gz" for h in meta["blobs"]})
    downloaded={}
    for rel,record in records.items():
        digest=record["sha256"]
        if full:
            raw=supplied[prefix+rel]; gz=None
        elif rel in v2_base.FIXED:
            raw=base_data[rel]; gz=None
        else:
            gz=supplied.get(digest+".gz")
            if gz is not None: raw=stage.unzip_blob(gz,record)
            elif v2_base.sha(base_data[rel])==digest: raw=base_data[rel]
            else:
                gz=downloaded.get(digest)
                if gz is None:
                    gz,_=_v2_get(s3,BUCKET_UPDATE,"v2/blobs/"+digest+".gz",v2_base.FILE_LIMIT)
                    if gz is None: raise ValueError("approved target blob missing: "+rel)
                    downloaded[digest]=gz
                raw=stage.unzip_blob(gz,record)
        if len(raw)!=record["size"] or v2_base.sha(raw)!=digest:
            raise ValueError("approved target file differs: "+rel)
        if rel in v2_base.MANAGED and mode!="bridge" and not (blob_dir/(digest+".gz")).exists():
            key="v2/blobs/"+digest+".gz"
            candidate=gz if gz is not None else gzip.compress(raw,compresslevel=6,mtime=0)
            head=_v2_head(s3,BUCKET_UPDATE,key)
            if head is not None and not _v2_matches(s3,BUCKET_UPDATE,key,candidate,head):
                candidate=downloaded.get(digest)
                if candidate is None: candidate,_=_v2_get(s3,BUCKET_UPDATE,key,v2_base.FILE_LIMIT)
                if candidate is None: raise ValueError("published blob disappeared")
            elif head is None and not full and digest+".gz" not in supplied:
                raise ValueError("existing immutable target blob missing: "+rel)
            stage.unzip_blob(candidate,record)
            v2_base.immutable(blob_dir/(digest+".gz"),candidate)
        path=package/rel; path.parent.mkdir(parents=True,exist_ok=True); path.write_bytes(raw)
    if stage.inventory(v2_base.package_files(package))!=sorted(meta["inventory"],key=lambda item:item["path"]):
        raise ValueError("reconstructed package differs from approved inventory")
    return package,output,base_path


def run_signed_v2_release(args, release, source_token, scratch):
    """Explicit dispatch in the same approved Publisher workflow; no fallback."""
    if __package__:
        from . import v2_stage as stage, v2_bridge
    else:
        import v2_stage as stage
        import v2_bridge
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    if not stage.is_sha(args.approved_sums_sha256):
        raise ValueError("signed route requires exact approved SHA256SUMS digest")
    dl=scratch/"assets"
    assets=download_required_assets(release,"",source_token,dl,[stage.SUMS,stage.META],
                                    max_sizes={stage.SUMS:v2_base.META_LIMIT,stage.META:v2_base.META_LIMIT})
    if compute_file_sha256(assets[stage.SUMS])!=args.approved_sums_sha256:
        raise ValueError("approved checksum list changed")
    verify_sha256sums(assets[stage.SUMS],{stage.META:assets[stage.META]})
    meta=v2_base.strict_json(assets[stage.META].read_bytes())
    public=os.getenv("PTTSTAR_V2_PUBLIC_KEY",""); floor=os.getenv("PTTSTAR_V2_MINIMUM_VERSION","")
    verify=stage.verifier(public)
    stage.validate_metadata(meta,args.tag,fetch_tag_commit(args.tag,source_token),public,floor)
    expected=stage.expected_assets(meta)
    names=[a.get("name") for a in release.get("assets",[])]
    if (set(names)!=expected|{stage.SUMS} or len(names)!=len(set(names))
            or set(parse_sha256sums(assets[stage.SUMS]))!=expected):
        raise ValueError("unexpected, missing or duplicate signed source asset")
    remaining=sorted(expected-{stage.META})
    limits={n:(v2_base.TOTAL_LIMIT+4*v2_base.META_LIMIT if n==stage.PAYLOAD else
               v2_base.META_LIMIT if n==stage.PRIOR else v2_base.FILE_LIMIT) for n in remaining}
    assets.update(download_required_assets(release,"",source_token,dl,remaining,max_sizes=limits))
    verify_sha256sums(assets[stage.SUMS],{n:assets[n] for n in expected})
    # Secret is supplied only by existing environment injection; never logged,
    # serialized or passed as a process argument. Reject before any R2 access.
    secret=os.environ.get("PTTSTAR_V2_SIGNING_KEY","")
    if not stage.is_sha(secret): raise ValueError("trusted signing key unavailable")
    try:
        key=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(secret))
        matches=key.public_key().public_bytes_raw().hex()==public
    except (ValueError,TypeError):
        raise ValueError("trusted signing key unavailable") from None
    finally:
        del secret
    if not matches: raise ValueError("trusted signing key does not match approved build public key")
    cfg=check_required_publish_env()
    s3=make_s3_client(cfg["R2_ENDPOINT_URL"],cfg["R2_ACCESS_KEY_ID"],cfg["R2_SECRET_ACCESS_KEY"])
    package,output,previous=_signed_source_package(s3,meta,assets,scratch,verify,stage)
    kwargs={"previous_zip":previous,"compatibility_or_security":meta["mode"]=="compatibility-refresh",
            "expected_catalog_sha256":meta["prior_catalog_sha256"],"dry_run":args.dry_run,"require_base_website":True}
    if meta["mode"]=="bridge":
        bridge=scratch/"bridge"; bridge.mkdir()
        prior=assets[stage.PRIOR]
        v2_bridge.build_bridge(package,bridge,meta["version"],prior,notes=meta["notes"],parse_manifest=parse_version_txt)
        kwargs.update(bridge_dir=bridge,expected_prior_v1=prior.read_bytes())
    if meta["website"]:
        # Existing approved website pair, no new template or release-body rewrite.
        kwargs.update(website_files={name:assets[name] for name in WEBSITE_FILES},
                      website_checksums={name:parse_sha256sums(assets[stage.SUMS])[name] for name in WEBSITE_FILES})
    plan=publish_v2_release(s3,package,output,meta["version"],key.sign,verify,
        purge=lambda urls:purge_cloudflare_cache(urls,cf_zone_id=cfg["CF_ZONE_ID"],cf_api_token=cfg["CF_API_TOKEN"]),**kwargs)
    print("Signed V2 source bytes:",assets[stage.PAYLOAD].stat().st_size,
          "immutable writes:",len(plan["immutable_uploads"]),"mutable writes:",len(plan["mutable_uploads"]),
          "base refresh:",plan["base_zip"] is not None,"activate:",plan["activate_latest"])
    for url in plan["purge_urls"]: print("Targeted purge:",url)
    base=plan["base_zip"] or previous
    print("Next staging base:",base.name,"SHA256:",compute_file_sha256(base),"catalog serial:",plan["catalog_serial"],
          "catalog SHA256:",plan["catalog_sha256"])
    if args.dry_run: print("SIGNED DRY RUN OK (no R2 writes or purge)"); return 0
    if not plan["purge_ok"]: print("Signed published; cache purge incomplete"); return 2
    print("SIGNED PUBLISH OK"); return 0


def parse_args():
    p = argparse.ArgumentParser(description="PTTStar GitHub Actions Publisher")
    p.add_argument("--tag", required=True, help="Release tag，例如 v4.0.0-beta.16")
    p.add_argument("--dry-run", action="store_true", help="僅驗證並印出發布計畫，不上傳也不 purge")
    p.add_argument("--signed-v2",action="store_true",help="Explicit approved signed V2 release")
    p.add_argument("--approved-sums-sha256",help="Exact approved signed source asset checksum list digest")
    return p.parse_args()


def main():
    args = parse_args()
    tag = args.tag

    # 步驟 1：tag 格式驗證
    try:
        version_display = version_from_tag(tag)
        fv = version_to_filename(version_display)
    except ValueError as exc:
        print(f"❌ Tag 格式錯誤：{exc}", file=sys.stderr)
        return 1
    print(f"📌 Tag 驗證通過：{tag} → {version_display} (fv={fv})")

    source_token = os.getenv("SOURCE_REPO_TOKEN")
    if not source_token:
        print("❌ 缺少環境變數：SOURCE_REPO_TOKEN", file=sys.stderr)
        return 1

    try:
        # 步驟 2：取得 GitHub Release
        release = fetch_release_by_tag(tag, source_token)

        with tempfile.TemporaryDirectory(prefix="pttstar_pub_") as tmpdir:
            tmp_path = Path(tmpdir)
            if getattr(args,"signed_v2",False):
                return run_signed_v2_release(args,release,source_token,tmp_path)
            dl_dir = tmp_path / "assets"
            extract_root = tmp_path / "extracted"

            # 步驟 3：下載 4 個必要附件
            downloaded = download_required_assets(release, fv, source_token, dl_dir)

            zip_name = f"PTTStar-{fv}.zip"
            latest_zip_name = "PTTStar-latest.zip"
            version_txt_path = downloaded["version.txt"]
            sha256sums_path = downloaded["SHA256SUMS.txt"]

            # 步驟 4：驗證 SHA256SUMS
            verify_sha256sums(
                sha256sums_path,
                {
                    zip_name: downloaded[zip_name],
                    latest_zip_name: downloaded[latest_zip_name],
                    "version.txt": version_txt_path,
                },
            )

            # 步驟 5：解析 version.txt，首行必須等於顯示版本
            platform_files = verify_platform_assets(
                release, downloaded, tag, version_display, fv, source_token, dl_dir,
            )
            website_files = verify_website_assets(release, downloaded, platform_files)
            if compute_file_sha256(downloaded[zip_name]) != compute_file_sha256(downloaded[latest_zip_name]):
                raise RuntimeError("Windows latest ZIP differs from versioned ZIP")
            latest, _ = parse_version_txt(version_txt_path)
            if latest != version_display:
                raise RuntimeError(
                    f"version.txt 首行版本 ({latest}) 與 Tag 顯示版本 ({version_display}) 不符"
                )
            print(f"✅ version.txt 版本檢查通過：{latest}")

            # 步驟 6：安全解壓並驗證 manifest 與解壓目錄一致
            release_dir = extract_zip_safely(downloaded[zip_name], fv, extract_root)
            validate_manifest_matches_release(version_txt_path, release_dir)

            # 步驟 7：用 Release body 重建 #NOTE
            if website_files:
                # The new mode ships the exact approved, checksum-pinned #NOTE
                # bytes. Legacy 4/5-asset releases retain their historical body rewrite.
                notes = [line for line in version_txt_path.read_text(encoding="utf-8-sig").splitlines()
                         if line.startswith("#NOTE ")]
            else:
                notes = rebuild_version_txt_notes(version_txt_path, release.get("body", ""))
            parse_version_txt(version_txt_path)

            # 步驟 8：印出發布計畫
            plan = build_publish_plan(version_txt_path, release_dir, fv, platform_files, website_files)
            print_publish_plan(plan)

            # 步驟 9：dry-run 或正式上傳 + purge
            if args.dry_run:
                print("\nDRY RUN OK")
                write_step_summary(
                    tag, version_display, fv, plan, notes, True, "DRY RUN OK"
                )
                return 0

            env_cfg = check_required_publish_env()
            s3 = make_s3_client(
                env_cfg["R2_ENDPOINT_URL"],
                env_cfg["R2_ACCESS_KEY_ID"],
                env_cfg["R2_SECRET_ACCESS_KEY"],
            )

            assert_v1_not_frozen(s3)
            if website_files:
                preflight_website_access(s3)

            print("\n[1/4] 上傳散檔...")
            upload_scattered_files(s3, version_txt_path, release_dir, dry_run=False)

            print("\n[2/4] 上傳 ZIP...")
            upload_to_r2(s3, BUCKET_DOWNLOAD, downloaded[zip_name], zip_name, dry_run=False)
            upload_to_r2(s3, BUCKET_DOWNLOAD, downloaded[latest_zip_name], latest_zip_name, dry_run=False)

            # All attachments are validated before the first R2 upload.
            # Versioned platform packages first; their index is the last download
            # key, followed by the unchanged Windows updater commit marker.
            for name, path in platform_files.items():
                if name != INDEX_NAME:
                    upload_to_r2(s3, BUCKET_DOWNLOAD, path, name, dry_run=False)
            if INDEX_NAME in platform_files:
                upload_to_r2(s3, BUCKET_DOWNLOAD, platform_files[INDEX_NAME], INDEX_NAME, dry_run=False)

            # Website files must succeed before activating the Windows updater.
            for name, path in website_files.items():
                upload_to_r2(s3, BUCKET_WEBSITE, path, name, dry_run=False)

            print("\n[3/4] 上傳 version.txt...")
            upload_to_r2(s3, BUCKET_UPDATE, version_txt_path, "version.txt", dry_run=False)

            print("\n[4/4] 清除 Cloudflare 快取...")
            purge_ok = purge_cloudflare_cache(
                plan["purge_urls"],
                cf_zone_id=env_cfg["CF_ZONE_ID"],
                cf_api_token=env_cfg["CF_API_TOKEN"],
                dry_run=False,
            )
            if not purge_ok:
                print("檔案已上傳，但快取清除不完整", file=sys.stderr)
                write_step_summary(
                    tag,
                    version_display,
                    fv,
                    plan,
                    notes,
                    False,
                    "檔案已上傳，但快取清除不完整 (exit 2)",
                )
                return 2

            print("\nPUBLISH OK")
            print(f"下載網址：{DOMAIN_DOWNLOAD}/{zip_name}")
            print(f"下載網址：{DOMAIN_DOWNLOAD}/{latest_zip_name}")
            write_step_summary(
                tag, version_display, fv, plan, notes, False, "PUBLISH OK"
            )
            return 0
    except Exception as exc:
        print(f"❌ 發布失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
