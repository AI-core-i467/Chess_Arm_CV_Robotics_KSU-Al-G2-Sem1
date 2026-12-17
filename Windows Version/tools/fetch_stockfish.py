"""Download official Stockfish release assets into the project, by target OS."""

from __future__ import annotations

import argparse
import concurrent.futures
import re
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BASE = "https://netix.dl.sourceforge.net/project/stockfish.mirror/sf_19/"
ASSETS = {
    "windows": ("stockfish-windows-x86-64-universal.zip", 81_431_614),
    "pi": ("stockfish-linux-arm64-universal.tar.gz", None),
}


def remote_size(url: str) -> int:
    result = subprocess.run(["curl.exe", "-fsSLI", "--max-time", "60", url], capture_output=True, text=True, check=True)
    matches = re.findall(r"(?im)^content-length:\s*(\d+)\s*$", result.stdout)
    if not matches:
        raise RuntimeError("Could not read Stockfish asset size from the official mirror.")
    return int(matches[-1])


def download_ranges(url: str, destination: Path, size: int) -> None:
    chunk_size = 8 * 1024 * 1024
    ranges = [(start, min(start + chunk_size, size) - 1) for start in range(0, size, chunk_size)]
    parts_dir = destination.parent / f".{destination.name}.parts"
    parts_dir.mkdir(parents=True, exist_ok=True)

    def fetch(index: int, start: int, end: int) -> Path:
        part = parts_dir / f"{index:03}.part"
        expected = end - start + 1
        if part.exists() and part.stat().st_size == expected:
            return part
        result = subprocess.run(
            ["curl.exe", "-fsSL", "--retry", "5", "--retry-all-errors", "--retry-delay", "1", "--max-time", "600", "--range", f"{start}-{end}", "-o", str(part), url],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(f"Stockfish download chunk {index} failed: {result.stderr.strip()}")
        if part.stat().st_size != expected:
            raise RuntimeError(f"Incomplete download chunk {index}: {part.stat().st_size}/{expected} bytes")
        print(f"Downloaded part {index + 1}/{len(ranges)}", flush=True)
        return part

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fetch, i, start, end) for i, (start, end) in enumerate(ranges)]
        parts = [future.result() for future in futures]
    with destination.open("wb") as output:
        for part in parts:
            with part.open("rb") as source:
                shutil.copyfileobj(source, output, length=1024 * 1024)
    shutil.rmtree(parts_dir)


def install_windows(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zipped:
        binary = next((name for name in zipped.namelist() if name.lower().endswith(".exe") and "stockfish" in name.lower()), None)
        license_file = next((name for name in zipped.namelist() if Path(name).name.lower() in ("copying.txt", "license.txt")), None)
        if not binary:
            raise RuntimeError("No Stockfish Windows executable was found in the official archive.")
        (target / "stockfish.exe").write_bytes(zipped.read(binary))
        if license_file:
            (target / "Copying.txt").write_bytes(zipped.read(license_file))


def install_pi(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        binary = next((
            member for member in members
            if Path(member.name).name.lower() in ("stockfish", "stockfish-linux-arm64-universal") and member.isfile()
        ), None)
        license_file = next((member for member in members if Path(member.name).name.lower() in ("copying.txt", "license.txt") and member.isfile()), None)
        if not binary:
            raise RuntimeError("No Stockfish Linux ARM64 executable was found in the official archive.")
        with tar.extractfile(binary) as source, (target / "stockfish").open("wb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
        (target / "stockfish").chmod(0o755)
        if license_file:
            with tar.extractfile(license_file) as source, (target / "Copying.txt").open("wb") as output:
                shutil.copyfileobj(source, output)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=ASSETS, nargs="+", help="windows for this PC, pi for Raspberry Pi 64-bit")
    args = parser.parse_args()
    for platform_name in args.target:
        name, size = ASSETS[platform_name]
        url = BASE + name
        archive = ROOT / "engines" / "stockfish" / "downloads" / name
        archive.parent.mkdir(parents=True, exist_ok=True)
        if size is None:
            size = archive.stat().st_size if archive.exists() else remote_size(url)
        print(f"Downloading Stockfish 19 {platform_name} ({size / 1024 / 1024:.1f} MiB)", flush=True)
        if archive.exists() and archive.stat().st_size == size:
            print("Using complete archive already in downloads cache", flush=True)
        else:
            download_ranges(url, archive, size)
        destination = ROOT / "engines" / "stockfish" / ("windows-x86_64" if platform_name == "windows" else "linux-arm64")
        if platform_name == "windows":
            install_windows(archive, destination)
        else:
            install_pi(archive, destination)
        archive.unlink()
        print(f"Installed at {destination}", flush=True)


if __name__ == "__main__":
    main()
