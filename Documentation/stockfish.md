# Stockfish engine

Stockfish executables are downloaded or installed locally and are intentionally excluded from Git because platform builds are large. The application looks in `engines/stockfish/` for the executable matching the host operating system.

## Windows

From the repository root, use the downloader:

```powershell
.\.venv\Scripts\python.exe tools\fetch_stockfish.py windows
```

The script downloads the Windows build, installs it under `engines/stockfish/`, and saves the adjacent `Copying.txt` license notice.

## Raspberry Pi OS 64-bit

Install or obtain a Linux ARM64 Stockfish build and place the executable at `engines/stockfish/stockfish`. Keep its `Copying.txt` license notice beside it. Do not copy the Windows `.exe` to the Pi.

The current `tools/fetch_stockfish.py` implementation invokes `curl.exe`, so it is intended for Windows and its `pi` target does not work on a standard Raspberry Pi OS installation.

Stockfish is licensed under GPLv3. The exact notice distributed with each downloaded engine is authoritative; retain it with the engine and see [the GPL text](../engines/stockfish/windows-x86_64/Copying.txt) when that bundled file is present in your checkout.
