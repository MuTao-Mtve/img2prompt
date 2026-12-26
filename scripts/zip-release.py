#!/usr/bin/env python3
"""Zip a staged portable directory with UTF-8 file names (stdlib only)."""
import pathlib
import sys
import time
import zipfile


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: zip-release.py <stage_dir> <output_zip> <arc_root>")
        return 2
    source = pathlib.Path(sys.argv[1]).resolve()
    output = pathlib.Path(sys.argv[2]).resolve()
    arc_root = sys.argv[3].strip("/\\")
    if not source.is_dir():
        print("stage dir not found: %s" % source)
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    files = sorted(p for p in source.rglob("*") if p.is_file())
    total_bytes = sum(p.stat().st_size for p in files)
    started = time.time()
    print("zipping %d files (%.0f MB) ..." % (len(files), total_bytes / 1024 / 1024), flush=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
        for i, p in enumerate(files, 1):
            rel = p.relative_to(source).as_posix()
            zf.write(p, arc_root + "/" + rel)
            if i % 2000 == 0 or i == len(files):
                print("  %d/%d (%.0fs)" % (i, len(files), time.time() - started), flush=True)
    print("zip written: %s (%.1f MB, %.1fs)" % (output, output.stat().st_size / 1024 / 1024, time.time() - started), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
