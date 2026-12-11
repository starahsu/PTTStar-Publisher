"""
PTTStar GitHub Actions Publisher

本檔案為獨立的發布腳本，供 `starahsu/PTTStar-Publisher` Repo 使用。
不得 import `publish/publish_pttstar.py`；以下既有常數與函式皆複製自
`publish/publish_pttstar.py`（baseSHA: c283933363e3dcd5abdbe24274a9c47f37c183a2）
並維持原邏輯：
- 常數：BUCKET_UPDATE, BUCKET_DOWNLOAD, DOMAIN_UPDATE, DOMAIN_DOWNLOAD,
  MAX_PURGE_PER_REQUEST, ZIP_SKIP_EXTENSIONS, ZIP_SKIP_DIRS, ZIP_SKIP_FILES,
  _VERSION_RE
- 函式：compute_file_sha256, normalize_relative_path, resolve_release_path,
  is_skipped_file, is_skipped_directory, _walk_error, iter_release_files,
  validate_release_directory, version_from_tag, _normalize_version_token,
  parse_version_txt, version_to_filename, validate_manifest_matches_release,
  get_upload_headers, make_s3_client, upload_to_r2, upload_scattered_files,
  get_urls_to_purge, purge_cloudflare_cache
"""

import argparse
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

import boto3
import requests

# ============================================================
# 可信常數（寫死於程式內，不接受 Release 指定）
# ============================================================
SOURCE_REPO = "starahsu/PTTStar"

BUCKET_UPDATE = "pttstar-update"
BUCKET_DOWNLOAD = "pttstar-download"
DOMAIN_UPDATE = "https://update.ptt-star.com"
DOMAIN_DOWNLOAD = "https://download.ptt-star.com"

MAX_PURGE_PER_REQUEST = 30

ZIP_SKIP_EXTENSIONS = {
    ".log", ".old", ".tmp", ".pdb", ".ilk", ".lib", ".exp", ".zip", ".py", ".bat",
    ".env", ".md", ".ps1", ".state",
}
ZIP_SKIP_DIRS = {"tmp", "__pycache__", ".git", ".vscode", ".vs"}
ZIP_SKIP_FILES = {
    "pttstar_update.log", "version.txt.tmp", ".env", ".env.example",
    ".release_state", ".release_backup.rc",
}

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


def is_skipped_file(filename):
    return (
        Path(filename).suffix.lower() in ZIP_SKIP_EXTENSIONS
        or filename.casefold() in {n.casefold() for n in ZIP_SKIP_FILES}
    )


def is_skipped_directory(dirname):
    return dirname.casefold() in {n.casefold() for n in ZIP_SKIP_DIRS}


def _walk_error(exc):
    raise exc


def iter_release_files(release_dir):
    release_dir = Path(release_dir).resolve()
    if not release_dir.is_dir():
        raise FileNotFoundError(f"Release 目錄不存在：{release_dir}")
    for root, dirs, files in os.walk(release_dir, followlinks=False, onerror=_walk_error):
        dirs[:] = [d for d in dirs if not is_skipped_directory(d)]
        for filename in files:
            if is_skipped_file(filename):
                continue
            if filename.casefold().startswith("pttstar-") and filename.casefold().endswith(".zip"):
                continue
            full_path = Path(root) / filename
            rel_path = full_path.relative_to(release_dir).as_posix()
            normalized = normalize_relative_path(rel_path)
            safe_path = resolve_release_path(release_dir, normalized)
            if not safe_path.is_file():
                raise FileNotFoundError(f"Release 檔案不存在：{safe_path}")
            yield safe_path, normalized, safe_path.stat().st_size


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
        return f"{m.group(1)} {m.group(2).capitalize()} 1"
    return fv


def parse_version_txt(path):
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
    if not local_path.is_file():
        raise FileNotFoundError(f"準備上傳的檔案不存在：{local_path}")
    if not r2_key or r2_key.startswith("/"):
        raise ValueError(f"不合法 key：{r2_key}")
    if dry_run:
        print(f"🟡 [Dry-Run] 模擬上傳 [{bucket}] {r2_key}")
        return
    ct, cc = get_upload_headers(local_path)
    s3_client.upload_file(
        str(local_path),
        bucket,
        r2_key,
        ExtraArgs={"ContentType": ct, "CacheControl": cc},
    )
    print(f"⬆️  [{bucket}] {r2_key}")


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


def download_required_assets(release, fv, source_token, download_dir):
    required_names = [
        f"PTTStar-{fv}.zip",
        "PTTStar-latest.zip",
        "version.txt",
        "SHA256SUMS.txt",
    ]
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
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"下載附件 {name} 連線失敗：{type(exc).__name__}"
            ) from None
        print(f"⬇️  已下載：{name}（{dest.stat().st_size:,} bytes）")
        downloaded[name] = dest

    return downloaded


def verify_sha256sums(sha256sums_path, file_map):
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
                if rel_part:
                    normalize_relative_path(rel_part)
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
            normalize_relative_path(rel_part)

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


def build_publish_plan(version_txt_path, release_dir, fv):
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
    purge_urls = get_urls_to_purge(version_txt_path, zip_names)

    return {
        "latest": latest,
        "scattered": scattered,
        "zips": zips,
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


def parse_args():
    p = argparse.ArgumentParser(description="PTTStar GitHub Actions Publisher")
    p.add_argument("--tag", required=True, help="Release tag，例如 v4.0.0-beta.16")
    p.add_argument("--dry-run", action="store_true", help="僅驗證並印出發布計畫，不上傳也不 purge")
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
            notes = rebuild_version_txt_notes(version_txt_path, release.get("body", ""))
            parse_version_txt(version_txt_path)

            # 步驟 8：印出發布計畫
            plan = build_publish_plan(version_txt_path, release_dir, fv)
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

            print("\n[1/4] 上傳散檔...")
            upload_scattered_files(s3, version_txt_path, release_dir, dry_run=False)

            print("\n[2/4] 上傳 ZIP...")
            upload_to_r2(s3, BUCKET_DOWNLOAD, downloaded[zip_name], zip_name, dry_run=False)
            upload_to_r2(s3, BUCKET_DOWNLOAD, downloaded[latest_zip_name], latest_zip_name, dry_run=False)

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
