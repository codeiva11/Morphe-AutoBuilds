#!/usr/bin/env python3
"""Publish or recreate the rolling GitHub 'latest' release cleanly.

Why recreate the 'latest' release?
----------------------------------
Uploading assets in place (``gh release upload --clobber`` + ``gh release edit``)
updates each uploaded APK's ``updated_at`` and the release title, but GitHub
keeps the release's original ``published_at`` timestamp immutable. As a result,
the repository sidebar and ``/releases`` page keep displaying the date the
``latest`` release was *first* created (e.g. months ago) instead of the current
build date.

Recreating the release fixes ``published_at`` immediately, **while preserving
all unchanged (carried-over) APKs and their ``.sha256`` sidecars**:
1. Inspect existing release assets via ``gh release view``.
2. Compute which existing APKs are superseded vs carried over using
   ``cleanup_old_apks.plan_cleanup`` (shared identity + regression guard logic).
3. Download and byte-size-verify all carried-over assets BEFORE modifying the
   live release. If staging any carried-over asset fails, refuse to delete
   ``latest`` and fall back safely to an in-place ``--clobber`` upload.
4. Combine carried-over and newly built assets, write release notes matching
   the final asset list, delete + recreate ``latest`` with ``--latest``, and
   verify every asset landed with the expected byte size.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cleanup_old_apks  # noqa: E402


AUTO_NOTES_FOOTER = """---

## ⚙️ Build Information
- **Auto-checked every 30 minutes for upstream/patch updates**
- **Multiple architecture support** (arm64-v8a, armeabi-v7a, universal)
- **Latest Morphe patches**
- **Updated automatically**

## 📊 Architecture Guide
- **arm64-v8a**: Modern ARM devices (2014+)
- **armeabi-v7a**: Older ARM devices
- **universal**: All ARM devices (larger file)

## ⚠️ Disclaimer
These APKs are built automatically. Use at your own risk.

## 🔄 Update Schedule
- Automatic update checks every 30 minutes
- Manual updates available via workflow dispatch
- Recreates `latest` with carried-over + rebuilt assets so release timestamps stay current
"""


def fetch_existing_assets(release: str) -> Tuple[bool, List[dict]]:
    """Return ``(exists, assets)`` for ``release`` via ``gh release view``."""
    view = subprocess.run(
        ["gh", "release", "view", release, "--json", "assets"],
        capture_output=True, text=True,
    )
    if view.returncode != 0:
        err = (view.stderr or view.stdout or "").lower()
        if "release not found" in err or "not found" in err:
            return False, []
        raise RuntimeError(f"failed to inspect release '{release}': {(view.stderr or view.stdout).strip()}")
    payload = json.loads(view.stdout or "{}")
    assets = payload.get("assets", []) or []
    return True, [a for a in assets if isinstance(a, dict) and a.get("name")]


def collect_local_assets(assets_dir: Path, extra_files: Sequence[Path] = ()) -> Dict[str, Path]:
    """Collect local `.apk`, `.apk.sha256`, and `manifest.json` assets to publish."""
    collected: Dict[str, Path] = {}
    if assets_dir.exists():
        for pattern in ("*.apk", "*.apk.sha256"):
            for path in sorted(assets_dir.glob(pattern)):
                if path.is_file():
                    collected[path.name] = path
        manifest = assets_dir / "manifest.json"
        if manifest.is_file():
            collected["manifest.json"] = manifest
    for extra in extra_files:
        if extra.is_file():
            collected[extra.name] = extra
    return collected


def compute_release_plan(
    existing_assets: List[dict],
    local_assets: Dict[str, Path],
    multi_apps: Optional[set] = None,
) -> Tuple[Dict[str, Path], List[dict], List[str]]:
    """Compute final local assets, carried-over existing assets, and regression drops.

    Reuses ``cleanup_old_apks.plan_cleanup`` so version-regression blocking and
    cross-arch fallback superseding match ``cleanup_old_apks.py`` identically.

    Returns ``(kept_local_assets, carry_over_assets, dropped_local_apks)``.
    """
    local_apks = {name: p for name, p in local_assets.items() if name.endswith(".apk")}
    kept_local = dict(local_assets)
    dropped_local: List[str] = []

    if not existing_assets:
        return kept_local, [], dropped_local

    existing_apks = [a for a in existing_assets if str(a.get("name", "")).endswith(".apk")]
    to_delete, delete_keep = cleanup_old_apks.plan_cleanup(
        existing_apks, set(local_apks.keys()), multi_apps=multi_apps
    )

    # Self-healing guard: if a newly built APK is strictly older than an
    # existing released APK for the same identity, drop the regressive build
    # and preserve the newer released APK instead.
    if delete_keep:
        dropped_set = set(delete_keep)
        for apk_name in sorted(dropped_set):
            dropped_local.append(apk_name)
            kept_local.pop(apk_name, None)
            kept_local.pop(f"{apk_name}.sha256", None)
        local_apks = {n: p for n, p in kept_local.items() if n.endswith(".apk")}
        to_delete, _ = cleanup_old_apks.plan_cleanup(
            existing_apks, set(local_apks.keys()), multi_apps=multi_apps
        )

    superseded_apks = {str(a.get("name", "")) for a in to_delete}
    kept_existing_apks = set()
    carry_over: List[dict] = []

    for asset in existing_assets:
        name = str(asset.get("name", ""))
        if not name or name in kept_local:
            continue
        if name.endswith(".apk"):
            if name in superseded_apks:
                continue
            kept_existing_apks.add(name)
            carry_over.append(asset)

    for asset in existing_assets:
        name = str(asset.get("name", ""))
        if not name or name in kept_local:
            continue
        if name.endswith(".sha256"):
            base_apk = name[: -len(".sha256")]
            if base_apk in kept_existing_apks:
                carry_over.append(asset)
        elif name == "manifest.json":
            # Keep existing manifest.json only when caller didn't supply one
            # (e.g. refresh-only release recreation).
            carry_over.append(asset)
        elif not name.endswith(".apk"):
            carry_over.append(asset)

    return kept_local, carry_over, dropped_local


def download_and_verify_carryover(
    release: str, carry_over: List[dict], staging_dir: Path
) -> Tuple[bool, Dict[str, Path], str]:
    """Download every carried-over asset to ``staging_dir`` and verify byte sizes."""
    if not carry_over:
        return True, {}, ""

    staging_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["gh", "release", "download", release, "--dir", str(staging_dir), "--clobber"]
    for asset in carry_over:
        cmd.extend(["-p", str(asset["name"])])

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        # Retry individually in case transient download failure hit one file
        for asset in carry_over:
            name = str(asset["name"])
            target = staging_dir / name
            expected_size = int(asset.get("size") or 0)
            if target.is_file() and (expected_size <= 0 or target.stat().st_size == expected_size):
                continue
            retry = subprocess.run(
                ["gh", "release", "download", release, "--dir", str(staging_dir), "--clobber", "-p", name],
                capture_output=True, text=True,
            )
            if retry.returncode != 0:
                return False, {}, f"failed to download '{name}': {(retry.stderr or retry.stdout).strip()}"

    staged: Dict[str, Path] = {}
    for asset in carry_over:
        name = str(asset["name"])
        path = staging_dir / name
        if not path.is_file():
            return False, {}, f"missing downloaded asset '{name}'"
        actual_size = path.stat().st_size
        if actual_size <= 0:
            return False, {}, f"downloaded asset '{name}' is empty (0 bytes)"
        expected_size = int(asset.get("size") or 0)
        if expected_size > 0 and actual_size != expected_size:
            return False, {}, f"size mismatch for '{name}': got {actual_size}, expected {expected_size}"
        staged[name] = path

    return True, staged, ""


def build_release_notes(
    asset_names: Sequence[str],
    header: str = "# Morphe APKs - Auto Built",
    footer: str = AUTO_NOTES_FOOTER,
) -> str:
    """Format markdown release notes listing all sorted release asset names."""
    lines = [header.rstrip(), "", "## 📱 Available Apps", ""]
    for name in sorted(set(asset_names)):
        lines.append(f"- {name}")
    if footer:
        lines.extend(["", footer.strip()])
    return "\n".join(lines) + "\n"


def _delete_release_and_tag(release: str) -> None:
    proc = subprocess.run(
        ["gh", "release", "delete", release, "--yes", "--cleanup-tag"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        exists, _ = fetch_existing_assets(release)
        if exists:
            raise RuntimeError(
                f"failed to delete existing release '{release}': {(proc.stderr or proc.stdout).strip()}"
            )


def _verify_and_repair_uploads(release: str, expected_files: Dict[str, Path]) -> None:
    """Verify every expected asset exists on ``release`` with exact size; retry missing ones."""
    for attempt in range(3):
        exists, remote_assets = fetch_existing_assets(release)
        if not exists:
            raise RuntimeError(f"release '{release}' missing immediately after create")
        remote_sizes = {str(a["name"]): int(a.get("size") or 0) for a in remote_assets}
        missing_paths = [
            path for name, path in sorted(expected_files.items())
            if remote_sizes.get(name) != path.stat().st_size
        ]
        if not missing_paths:
            return
        if attempt == 2:
            names = [p.name for p in missing_paths]
            raise RuntimeError(f"release assets incomplete after retries: {names}")
        print(f"⚠️ Retrying upload for {len(missing_paths)} incomplete asset(s): {[p.name for p in missing_paths]}")
        subprocess.run(
            ["gh", "release", "upload", release, *[str(p) for p in missing_paths], "--clobber"],
            check=True,
        )
        time.sleep(1)


def _fallback_inplace_update(
    release: str,
    kept_local: Dict[str, Path],
    existing_assets: List[dict],
    title: str,
    notes_file: Path,
    header: str,
    footer: str,
    rebuilt_apks: List[str],
) -> None:
    """Update release in place without deleting existing assets."""
    upload_paths = [str(p) for _, p in sorted(kept_local.items())]
    if upload_paths:
        subprocess.run(["gh", "release", "upload", release, *upload_paths, "--clobber"], check=True)
    if rebuilt_apks:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".txt") as keep_f:
            for apk in rebuilt_apks:
                keep_f.write(f"{apk}\n")
            keep_path = Path(keep_f.name)
        try:
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "cleanup_old_apks.py"),
                 "--release", release, "--keep-file", str(keep_path)],
                check=True,
            )
        finally:
            keep_path.unlink(missing_ok=True)

    _, final_remote = fetch_existing_assets(release)
    notes_text = build_release_notes([a["name"] for a in final_remote], header=header, footer=footer)
    notes_file.write_text(notes_text, encoding="utf-8")
    subprocess.run(
        ["gh", "release", "edit", release, "--title", title, "--notes-file", str(notes_file)],
        check=True,
    )


def publish_release(
    release: str,
    assets_dir: Path,
    title: str,
    target: str = "",
    notes_file: Path = Path("release_notes.md"),
    header: str = "# Morphe APKs - Auto Built",
    footer: str = AUTO_NOTES_FOOTER,
    refresh_only: bool = False,
    inplace_only: bool = False,
    extra_files: Sequence[Path] = (),
) -> int:
    local_assets = collect_local_assets(assets_dir, extra_files=extra_files)
    rebuilt_apks = [n for n in local_assets if n.endswith(".apk")]

    if not rebuilt_apks and not refresh_only:
        print("❌ No APKs found to release", file=sys.stderr)
        return 1

    release_exists, existing_assets = fetch_existing_assets(release)
    kept_local, carry_over, dropped_local = compute_release_plan(existing_assets, local_assets)

    if dropped_local:
        print(f"🛡️ Regression guard dropped older build(s): {dropped_local}")

    rebuilt_apks = [n for n in kept_local if n.endswith(".apk")]

    if release_exists and inplace_only:
        _fallback_inplace_update(
            release, kept_local, existing_assets, title, notes_file, header, footer, rebuilt_apks
        )
        return 0

    if not release_exists:
        if not kept_local:
            print("❌ Release does not exist and no local APKs are available to create it", file=sys.stderr)
            return 1
        notes_file.write_text(build_release_notes(list(kept_local.keys()), header=header, footer=footer), encoding="utf-8")
        cmd = ["gh", "release", "create", release, "--title", title, "--notes-file", str(notes_file), "--latest"]
        if target:
            cmd.extend(["--target", target])
        cmd.extend(str(p) for _, p in sorted(kept_local.items()))
        subprocess.run(cmd, check=True)
        _verify_and_repair_uploads(release, kept_local)
        return 0

    # Release exists and we want a fresh published_at timestamp by cleanly
    # recreating it with all carried-over + newly rebuilt assets verified locally first.
    with tempfile.TemporaryDirectory(prefix="morphe-release-stage-") as tmp:
        stage_dir = Path(tmp)
        ok, staged_carry, reason = download_and_verify_carryover(release, carry_over, stage_dir)
        if not ok:
            if refresh_only and not kept_local:
                print(f"❌ Refusing to recreate '{release}' in refresh-only mode: {reason}", file=sys.stderr)
                return 1
            print(f"::warning::Carry-over staging failed ({reason}); falling back to in-place upload to preserve existing APKs.")
            _fallback_inplace_update(
                release, kept_local, existing_assets, title, notes_file, header, footer, rebuilt_apks
            )
            return 0

        combined: Dict[str, Path] = {}
        combined.update(staged_carry)
        combined.update(kept_local)

        if not any(name.endswith(".apk") for name in combined):
            print("❌ Combined release would contain zero APKs; aborting before delete.", file=sys.stderr)
            return 1

        notes_file.write_text(build_release_notes(list(combined.keys()), header=header, footer=footer), encoding="utf-8")

        print(
            f"🔄 Recreating release '{release}' ({len(kept_local)} rebuilt/updated file(s), "
            f"{len(staged_carry)} carried-over file(s))..."
        )
        _delete_release_and_tag(release)
        # Brief pause so GitHub's git-ref deletion settles before tag re-creation
        time.sleep(2)

        cmd = ["gh", "release", "create", release, "--title", title, "--notes-file", str(notes_file), "--latest"]
        if target:
            cmd.extend(["--target", target])
        cmd.extend(str(p) for _, p in sorted(combined.items()))
        proc = subprocess.run(cmd, text=True)
        if proc.returncode != 0:
            # Release shell may already have been created while some asset uploads failed
            print("⚠️ 'gh release create' returned non-zero; verifying and uploading any missing assets...")
        _verify_and_repair_uploads(release, combined)
        print(f"✅ Release '{release}' recreated cleanly with {len(combined)} verified asset(s).")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish rebuilt and carried-over assets cleanly to GitHub Releases.")
    parser.add_argument("--release", default="latest", help="release tag (default: latest)")
    parser.add_argument("--assets-dir", required=True, help="directory containing rebuilt APKs, .sha256, and manifest.json")
    parser.add_argument("--title", required=True, help="release title")
    parser.add_argument("--target", default="", help="git commit SHA or branch to point the tag at")
    parser.add_argument("--notes-file", default="release_notes.md", help="output markdown path for generated release notes")
    parser.add_argument("--header", default="# Morphe APKs - Auto Built", help="markdown heading for release notes")
    parser.add_argument("--footer-file", default="", help="optional markdown footer file")
    parser.add_argument("--refresh-only", action="store_true", help="allow recreating release with 0 rebuilt APKs")
    parser.add_argument("--inplace-only", action="store_true", help="upload in place instead of recreating release")
    args = parser.parse_args()

    footer = AUTO_NOTES_FOOTER
    if args.footer_file:
        footer = Path(args.footer_file).read_text(encoding="utf-8")

    return publish_release(
        release=args.release,
        assets_dir=Path(args.assets_dir),
        title=args.title,
        target=args.target,
        notes_file=Path(args.notes_file),
        header=args.header,
        footer=footer,
        refresh_only=args.refresh_only,
        inplace_only=args.inplace_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
