"""Prepare checksum-approved signed-route source assets, without private keys or I/O to R2."""
import argparse
import gzip
import io
import re
import stat
import zipfile
import zlib
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

if __package__:
    from . import v2_base as v2
    from .platform_artifacts import WEBSITE_FILES
else:
    import v2_base as v2
    from platform_artifacts import WEBSITE_FILES

META = "v2-release.json"
PAYLOAD = "PTTStar-v2-payload.zip"
PRIOR = "v2-prior-version.txt"
SUMS = "SHA256SUMS.txt"


def is_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def verifier(public_key):
    if not is_sha(public_key):
        raise ValueError("invalid trusted Ed25519 public key")
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    def verify(data, signature):
        try:
            key.verify(signature, data)
            return True
        except InvalidSignature:
            return False
    return verify


def inventory(data):
    return [{"path": p, "size": len(raw), "sha256": v2.sha(raw)} for p, raw in sorted(data.items())]


def validate_inventory(records):
    if not isinstance(records, list) or len(records) != len(v2.MANAGED | v2.FIXED):
        raise ValueError("invalid exact target inventory")
    by_path = {}
    for item in records:
        if (not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}
                or item["path"] not in v2.MANAGED | v2.FIXED or item["path"] in by_path
                or type(item["size"]) is not int or not 0 < item["size"] <= v2.FILE_LIMIT or not is_sha(item["sha256"])):
            raise ValueError("invalid target file record")
        by_path[item["path"]] = item
    if sum(item["size"] for item in records) > v2.TOTAL_LIMIT:
        raise ValueError("oversize target inventory")
    return by_path


def validate_metadata(meta, tag, commit, public_key, floor):
    fields = {"schema_version","tag","source_commit","version","public_key","minimum_version",
              "mode","previous_base","prior_catalog_sha256","inventory","blobs","website","notes"}
    if (not isinstance(meta, dict) or set(meta) != fields or type(meta["schema_version"]) is not int
            or meta["schema_version"] != 1 or meta["tag"] != tag or meta["source_commit"] != commit
            or not re.fullmatch(r"[0-9a-f]{40}",commit) or tag != "v"+v2.slug(meta["version"])
            or not is_sha(public_key) or meta["public_key"] != public_key or meta["minimum_version"] != floor
            or v2.version_order(meta["version"]) < v2.version_order(floor) or type(meta["website"]) is not bool):
        raise ValueError("approved build identity/key/floor mismatch")
    records = validate_inventory(meta["inventory"])
    if (not isinstance(meta["notes"],list) or len(meta["notes"])>100
            or any(not isinstance(note,str) or not note.strip() or len(note)>500
                   or any(ord(c)<32 for c in note) for note in meta["notes"])):
        raise ValueError("invalid approved release notes")
    mode = meta["mode"]
    if mode == "bridge":
        if meta["version"] != floor or meta["previous_base"] is not None or meta["prior_catalog_sha256"] is not None:
            raise ValueError("initial bridge must be exact minimum compatible version")
    elif mode in ("delta", "compatibility-refresh"):
        base = meta["previous_base"]
        if (not isinstance(base, dict) or set(base) != {"filename","sha256"} or not is_sha(base["sha256"])
                or not isinstance(base["filename"], str) or not re.fullmatch(r"PTTStar-[0-9]+\.[0-9]+\.[0-9]+(?:-(?:beta|rc)\.[0-9]+)?\.zip",base["filename"])
                or not is_sha(meta["prior_catalog_sha256"])):
            raise ValueError("exact previous signed catalog and base required")
    else:
        raise ValueError("invalid signed release mode")
    blobs = meta["blobs"]
    target_hashes = {records[p]["sha256"] for p in v2.MANAGED}
    if (not isinstance(blobs,list) or any(not is_sha(b) for b in blobs) or len(set(blobs)) != len(blobs)
            or not set(blobs) <= target_hashes or (mode != "delta" and blobs)):
        raise ValueError("invalid source blob inventory")
    return records


def expected_assets(meta):
    assets = {META, PAYLOAD}
    if meta["mode"] == "bridge": assets.add(PRIOR)
    if meta["website"]: assets.update(WEBSITE_FILES)
    return assets


def trusted_manifest(envelope, catalog_entries, verify):
    payload = v2.verified(envelope, verify)
    m = v2.strict_json(payload)
    if (not isinstance(m,dict) or set(m)!={"schema_version","platform","version","files"}
            or type(m["schema_version"]) is not int or m["schema_version"]!=1 or m["platform"]!="windows-x64"
            or m["version"] not in catalog_entries or catalog_entries[m["version"]]["manifest_sha256"]!=v2.sha(payload)
            or not isinstance(m["files"],list) or len(m["files"])!=len(v2.MANAGED)):
        raise ValueError("prior manifest is not in trusted catalog")
    paths = set()
    for item in m["files"]:
        if (not isinstance(item,dict) or set(item)!={"path","size","sha256","compression","compressed_size"}
                or item["path"] not in v2.MANAGED or item["path"] in paths or not is_sha(item["sha256"])
                or type(item["size"]) is not int or not 0<item["size"]<=v2.FILE_LIMIT
                or item["compression"]!="gzip" or type(item["compressed_size"]) is not int
                or not 20<=item["compressed_size"]<=v2.FILE_LIMIT):
            raise ValueError("invalid trusted prior manifest file")
        paths.add(item["path"])
    return m


def unzip_blob(gz, record):
    decoder = zlib.decompressobj(31)
    if not 20 <= len(gz) <= v2.FILE_LIMIT:
        raise ValueError("compressed blob out of bounds")
    raw = decoder.decompress(gz, record["size"]+1)
    if (len(raw)!=record["size"] or v2.sha(raw)!=record["sha256"] or not decoder.eof
            or decoder.unused_data or decoder.unconsumed_tail):
        raise ValueError("source gzip identity mismatch")
    return raw


def zip_contents(data, expected):
    """Read only exact expected regular entries with per-entry/aggregate bounds."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        if (len(infos)!=len(expected) or {i.filename for i in infos} != set(expected)
                or any(i.is_dir() or stat.S_IFMT(i.external_attr>>16) not in (0,stat.S_IFREG)
                       or not 0<i.file_size<=v2.FILE_LIMIT for i in infos)
                or sum(i.file_size for i in infos)>v2.TOTAL_LIMIT):
            raise ValueError("unexpected source payload ZIP inventory")
        return {i.filename:archive.read(i) for i in infos}


def bounded_file(path, limit):
    path=Path(path)
    if v2.safe_entry(path).st_size>limit: raise ValueError("oversize input: "+path.name)
    return path.read_bytes()


def stage_release(package, output, *, tag, version, source_commit, public_key, minimum_version,
                  mode, previous_base=None, previous_catalog=None, previous_manifests=(),
                  prior_v1=None, website_dir=None, notes=()):
    """Create minimal local assets. Routine delta: only unseen compressed blobs."""
    data=v2.package_files(package)
    dest=Path(output).absolute()
    if dest.exists() or Path(package).resolve() in dest.resolve().parents:
        raise ValueError("output must be fresh and separate from package")
    verify=verifier(public_key)
    known=set()
    prior_sha=None
    if previous_catalog is not None:
        cat_raw=bounded_file(previous_catalog,v2.META_LIMIT)
        cat,entries=v2.read_catalog(cat_raw,verify)
        prior_sha=v2.sha(cat_raw)
        seen=set()
        for path in previous_manifests:
            m=trusted_manifest(bounded_file(path,v2.META_LIMIT),entries,verify)
            seen.add(m["version"])
            known.update(item["sha256"] for item in m["files"])
        if cat["latest"] not in seen: raise ValueError("current signed manifest required")
        if v2.version_order(version)<=v2.version_order(cat["latest"]): raise ValueError("release must advance latest")
    blobs={}
    if mode=="delta":
        for rel in sorted(v2.MANAGED):
            raw=data[rel]; digest=v2.sha(raw)
            if digest not in known and digest not in blobs:
                gz=gzip.compress(raw,compresslevel=6,mtime=0)
                if len(gz)>v2.FILE_LIMIT: raise ValueError("compressed source file too large")
                blobs[digest]=gz
    meta={"schema_version":1,"tag":tag,"source_commit":source_commit,"version":version,
          "public_key":public_key,"minimum_version":minimum_version,"mode":mode,
          "previous_base":previous_base,"prior_catalog_sha256":prior_sha,
          "inventory":inventory(data),"blobs":sorted(blobs),"website":website_dir is not None,"notes":list(notes)}
    validate_metadata(meta,tag,source_commit,public_key,minimum_version)
    if (prior_v1 is not None)!=(mode=="bridge"): raise ValueError("bridge requires prior V1 manifest only")
    out=io.BytesIO()
    with zipfile.ZipFile(out,"w") as archive:
        files={digest+".gz":gz for digest,gz in blobs.items()} if mode=="delta" else {
            "PTTStar-"+v2.slug(version)+"/"+rel:raw for rel,raw in data.items()}
        for rel,raw in sorted(files.items()):
            info=zipfile.ZipInfo(rel); info.compress_type=zipfile.ZIP_STORED if mode=="delta" else zipfile.ZIP_DEFLATED
            archive.writestr(info,raw,compresslevel=6)
    assets={META:v2.encode(meta),PAYLOAD:out.getvalue()}
    if prior_v1 is not None: assets[PRIOR]=bounded_file(prior_v1,v2.META_LIMIT)
    if website_dir is not None:
        for name in WEBSITE_FILES: assets[name]=bounded_file(Path(website_dir)/name,v2.FILE_LIMIT)
    dest.mkdir()
    for name,raw in assets.items(): (dest/name).write_bytes(raw)
    sums="".join(v2.sha(raw)+"  "+name+"\n" for name,raw in sorted(assets.items())).encode()
    (dest/SUMS).write_bytes(sums)
    return {"approved_sums_sha256":v2.sha(sums),"payload_bytes":len(assets[PAYLOAD]),"new_blobs":len(blobs)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("package","output","tag","version","source-commit","public-key","minimum-version","mode"):
        p.add_argument("--"+name,required=True)
    p.add_argument("--base-filename");p.add_argument("--base-sha256")
    p.add_argument("--previous-catalog",type=Path);p.add_argument("--previous-manifest",action="append",type=Path,default=[])
    p.add_argument("--prior-v1",type=Path);p.add_argument("--website-dir",type=Path);p.add_argument("--notes-file",type=Path)
    a=p.parse_args()
    base={"filename":a.base_filename,"sha256":a.base_sha256} if a.base_filename or a.base_sha256 else None
    result=stage_release(a.package,a.output,tag=a.tag,version=a.version,source_commit=a.source_commit,
        public_key=a.public_key,minimum_version=a.minimum_version,mode=a.mode,previous_base=base,
        previous_catalog=a.previous_catalog,previous_manifests=a.previous_manifest,
        prior_v1=a.prior_v1,website_dir=a.website_dir,
        notes=bounded_file(a.notes_file,v2.META_LIMIT).decode("utf-8-sig").splitlines() if a.notes_file else ())
    print(v2.encode(result).decode())


if __name__=="__main__": main()
