#!/usr/bin/env python3
"""Build public runtime artifacts only: never copy credentials, audio or host state."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "integrations/reachy-app"
OUT = ROOT / "dist/kiohermes"


def main() -> None:
    """Build distributable artifacts and checksums from this exact Git revision."""
    info = tomllib.loads((PROJECT / "pyproject.toml").read_text())["project"]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    epoch = subprocess.check_output(["git", "log", "-1", "--format=%ct"], cwd=ROOT, text=True).strip()
    OUT.mkdir(parents=True, exist_ok=True)
    environment = {**os.environ, "SOURCE_DATE_EPOCH": epoch}
    subprocess.run(
        [sys.executable, "-I", "-m", "build", "--wheel", "--sdist", str(PROJECT), "--outdir", str(OUT)],
        check=True,
        env=environment,
    )
    lock = PROJECT / "requirements-macos-arm64-py312.lock"
    shutil.copy2(lock, OUT / lock.name)
    (OUT / "BUILD-INFO.json").write_text(
        json.dumps(
            {
                "package": info["name"],
                "version": info["version"],
                "commit": commit,
                "source_date_epoch": int(epoch),
                "audio_hardware_tests_performed": False,
            },
            indent=2,
        )
        + "\n"
    )
    files = sorted(p for p in OUT.iterdir() if p.is_file() and p.name != "SHA256SUMS")
    (OUT / "SHA256SUMS").write_text(
        "".join(hashlib.sha256(p.read_bytes()).hexdigest() + "  " + p.name + "\n" for p in files)
    )
    print(
        json.dumps(
            {
                "artifacts": [p.name for p in files],
                "checksums": "SHA256SUMS",
                "version": info["version"],
                "commit": commit,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
