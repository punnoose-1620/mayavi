"""Download the USB committee GGUFs (MODELS_DIR) and write models.json on the stick.

Q4_K_M only (~40GB). Leaves room on a 64GB stick for later image weights.
Do not download whole repos.

Usage (from the repo root):
  .\\.venv\\Scripts\\python.exe src\\downloader-scripts\\download_models_usb.py --path E:\\ --login

Gated: Llama 3.1 8B and Gemma 2 9B. Accept those licenses, then --login.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from huggingface_hub import hf_hub_download, login

USB_ROLES = json.loads((Path(__file__).resolve().parents[2] / "models.json").read_text(encoding="utf-8"))["roles"]


def download_slots() -> list[dict[str, str]]:
    """Fetch unique primary GGUFs; optional backups stay on the SSD."""
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for role, spec in USB_ROLES.items():
        slot = spec["primary"]
        name = slot["filename"]
        if name in seen:
            continue
        seen.add(name)
        items.append({"role": role, "filename": name, "repo_id": slot["repo_id"], "revision": slot["revision"]})
    return items


def write_usb_manifest(dest: Path) -> Path:
    """Write MODELS_DIR/models.json with on-disk sizes. Safe to rerun."""
    dest = dest.resolve()
    roles: dict[str, dict] = {}
    for name, spec in USB_ROLES.items():
        entry = {"use": list(spec["use"]), "license": spec.get("license") or ""}
        for key in ("primary", "backup"):
            slot = dict(spec[key])
            path = dest / slot["filename"]
            if not slot.get("bytes") and path.is_file():
                slot["bytes"] = path.stat().st_size
            entry[key] = slot
        roles[name] = entry
    target = dest / "models.json"
    target.write_text(json.dumps({"format_version": 2, "roles": roles}, indent=2) + "\n", encoding="utf-8")
    return target


def download_all(dest: Path, do_login: bool) -> int:
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    if do_login:
        login()
    failed = 0
    for item in download_slots():
        print(f"[{item['role']}] {item['repo_id']} / {item['filename']}")
        try:
            path = hf_hub_download(
                repo_id=item["repo_id"],
                filename=item["filename"],
                revision=item["revision"],
                local_dir=str(dest),
            )
            final = dest / item["filename"]
            src = Path(path)
            if src.is_file() and src.resolve() != final.resolve():
                shutil.copy2(src, final)
            print(f"  -> {final}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL: {exc}", file=sys.stderr)
            print("  Gated? Accept the license on the repo page, then rerun with --login.")
    manifest = write_usb_manifest(dest)
    print(f"wrote {manifest}")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Download USB/committee GGUFs from Hugging Face.")
    parser.add_argument("--path", required=True, help="Destination folder on the USB (MODELS_DIR).")
    parser.add_argument("--login", action="store_true", help="Interactive Hugging Face login (token).")
    args = parser.parse_args()
    return download_all(Path(args.path), args.login)


if __name__ == "__main__":
    sys.exit(main())
