#!/usr/bin/env python3
"""Delete superseded (older-version) APK assets from the 'latest' release.

Problem this solves
-------------------
APK filenames embed the app version, e.g.::

    youtube-arm64-v8a-morphe-v2.5.0.apk

When a new version is built and uploaded, the *old* APK
(``youtube-arm64-v8a-morphe-v2.4.0.apk``) was never removed, because the previous
workflow step only deleted assets whose filename matched a *new* APK exactly
(i.e. it could only overwrite identical names). Old versions therefore
accumulated indefinitely.

Strategy
--------
For every newly-built APK, derive its *identity prefix*
``{app}-{arch}-`` (everything before ``-v{version}.apk``) and delete any *other*
APK in the release that shares that prefix but is not in the keep-set. This is
identity-based, so v2.5 correctly supersedes v2.4.

Version-aware safety net (run #130 regression, 2026-12-05)
----------------------------------------------------------
The identity rule alone cannot tell which side is newer: when the builder
fell back to an older mirror version (YouTube 20.26.46) and the release job
uploaded it, the keep-set held the OLDER version and this script deleted the
NEWER released APK (21.30.216) as "superseded". So a non-keep asset is only
deleted when its version is older than (or equal to) the keep-set version for
the same identity. If a non-keep asset is NEWER than the keep-set version,
the keep-set APK itself is the regression — the newer asset is kept and the
just-built older keep-set APK is deleted instead (self-healing). Versions are
compared as numeric tuples (``normalize_version``/``compare_versions``,
mirroring ``src/utils.normalize_version``), never lexicographically, so
7.12.11 correctly beats 7.12.4. Unparseable versions fall back to the old
behaviour (delete the non-keep asset).

Inputs
------
- ``--keep-file``: a newline-delimited file of APK basenames to PRESERVE
  (typically ``release-apks/current_assets.txt``). Anything listed here is never
  deleted.
- ``--release``: release tag to clean (default ``latest``).

The current APK asset names are read via ``gh release view --json assets`` so we
never need to download the heavy APK files.

Safety
------
- Only ``.apk`` assets are ever considered for deletion.
- Anything in the keep-set is always preserved.
- Every deletion is best-effort (logged + non-fatal).
- A ``--dry-run`` flag prints what would be deleted without deleting.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Set

# record_build lives next to this script; it is stdlib-only, so importing it
# is safe from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from record_build import extract_version_from_filename  # noqa: E402

# APK names look like: {app}-{arch}-{name}-v{version}.apk
# We want to keep everything up to the version marker as the "identity".
# The version marker must be restricted to genuine version characters (digits,
# dots, parentheses for build numbers, hyphen, plus) so that the architecture
# tokens "v8a"/"v7a" inside arm64-v8a / armeabi-v7a do NOT match (they have a
# letter right after the digit, e.g. "v8a"). Otherwise the identity prefix would
# be truncated at the arch segment.
# Some apps append a release-channel suffix after the version, e.g.
# "x-new-...-v12.46.1-prod.01.apk" or "x-...-v12.19.1-release.0.apk", or
# Prime Video Android TV "+v16.0.1.422-allAbis" / "+v15.5.0.70-armv7a".
# The channel/build tag is part of the version, not the identity: without this
# group the marker failed to match those names entirely, the identity fell back
# to the whole filename, and superseded versions were never deleted (the release
# kept accumulating old builds while the job still reported SUCCESS).
VERSION_MARKER = re.compile(
    r"-v\d[\d.()\-]*(?:\+(?:v\d[\d.]*(?:-(?:allabis|armv7a|arm64|arm64-v8a|armeabi-v7a))?|[\d.()\-]+))*(?:-(?P<flavor>mod|original))?(?:-(?:prod|release)(?:\.[\d.]+)?)?\.apk$",
    re.IGNORECASE,
)


def gh_release_assets(release: str) -> List[dict]:
    """Return asset dicts (with 'name' + 'id') currently attached to the release.
    Only APK assets are returned.

    Raises RuntimeError if the asset list cannot be retrieved: silently
    returning an empty list would make the caller believe there is nothing to
    clean up, letting superseded APKs accumulate forever.
    """
    try:
        result = subprocess.run(
            ["gh", "release", "view", release, "--json", "assets"],
            capture_output=True, text=True, check=True,
        )
        assets = json.loads(result.stdout or "{}").get("assets", []) or []
        return [a for a in assets if isinstance(a, dict)
                and str(a.get("name", "")).endswith(".apk")]
    except Exception as e:
        raise RuntimeError(f"could not list release assets: {e}")


def identity_prefix(apk_name: str) -> str:
    """Return the identity prefix of an APK filename (everything before the
    version marker, keeping any flavor suffix like -mod/-original).
    E.g. ``youtube-arm64-v8a-morphe-v2.5.0.apk`` -> ``youtube-arm64-v8a-morphe``."""
    m = VERSION_MARKER.search(apk_name)
    if m:
        flavor = f"-{m.group('flavor').lower()}" if m.group('flavor') else ""
        return f"{apk_name[: m.start()].lower()}{flavor}"
    return Path(apk_name).stem.lower()


ARCH_TOKENS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86", "universal")


def archless_identity(apk_name: str) -> str:
    """Identity prefix with the arch token removed.

    ``x-new-universal-piko-patches`` and ``x-new-arm64-v8a-piko-patches``
    both become ``x-new-piko-patches``: the same app/flavor shipped for a
    different arch. Used to recognise that an arch-fallback build
    supersedes the previous arch's asset for single-arch apps.
    """
    ident = identity_prefix(apk_name)
    for arch in ARCH_TOKENS:
        marker = f"-{arch}-"
        if marker in ident:
            return ident.replace(marker, "-", 1)
        if ident.endswith(f"-{arch}"):
            return ident[: -len(arch) - 1]
    return ident


def multi_arch_apps() -> set:
    """App names arch-config.json plans for more than one arch.

    Those apps legitimately ship one APK per arch, so a new APK for one
    arch must never delete another arch's asset. Apps absent from
    arch-config.json are single-arch (default 'universal', possibly
    shipped via the arm64/armeabi fallback chain).
    """
    for candidate in (Path("arch-config.json"),
                      Path(__file__).resolve().parent.parent / "arch-config.json"):
        try:
            config = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        return {
            item["app_name"] for item in config
            if isinstance(item, dict) and item.get("app_name")
            and len(item.get("arches") or []) > 1
        } if isinstance(config, list) else set()
    return set()


def _is_multi_arch(apk_name: str, multi_apps: set) -> bool:
    name = apk_name.lower()
    return any(name.startswith(f"{app.lower()}-") for app in multi_apps)


def cross_arch_superseded_by(asset_name: str, keep_names, multi_apps=None):
    """Keep-set APK that supersedes ``asset_name`` across an arch change.

    Returns the keep-set name when a single-arch app's new APK ships a
    different arch than the released asset (same archless identity) at
    the same or a newer version -- e.g. x-new universal v12.53.0-prod.01
    superseded by the arm64-v8a fallback build of the same version.
    Without this, identity_prefix() includes the arch, so the old arch's
    asset was never deleted and the release kept both APKs. A released
    asset NEWER than the keep-set build is never superseded (no
    downgrade), and multi-arch apps are exempt.
    """
    if multi_apps is None:
        multi_apps = multi_arch_apps()
    if _is_multi_arch(asset_name, multi_apps):
        return None
    asset_ident = archless_identity(asset_name)
    asset_version = extract_version_from_filename(asset_name)
    for keep_name in sorted(keep_names):
        if keep_name == asset_name or _is_multi_arch(keep_name, multi_apps):
            continue
        if archless_identity(keep_name) != asset_ident:
            continue
        if identity_prefix(keep_name) == identity_prefix(asset_name):
            continue  # same arch: handled by the identity rule in main()
        keep_version = extract_version_from_filename(keep_name)
        if asset_version and keep_version and compare_versions(
                normalize_version(asset_version),
                normalize_version(keep_version)) > 0:
            return None  # released asset is newer: never delete it
        return keep_name
    return None


def normalize_version(version: str) -> list:
    """Numeric-tuple form of a version string for comparison.

    Mirrors ``src/utils.normalize_version`` exactly (split on '.', take the
    leading digits of each part, append build/paren numbers) so this script,
    ``guard_release_versions.py`` and the planner (``check_app_updates.py``
    ``_is_newer_version``) all rank versions the same way. In particular
    7.12.11 -> [7, 12, 11] correctly beats 7.12.4 -> [7, 12, 4], which a
    plain string comparison gets backwards.
    """
    clean_version = version.strip().rstrip('.')
    parts = clean_version.split('.')
    normalized = []
    for part in parts:
        if not part:
            continue
        match = re.match(r'(\d+)', part)
        if match:
            normalized.append(int(match.group(1)))
        else:
            normalized.append(0)

    # Include build number in comparison for versions like "6.6 build 002"
    build_match = re.search(r'build\s+(\d+)', version, re.IGNORECASE)
    if build_match:
        normalized.append(int(build_match.group(1)))

    # Also check for parentheses format like "32.30.0(1575420)"
    paren_match = re.search(r'\((\d+)\)$', version)
    if paren_match:
        normalized.append(int(paren_match.group(1)))

    return normalized


def compare_versions(a: list, b: list) -> int:
    """Compare two normalized version tuples (as from ``normalize_version``).

    Shorter tuples are padded with zeros, exactly like the planner's
    ``_is_newer_version``. Returns -1 if a < b, 0 if a == b, 1 if a > b.
    """
    n = max(len(a), len(b))
    a_pad = list(a) + [0] * (n - len(a))
    b_pad = list(b) + [0] * (n - len(b))
    if a_pad < b_pad:
        return -1
    if a_pad > b_pad:
        return 1
    return 0


def gh_release_sha256_assets(release: str) -> List[dict]:
    """Return .sha256 sidecar assets currently attached to the release.

    Only .sha256 assets are returned. A sidecar is orphaned once its APK is
    superseded and deleted; the in-app updater only ever fetches
    ``<apk>.sha256`` for APKs present in the release, so orphaned sidecars are
    never read — but they accumulate forever without this cleanup.
    """
    try:
        result = subprocess.run(
            ["gh", "release", "view", release, "--json", "assets"],
            capture_output=True, text=True, check=True,
        )
        assets = json.loads(result.stdout or "{}").get("assets", []) or []
        return [a for a in assets if isinstance(a, dict)
                and str(a.get("name", "")).endswith(".sha256")]
    except Exception as e:
        raise RuntimeError(f"could not list release assets: {e}")


def load_keep_set(keep_file: Path) -> Set[str]:
    if not keep_file or not keep_file.exists():
        return set()
    names = set()
    for line in keep_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            names.add(line)
    return names


def delete_asset_by_name(release: str, name: str) -> tuple:
    """Delete a single asset by name using `gh release delete-asset`.
    NOTE: `gh release delete <tag> <asset>` deletes the WHOLE release, not the
    asset — that was the original bug. The correct subcommand is `delete-asset`.
    Returns (ok, message)."""
    try:
        result = subprocess.run(
            ["gh", "release", "delete-asset", release, name, "--yes"],
            capture_output=True, text=True, check=True,
        )
        return True, ""
    except subprocess.CalledProcessError as e:
        return False, (e.stderr or e.stdout or str(e)).strip()
    except Exception as e:
        return False, str(e)


def delete_asset_by_id(name: str, asset_id: str) -> tuple:
    """Fallback: delete an asset by its numeric ID via the REST API.
    Used when `gh release delete-asset` is unavailable (older gh) or fails.
    Returns (ok, message)."""
    repo = _repo_slug()
    if not repo:
        return False, "GITHUB_REPOSITORY not set for API fallback"
    try:
        result = subprocess.run(
            ["gh", "api", "-X", "DELETE",
             f"repos/{repo}/releases/assets/{asset_id}"],
            capture_output=True, text=True, check=True,
        )
        return True, ""
    except subprocess.CalledProcessError as e:
        return False, (e.stderr or e.stdout or str(e)).strip()
    except Exception as e:
        return False, str(e)


def _repo_slug() -> str:
    """Return 'owner/name' from the GITHUB_REPOSITORY env var, or ''."""
    import os
    return (os.environ.get("GITHUB_REPOSITORY") or "").strip()


def delete_asset(release: str, name: str, asset_id: str = "") -> bool:
    """Delete a single release asset. Tries `gh release delete-asset` first,
    falls back to the REST API (by asset id) on failure. Returns True on
    success. Every failure is logged to stderr but never fatal."""
    ok, msg = delete_asset_by_name(release, name)
    if ok:
        return True
    print(f"  ⚠️  delete-asset failed for {name}: {msg[:200]}", file=sys.stderr)

    if asset_id:
        ok2, msg2 = delete_asset_by_id(name, asset_id)
        if ok2:
            return True
        print(f"  ⚠️  API fallback failed for {name} (id={asset_id}): {msg2[:200]}",
              file=sys.stderr)
    else:
        print(f"  ⚠️  no asset id available for {name}; API fallback skipped",
              file=sys.stderr)
    return False


def plan_cleanup(assets: List[dict], keep: Set[str], multi_apps: set = None):
    """Determine which existing APK assets are superseded vs regressive builds.

    Returns ``(to_delete, delete_keep)`` where ``to_delete`` is a list of
    existing asset dicts to remove (older/equal/cross-arch superseded) and
    ``delete_keep`` is a list of keep-set APK names that are strictly older
    than a newer asset already on the release.
    """
    keep_prefixes = {identity_prefix(n) for n in keep}
    if multi_apps is None:
        multi_apps = multi_arch_apps()

    # Newest keep-set version per identity (the version this run just built),
    # plus the keep-set APK names per identity for the self-healing path.
    keep_version = {}  # identity -> (version_tuple, version_str)
    keep_names = {}    # identity -> [keep-set APK names]
    for n in keep:
        ident = identity_prefix(n)
        keep_names.setdefault(ident, []).append(n)
        v = extract_version_from_filename(n)
        if not v:
            continue
        norm = normalize_version(v)
        prev = keep_version.get(ident)
        if prev is None or compare_versions(norm, prev[0]) > 0:
            keep_version[ident] = (norm, v)

    to_delete = []    # list of asset dicts: superseded (older/equal/unparseable)
    delete_keep = []  # keep-set APK names that are OLDER than a newer existing
                      # asset -> the keep-set itself is the regression; delete
                      # the just-built older APK instead of the newer asset.
    for asset in assets:
        name = str(asset.get("name", ""))
        if not name or name in keep:
            continue  # explicitly kept (or unnamed)
        ident = identity_prefix(name)
        if ident not in keep_prefixes:
            # Arch-fallback transition: this run shipped the same app for a
            # different arch, so the old arch's asset is superseded even
            # though its identity prefix differs (x-new universal kept
            # beside the new arm64-v8a build, 2026-12-24).
            superseded_by = cross_arch_superseded_by(name, keep, multi_apps)
            if superseded_by:
                print(f"  {name}: superseded by arch-fallback build "
                      f"{superseded_by}; removing old-arch asset.")
                to_delete.append(asset)
            continue  # otherwise an app we didn't rebuild -> leave untouched
        v_cand = extract_version_from_filename(name)
        kv = keep_version.get(ident)
        if v_cand and kv is not None and compare_versions(normalize_version(v_cand), kv[0]) > 0:
            # The existing asset is NEWER than what this run just built: the
            # keep-set APK is the regression (an older build was uploaded
            # over a newer release). Keep the newer asset; delete the
            # just-built older keep-set APK(s) instead.
            print(f"  ⚠️  {name} (v{v_cand}) is NEWER than just-built "
                  f"{keep_names[ident]} (v{kv[1]}); keeping it and removing "
                  f"the older just-built APK(s) instead.")
            for kn in keep_names[ident]:
                if kn not in delete_keep:
                    delete_keep.append(kn)
            continue
        to_delete.append(asset)  # same app/arch, older/equal/unparseable version

    return to_delete, delete_keep


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete superseded APK assets from a release.")
    parser.add_argument("--release", default="latest", help="release tag (default: latest)")
    parser.add_argument("--keep-file", required=True,
                        help="newline-delimited file of APK basenames to preserve")
    parser.add_argument("--dry-run", action="store_true", help="list deletions without performing them")
    args = parser.parse_args()

    keep = load_keep_set(Path(args.keep_file))
    try:
        assets = gh_release_assets(args.release)  # list of {name, id, ...} dicts
    except RuntimeError as e:
        print(f"❌ {e}", file=sys.stderr)
        print("Refusing to continue: cannot verify which assets are superseded.",
              file=sys.stderr)
        return 1

    if not assets:
        print("No existing APK assets to clean up.")
        return 0

    to_delete, delete_keep = plan_cleanup(assets, keep)

    # Track APKs actually removed (or that would be removed in a dry run) so
    # the sidecar cleanup below sees the POST-deletion asset list. The
    # original code compared sidecars against the PRE-deletion list, so a
    # sidecar whose APK was just deleted was never recognised as orphaned;
    # and the early return when no APK was superseded skipped sidecar
    # cleanup entirely.
    deleted_names = set()
    apk_failures = False
    if not to_delete and not delete_keep:
        print("No superseded APK assets found.")
    else:
        if to_delete:
            print(f"Found {len(to_delete)} superseded APK asset(s) to remove:")
            deleted = 0
            for asset in to_delete:
                name = str(asset.get("name", ""))
                asset_id = str(asset.get("id") or asset.get("apiUri", "")).strip()
                # If gh gave us a URL instead of a bare id, extract the trailing number.
                if asset_id and "/" in asset_id:
                    asset_id = asset_id.rstrip("/").rsplit("/", 1)[-1]
                if args.dry_run:
                    print(f"  [dry-run] would delete: {name}")
                    deleted_names.add(name)
                else:
                    if delete_asset(args.release, name, asset_id):
                        print(f"  🗑️  deleted: {name}")
                        deleted += 1
                        deleted_names.add(name)

            action = "would delete" if args.dry_run else "deleted"
            print(f"Done. {action} {len(to_delete) if args.dry_run else deleted} superseded asset(s).")
            if not args.dry_run and deleted != len(to_delete):
                print(f"❌ {len(to_delete) - deleted} asset(s) could not be deleted; "
                      f"superseded APKs remain in the release.", file=sys.stderr)
                apk_failures = True

        if delete_keep:
            # Self-healing: the keep-set APK(s) are OLDER than an asset
            # already on the release, so the just-uploaded keep-set APK is
            # the regression. Remove it (its .sha256 sidecar is orphaned by
            # the sidecar pass below, because the name lands in
            # deleted_names). The newer asset stays.
            asset_by_name = {str(a.get("name", "")): a for a in assets}
            print(f"Found {len(delete_keep)} just-built APK(s) OLDER than the "
                  f"release (regression self-heal):")
            deleted_keep = 0
            for name in delete_keep:
                asset = asset_by_name.get(name, {})
                asset_id = str(asset.get("id") or asset.get("apiUri", "")).strip()
                if asset_id and "/" in asset_id:
                    asset_id = asset_id.rstrip("/").rsplit("/", 1)[-1]
                if args.dry_run:
                    print(f"  [dry-run] would delete (older just-built): {name}")
                    deleted_names.add(name)
                else:
                    if delete_asset(args.release, name, asset_id):
                        print(f"  🗑️  deleted (older just-built): {name}")
                        deleted_keep += 1
                        deleted_names.add(name)
            action = "would delete" if args.dry_run else "deleted"
            print(f"Done. {action} "
                  f"{len(delete_keep) if args.dry_run else deleted_keep} "
                  f"older just-built asset(s).")
            if not args.dry_run and deleted_keep != len(delete_keep):
                print(f"❌ {len(delete_keep) - deleted_keep} older just-built "
                      f"asset(s) could not be deleted.", file=sys.stderr)
                apk_failures = True

    # Clean up orphaned .sha256 sidecars whose APK is gone from the release.
    # A sidecar is kept only if its APK basename is in the keep-set or still
    # present among the release's APK assets. Best-effort: a failure here must
    # never fail the release (an orphaned sidecar is never fetched).
    try:
        sha_assets = gh_release_sha256_assets(args.release)
    except RuntimeError as e:
        print(f"⚠️  could not list .sha256 assets, skipping sidecar cleanup: {e}",
              file=sys.stderr)
        return 1 if apk_failures else 0
    current_apk_names = {str(a.get("name", "")) for a in assets} - deleted_names
    stale_sidecars = []
    for asset in sha_assets:
        name = str(asset.get("name", ""))
        base = name[:-len(".sha256")] if name.endswith(".sha256") else ""
        # A sidecar is kept only if its APK is in the keep-set AND was not
        # deleted in this run (a keep-set APK deleted by the regression
        # self-heal above must orphan its sidecar too), or still present
        # among the release's APK assets.
        if not base or (base in keep and base not in deleted_names) or base in current_apk_names:
            continue
        stale_sidecars.append(asset)
    if not stale_sidecars:
        print("No orphaned .sha256 sidecars found.")
        return 1 if apk_failures else 0
    print(f"Found {len(stale_sidecars)} orphaned .sha256 sidecar(s) to remove:")
    sidecar_deleted = 0
    for asset in stale_sidecars:
        name = str(asset.get("name", ""))
        asset_id = str(asset.get("id") or asset.get("apiUri", "")).strip()
        if asset_id and "/" in asset_id:
            asset_id = asset_id.rstrip("/").rsplit("/", 1)[-1]
        if args.dry_run:
            print(f"  [dry-run] would delete: {name}")
        else:
            if delete_asset(args.release, name, asset_id):
                print(f"  🗑️  deleted: {name}")
                sidecar_deleted += 1
    print(f"Done. {'would delete' if args.dry_run else 'deleted'} "
          f"{len(stale_sidecars) if args.dry_run else sidecar_deleted} orphaned sidecar(s).")
    return 1 if apk_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
