"""Download small backup GGUFs into BACKUP_MODELS_DIR (laptop SSD).

Usage:
  pip install -U huggingface_hub
  python download_models_local.py --path D:\\backup-models
  python download_models_local.py --path D:\\backup-models --login

The default backup set is public.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from huggingface_hub import hf_hub_download, login

MANIFEST = Path(__file__).resolve().parents[2] / "models.json"


def backup_slots():
    seen = set()
    roles = json.loads(MANIFEST.read_text(encoding="utf-8"))["roles"]
    for role, spec in roles.items():
        slot = spec["backup"]
        if slot["filename"] not in seen:
            seen.add(slot["filename"])
            yield role, slot


def download_all(dest: Path, do_login: bool) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    if do_login:
        login()
    failed = 0
    for role, item in backup_slots():
        print(f"[{role}] {item['repo_id']} / {item['filename']}")
        try:
            path = hf_hub_download(
                repo_id=item["repo_id"],
                filename=item["filename"],
                revision=item["revision"],
                local_dir=str(dest),
            )
            print(f"  -> {path}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL: {exc}", file=sys.stderr)
            print("  If this is gated, open the repo in a browser, accept the license, then --login.")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Download small local/backup GGUFs from Hugging Face.")
    parser.add_argument("--path", required=True, help="Destination folder (BACKUP_MODELS_DIR).")
    parser.add_argument("--login", action="store_true", help="Interactive Hugging Face login (token).")
    args = parser.parse_args()
    return download_all(Path(args.path), args.login)


if __name__ == "__main__":
    sys.exit(main())
