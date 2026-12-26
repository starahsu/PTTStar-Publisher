"""Offline V2 base assembly. No credentials, network, or publishing entry point.

The caller supplies a trusted Ed25519 signer and matching verifier. The production
key/provider and signed catalog history belong to the subsequent Publisher phase.
"""
import base64
import gzip
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path

if __package__:
    from .platform_artifacts import WINDOWS_QT_CANONICAL_FILES, WINDOWS_V2_BASE_FIXED_FILES
else:
    from platform_artifacts import WINDOWS_QT_CANONICAL_FILES, WINDOWS_V2_BASE_FIXED_FILES

MANAGED = frozenset(WINDOWS_QT_CANONICAL_FILES)
FIXED = WINDOWS_V2_BASE_FIXED_FILES
STATE = "_pttstar-update-v2.json"
FILE_LIMIT = 128 * 1024 * 1024
TOTAL_LIMIT = 512 * 1024 * 1024
META_LIMIT = 1024 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")


def strict_json(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj
    return json.loads(data, object_pairs_hook=unique)


def slug(version):
    m = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?: (Beta|RC) (0|[1-9][0-9]*))?", version)
    if not m or len(version) > 50 or any(int(x) > 2147483647 for x in (*m.groups()[:3], m[5] or "0")):
        raise ValueError("invalid canonical version")
    base = ".".join(m.groups()[:3])
    return base if not m[4] else base + "-" + m[4].lower() + "." + m[5]


def version_order(version):
    canonical = slug(version)
    base, _, preview = canonical.partition("-")
    return (*map(int, base.split(".")),
            0 if preview.startswith("beta.") else 1 if preview.startswith("rc.") else 2,
            int(preview.split(".")[1]) if preview else 0)


def read_catalog(envelope, verify):
    catalog = strict_json(verified(envelope, verify))
    if (not isinstance(catalog, dict) or set(catalog) != {"schema_version", "latest", "versions", "serial"}
            or type(catalog["schema_version"]) is not int or catalog["schema_version"] != 1
            or type(catalog["serial"]) is not int or not 0 < catalog["serial"] < 2**64
            or not isinstance(catalog["versions"], list) or not 0 < len(catalog["versions"]) <= 2048):
        raise ValueError("invalid catalog")
    slug(catalog["latest"])
    entries = {}
    for item in catalog["versions"]:
        if (not isinstance(item, dict) or set(item) != {"version", "manifest_sha256", "switchable", "yanked"}
                or not isinstance(item["manifest_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["manifest_sha256"])
                or type(item["switchable"]) is not bool or type(item["yanked"]) is not bool):
            raise ValueError("invalid catalog entry")
        version = item["version"]
        slug(version)
        if version in entries:
            raise ValueError("duplicate catalog version")
        entries[version] = item
    if catalog["latest"] not in entries or entries[catalog["latest"]]["yanked"]:
        raise ValueError("invalid catalog latest")
    return catalog, entries


def rolling_catalog(version, payload, serial, sign, verify, previous=None):
    record = {"version": version, "manifest_sha256": sha(payload), "switchable": True, "yanked": False}
    entries = []
    if previous is not None:
        old, by_version = read_catalog(previous, verify)
        if old["latest"] == version and by_version[version] == record and serial == old["serial"]:
            return previous  # exact retry, no same-serial equivocation
        if serial <= old["serial"] or version in by_version or version_order(version) <= version_order(old["latest"]):
            raise ValueError("catalog release must advance serial and latest")
        entries = old["versions"]
    if len(entries) >= 2048:
        raise ValueError("catalog is full")
    result = signed(encode({"schema_version": 1, "latest": version, "serial": serial,
                            "versions": entries + [record]}), sign, verify)
    read_catalog(result, verify)
    return result


def signed(payload, sign, verify):
    signature = sign(payload)
    if not isinstance(signature, bytes) or len(signature) != 64 or not verify(payload, signature):
        raise ValueError("signature not accepted by trusted verifier")
    return encode({"payload": base64.b64encode(payload).decode("ascii"), "signature": signature.hex()})


def verified(envelope, verify):
    if len(envelope) > META_LIMIT:
        raise ValueError("oversize envelope")
    obj = strict_json(envelope)
    if not isinstance(obj, dict) or set(obj) != {"payload", "signature"} or not isinstance(obj["signature"], str) or not re.fullmatch(r"[0-9a-f]{128}", obj["signature"]):
        raise ValueError("invalid envelope")
    raw = base64.b64decode(obj["payload"], validate=True)
    if not verify(raw, bytes.fromhex(obj["signature"])):
        raise ValueError("invalid signature")
    return raw


def safe_entry(path, directory=False):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"link/reparse forbidden: {path.name}")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError(f"wrong file type: {path.name}")
    return info


def package_files(root):
    """Accept the exact staged package, never read an unknown file or directory."""
    root = Path(root).absolute()
    safe_entry(root, True)
    expected = MANAGED | FIXED
    dirs = {p.split("/")[0] for p in expected if "/" in p}
    files = {}
    for node in root.iterdir():
        if node.name in dirs:
            safe_entry(node, True)
            for child in node.iterdir():
                rel = child.relative_to(root).as_posix()
                if rel not in expected:
                    raise ValueError(f"unexpected staged entry: {rel}")
                files[rel] = child
        else:
            if node.name not in expected:
                raise ValueError(f"unexpected staged entry: {node.name}")
            files[node.name] = node
    if set(files) != expected:
        raise ValueError("incomplete staged base")
    total = 0
    data = {}
    for rel, path in sorted(files.items()):
        n = safe_entry(path).st_size
        if n > FILE_LIMIT or n > TOTAL_LIMIT - total:
            raise ValueError("oversize base")
        raw = path.read_bytes()
        if len(raw) != n or not raw:
            raise ValueError("empty or changed staged file")
        total += n
        data[rel] = raw
    return data


def make_dir(path):
    if not path.exists():
        path.mkdir()
    safe_entry(path, True)


def immutable(path, data):
    """Install completed local bytes without replacing an existing object."""
    if path.exists():
        safe_entry(path)
        if path.stat().st_size != len(data) or path.read_bytes() != data:
            raise ValueError(f"immutable object conflict: {path.name}")
        return False
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        # A same-filesystem hardlink publishes a fully written file atomically
        # and cannot replace a concurrent existing object.
        try:
            os.link(temp, path)
        except FileExistsError:
            safe_entry(path)
            if path.stat().st_size != len(data) or path.read_bytes() != data:
                raise ValueError(f"immutable object conflict: {path.name}")
            return False
        return True
    finally:
        os.unlink(temp)


def prepare_version(data, version, sign, verify, blob_dir):
    records, blobs = [], {}
    for rel in sorted(MANAGED):
        raw = data[rel]
        digest = sha(raw)
        gz = blobs.get(digest)
        if gz is None:
            existing = blob_dir / (digest + ".gz")
            if existing.exists():
                if safe_entry(existing).st_size > FILE_LIMIT:
                    raise ValueError("oversize existing blob")
                gz = existing.read_bytes()
                # Raw digest is identity. Reuse the original valid gzip bytes
                # even if a later compressor would emit a different stream.
                decoder = zlib.decompressobj(31)
                try:
                    restored = decoder.decompress(gz, len(raw) + 1)
                except zlib.error as exc:
                    raise ValueError("invalid existing gzip") from exc
                if restored != raw or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                    raise ValueError("existing blob does not match raw identity")
            else:
                gz = gzip.compress(raw, compresslevel=6, mtime=0)
            blobs[digest] = gz
        if len(gz) < 20 or len(gz) > FILE_LIMIT:
            raise ValueError("compressed file out of bounds")
        records.append({"path": rel, "size": len(raw), "sha256": digest,
                        "compression": "gzip", "compressed_size": len(gz)})
    if sum(f["compressed_size"] for f in records) > TOTAL_LIMIT:
        raise ValueError("compressed total out of bounds")
    manifest = {"schema_version": 1, "platform": "windows-x64", "version": version, "files": records}
    payload = encode(manifest)
    return manifest, payload, signed(payload, sign, verify), blobs


def verify_base(zip_bytes, verify):
    """Verify all managed members against the exact signed state in the ZIP."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        infos = archive.infolist()
        if len(infos) != len(MANAGED | FIXED) + 1 or any(i.is_dir() for i in infos):
            raise ValueError("wrong base ZIP inventory")
        # Unix ZIP attributes may instruct extractors to create a symlink,
        # FIFO, device or other special entry even with matching signed bytes.
        if any(stat.S_IFMT(i.external_attr >> 16) not in (0, stat.S_IFREG) for i in infos):
            raise ValueError("non-regular base ZIP member")
        state_entries = [i for i in infos if i.filename.endswith("/" + STATE)]
        if len(state_entries) != 1 or state_entries[0].file_size > 4 * META_LIMIT:
            raise ValueError("missing or oversized base state")
        state = strict_json(archive.read(state_entries[0]))
        if set(state) != {"catalog", "manifest", "pin"} or state["pin"] != "":
            raise ValueError("invalid base state")
        payload = verified(state["manifest"].encode(), verify)
        catalog, entries = read_catalog(state["catalog"].encode(), verify)
        manifest = strict_json(payload)
        version = manifest["version"]
        prefix = "PTTStar-" + slug(version) + "/"
        expected = {prefix + p for p in MANAGED | FIXED | {STATE}}
        if {i.filename for i in infos} != expected or sum(i.file_size for i in infos) > TOTAL_LIMIT + 4 * META_LIMIT:
            raise ValueError("unexpected base ZIP member")
        if set(manifest) != {"schema_version", "platform", "version", "files"} or manifest["schema_version"] != 1 or manifest["platform"] != "windows-x64":
            raise ValueError("invalid base manifest")
        if (catalog["latest"] != version or entries[version] != {"version": version,
                "manifest_sha256": sha(payload), "switchable": True, "yanked": False}):
            raise ValueError("base catalog does not match signed manifest")
        records = manifest["files"]
        if len(records) != len(MANAGED) or {f["path"] for f in records} != MANAGED:
            raise ValueError("wrong managed manifest inventory")
        for f in records:
            if (set(f) != {"path", "size", "sha256", "compression", "compressed_size"}
                    or type(f["size"]) is not int or not 0 < f["size"] <= FILE_LIMIT
                    or type(f["compressed_size"]) is not int or not 20 <= f["compressed_size"] <= FILE_LIMIT
                    or f["compression"] != "gzip" or archive.getinfo(prefix + f["path"]).file_size != f["size"]):
                raise ValueError("invalid base file record")
            raw = archive.read(prefix + f["path"])
            if sha(raw) != f["sha256"]:
                raise ValueError("base member digest mismatch")
        fixed = {}
        for rel in FIXED:
            if not 0 < archive.getinfo(prefix + rel).file_size <= FILE_LIMIT:
                raise ValueError("invalid fixed base file")
            fixed[rel] = sha(archive.read(prefix + rel))
    return manifest, catalog["serial"], fixed


def delta_bytes(base, target):
    old = {f["path"]: f["sha256"] for f in base["files"]}
    # Actual client downloads per changed/missing target path, not unique blobs.
    return sum(f["compressed_size"] for f in target["files"] if old.get(f["path"]) != f["sha256"])


def refresh_base(delta, zip_size, compatibility_or_security=False):
    if zip_size <= 0 or delta < 0:
        raise ValueError("invalid refresh measurement")
    return compatibility_or_security or 2 * delta > zip_size  # strictly above 50%


def build_base(package, output, version, serial, sign, verify, *, previous_zip=None, compatibility_or_security=False, previous_catalog=None):
    """Prepare immutable local V2 artifacts, and only refresh base ZIP if justified.

    When previous_catalog is supplied the installed state embeds the exact
    rolling catalog envelope, not a different snapshot with the same serial.
    Output directory must already exist and be dedicated to this offline staging.
    """
    version_slug = slug(version)
    if type(serial) is not int or not 0 < serial < 2**64:
        raise ValueError("invalid catalog serial")
    source = Path(package).absolute()
    root = Path(output).absolute()
    safe_entry(root, True)
    source_resolved, root_resolved = source.resolve(strict=True), root.resolve(strict=True)
    if (source_resolved == root_resolved or source_resolved in root_resolved.parents
            or root_resolved in source_resolved.parents):
        raise ValueError("output must be separate from the staged package")
    data = package_files(source)
    v2 = root / "v2"
    if v2.exists():
        safe_entry(v2, True)
        if (v2 / "blobs").exists():
            safe_entry(v2 / "blobs", True)
    manifest, payload, envelope, blobs = prepare_version(data, version, sign, verify, v2 / "blobs")
    catalog = rolling_catalog(version, payload, serial, sign, verify, previous_catalog)
    needed = True
    delta = None
    if previous_zip is not None:
        p = Path(previous_zip)
        if safe_entry(p).st_size > TOTAL_LIMIT + 4 * META_LIMIT:
            raise ValueError("oversize previous base")
        previous = p.read_bytes()
        base, base_serial, fixed = verify_base(previous, verify)
        if serial < base_serial or (serial == base_serial and manifest != base):
            raise ValueError("catalog serial must advance")
        if any(sha(data[rel]) != fixed[rel] for rel in FIXED) and not compatibility_or_security:
            raise ValueError("fixed helper/license changed: explicit compatibility/security refresh required")
        delta = delta_bytes(base, manifest)
        needed = refresh_base(delta, len(previous), compatibility_or_security)
    make_dir(v2)
    make_dir(v2 / "blobs")
    make_dir(v2 / "manifests")
    new_blobs = sum(immutable(v2 / "blobs" / (digest + ".gz"), gz) for digest, gz in sorted(blobs.items()))
    immutable(v2 / "manifests" / (version_slug + ".json"), envelope)
    if not needed:
        return {"base_zip": None, "delta_bytes": delta, "new_blobs": new_blobs,
                "catalog": catalog, "manifest": manifest}
    state = encode({"catalog": catalog.decode("ascii"), "manifest": envelope.decode("ascii"), "pin": ""})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for rel, raw in sorted({**data, STATE: state}.items()):
            info = zipfile.ZipInfo("PTTStar-" + version_slug + "/" + rel)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, raw, compresslevel=6)
    package_bytes = out.getvalue()
    checked, _, fixed = verify_base(package_bytes, verify)
    if checked != manifest or any(fixed[rel] != sha(data[rel]) for rel in FIXED):
        raise ValueError("assembled base differs from signed/source data")
    path = root / ("PTTStar-" + version_slug + ".zip")
    immutable(path, package_bytes)
    return {"base_zip": path, "delta_bytes": delta, "new_blobs": new_blobs,
            "catalog": catalog, "manifest": manifest}
