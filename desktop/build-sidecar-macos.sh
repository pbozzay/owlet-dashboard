#!/usr/bin/env bash
# Run from the repository root using a native macOS Python environment.
set -euo pipefail
[[ "$(uname -s)" == Darwin ]] || { echo "Run on macOS" >&2; exit 1; }
case "$(uname -m)" in
  arm64) target=aarch64-apple-darwin ;;
  x86_64) target=x86_64-apple-darwin ;;
  *) echo "Unsupported macOS architecture" >&2; exit 1 ;;
esac
python -m PyInstaller --onefile --name owlet-server \
  --distpath desktop/dist --workpath desktop/build --specpath desktop \
  --paths . --collect-submodules uvicorn --collect-submodules app \
  --collect-data tzdata --add-data "app/static:app/static" \
  --hidden-import aiosqlite --noconfirm desktop/server_entry.py
mkdir -p desktop/src-tauri/binaries
install -m 755 desktop/dist/owlet-server "desktop/src-tauri/binaries/owlet-server-$target"
