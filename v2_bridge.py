"""Offline one-time V1 bridge staging; never contacts or publishes to R2."""
from pathlib import Path

if __package__:
    from . import v2_base
    from .platform_artifacts import WINDOWS_QT_RETIRED_FILES
else:
    import v2_base
    from platform_artifacts import WINDOWS_QT_RETIRED_FILES


version_order = v2_base.version_order


def build_bridge(package, output, version, previous_version_txt, *, notes=(), parse_manifest=None):
    """Freeze exact V1 raw bridge bytes and legacy manifest in a separate directory.

    The input is the complete base package before the signed state is
    embedded into its ZIP. For V1, leaving that state out is critical: the
    new executable must first run legacy COMMITTED transaction cleanup.
    """
    if parse_manifest is None:
        from publish_pttstar import parse_version_txt as parse_manifest
    source, root = Path(package).absolute(), Path(output).absolute()
    v2_base.safe_entry(root, True)
    a, b = source.resolve(strict=True), root.resolve(strict=True)
    if a == b or a in b.parents or b in a.parents:
        raise ValueError("bridge output must be separate from staged package")
    prior_version, prior_entries = parse_manifest(previous_version_txt, previous_manifest=True)
    if version_order(version) <= version_order(prior_version):
        raise ValueError("bridge must be newer than previous V1 version")
    previous = {e["path"].casefold(): e for e in prior_entries}
    data = v2_base.package_files(source)
    if previous.get("pttstar.exe", {}).get("sha256") == v2_base.sha(data["PTTStar.exe"]):
        raise ValueError("bridge executable must change")
    lines = [version, "#MANDATORY 0"]
    for note in notes:
        if not isinstance(note, str) or not note.strip() or any(ord(c)<32 for c in note):
            raise ValueError("invalid bridge note")
        lines.append("#NOTE " + note)
    # Keep the existing file-specific version labels for unchanged bytes.
    # Write the EXE last to reduce the old updater's loader gap if interrupted.
    for rel, raw in sorted(data.items(), key=lambda pair: (pair[0]=="PTTStar.exe", pair[0])):
        digest = v2_base.sha(raw)
        old = previous.get(rel.casefold())
        file_version = version
        if old and old["version"] != "DELETED":
            if version_order(old["version"]) > version_order(prior_version):
                raise ValueError("previous V1 entry newer than prior release")
            if old["sha256"] == digest and rel not in v2_base.FIXED and rel != "PTTStar.exe":
                file_version = old["version"]
        win = rel.replace("/", "\\")
        lines.extend(("#SHA256 " + win + " " + digest, win + " " + file_version))
    for rel in sorted(WINDOWS_QT_RETIRED_FILES & previous.keys()):
        lines.append(rel + " DELETED")
    body = ("\n".join(lines) + "\n").encode("utf-8")
    # A different later bridge must never overwrite the frozen raw route.
    manifest = root / "version.txt"
    if manifest.exists():
        v2_base.safe_entry(manifest)
        if manifest.read_bytes() != body:
            raise ValueError("frozen V1 bridge manifest conflict")
    raw_dir = root / "raw"
    v2_base.make_dir(raw_dir)
    for rel, raw in sorted(data.items()):
        path = raw_dir / rel
        if path.parent != raw_dir:
            v2_base.make_dir(path.parent)
        v2_base.immutable(path, raw)
    if v2_base.package_files(raw_dir) != data:
        raise ValueError("bridge raw stage mismatch")
    v2_base.immutable(manifest, body)
    parsed_version, parsed_entries = parse_manifest(manifest, bridge=True)
    active = {e["path"]: e["sha256"] for e in parsed_entries if e["version"] != "DELETED"}
    if parsed_version != version or active != {rel: v2_base.sha(raw) for rel, raw in data.items()}:
        raise ValueError("bridge legacy manifest does not match exact staged bytes")
    return manifest, raw_dir
