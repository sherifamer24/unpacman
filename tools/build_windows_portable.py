"""Build the self-contained Windows x64 ZIP from a clean or local checkout.

Requires Python 3.13, uv and Go on the build machine. The target machine
uses the bundled runtime and locked Windows dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON_VERSION = "3.13.14"
PYTHON_SHA256 = "90b4e5b9898b72d744650524bff92377c367f44bd5fbd09e3148656c080ad907"
PYTHON_URL = (f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
              f"python-{PYTHON_VERSION}-embed-amd64.zip")


def build_launcher(target: Path) -> None:
    env = os.environ | {"GOOS": "windows", "GOARCH": "amd64", "CGO_ENABLED": "0"}
    subprocess.run(["go", "build", "-trimpath", "-ldflags=-s -w -H=windowsgui",
                    "-o", str(target), str(ROOT / "tools" / "unpacman_windows.go")],
                   env=env, cwd=ROOT, check=True)


def package(destination: Path, python_archive: Path | None) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="build-unpacman-") as temp:
        folder = Path(temp)
        app = folder / "unpacman-windows-portable"
        runtime = app / "runtime"
        runtime.mkdir(parents=True)
        if python_archive:
            data = python_archive.read_bytes()
        else:
            with urllib.request.urlopen(PYTHON_URL, timeout=60) as response:
                data = response.read()
        if hashlib.sha256(data).hexdigest() != PYTHON_SHA256:
            raise SystemExit("The embedded Python archive failed its SHA-256 check.")
        embedded = folder / "python.zip"
        embedded.write_bytes(data)
        with zipfile.ZipFile(embedded) as archive:
            archive.extractall(runtime)

        req = folder / "requirements.txt"
        with req.open("wb") as file:
            subprocess.run(["uv", "export", "--locked", "--no-dev", "--no-emit-project",
                            "--format", "requirements-txt"], cwd=ROOT, stdout=file, check=True)
        subprocess.run(["uv", "pip", "install", "--require-hashes", "--only-binary", ":all:",
                        "--python-version", "3.13", "--python-platform", "x86_64-pc-windows-msvc",
                        "--target", str(runtime / "site-packages"), "-r", str(req)],
                       cwd=ROOT, check=True)
        (runtime / "python313._pth").write_text(
            "python313.zip\n.\nsite-packages\n../src\n../deslopify\n", encoding="ascii")

        for name in ("src/atelier", "deslopify/deslopify", "deslopify/harness",
                     "harnesses", "shared", "web"):
            shutil.copytree(ROOT / name, app / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in ("LICENSE", "atelier.toml", "accounts.toml", "pricing.toml"):
            shutil.copyfile(ROOT / name, app / name)
        shutil.copyfile(ROOT / "WINDOWS-PORTABLE.md", app / "READ ME FIRST.md")
        build_launcher(app / "Unpacman.exe")
        # A temporary archive in the output folder keeps an interrupted build
        # from replacing the last successfully built release.
        result = destination / f"{app.name}-x64.zip"
        with tempfile.TemporaryDirectory(dir=destination) as staging:
            zip_path = Path(shutil.make_archive(str(Path(staging) / app.name), "zip",
                                                root_dir=folder, base_dir=app.name))
            zip_path.replace(result)
        print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    parser.add_argument("--python-archive", type=Path, help="use a local copy of the pinned runtime ZIP")
    args = parser.parse_args()
    package(args.out.resolve(), args.python_archive)
