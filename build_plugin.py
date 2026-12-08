from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_PKG = ROOT / "kolvum.probe-1.0.0.lumina-workshop"


def build_package() -> None:
    files = [
        "manifest.json",
        "LICENSE",
        "README.md",
        "assets/icon.png",
        "ui/index.html",
        "backend/main.py",
        "backend/pylock.toml",
        "backend/lumina_workshop_backend/__init__.py",
        "backend/lumina_workshop_backend/_backend.py",
        "backend/lumina_workshop_backend/_channel.py",
        "backend/lumina_workshop_backend/testing.py",
        "backend/lumina_workshop_backend/LICENSE.txt",
    ]
    for rel in files:
        p = ROOT / rel
        if not p.is_file():
            raise SystemExit(f"Missing required plugin file: {p}")

    with zipfile.ZipFile(OUT_PKG, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in files:
            zf.write(ROOT / rel, rel)
    print(f"Built {OUT_PKG} ({OUT_PKG.stat().st_size} bytes)")


def main() -> None:
    argparse.ArgumentParser(
        description="Package the Kolvum Probe Lumina Workshop module. ui/index.html is a build output "
        "(source: lumina-plugin/ in the kolvum repository)."
    ).parse_args()
    build_package()


if __name__ == "__main__":
    main()
