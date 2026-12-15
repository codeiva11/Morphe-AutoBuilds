#!/usr/bin/env python3
"""Guard the Morphe-AutoBuilds 'latest' release against version regressions.

Runs in the create-single-release job, AFTER 'Collect All APKs' (which gathers
the freshly built APKs into ./release-apks/ and generates their .sha256
sidecars) and BEFORE 'Build Final Manifest' (which merges build records into
manifest.json) and the upload step.

Root cause it fixes (run #130, 2026-12-05)
-------------------------------------------
The builder falls back through download mirrors when APKMirror flakes
(e.g. YouTube 21.30.216: APKMirror returned "No download link found" for all
8 URL variants, APKPure failed for every candidate, Aptoide served only
20.26.46). The release job then uploaded the older build with --clobber, and
cleanup_old_apks.py deleted the NEWER released APK as "superseded" because it
trusted the keep-set blindly. The release regressed from youtube v21.30.216
to v20.26.46 (and proton-mail v7.12.4 to v7.12.11 — which by versionCode is
actually an upgrade, but the mechanism is the same).

For every built APK in ./release-apks/, compare its version against the
newest asset of the same identity (app+arch+flavor/channel) already on the
'latest' release. If the built version is STRICTLY OLDER than the released
one, the build is a mirror-fallback downgrade: remove the built APK and its
.sha256 sidecar from ./release-apks/ and RETARGET its build record in
./all-records/ at the released asset (apk = released asset name,
resolved_version = released version). The release then keeps the newer
version it already had, and merge_manifest.py still writes a manifest entry
for the app -- pointing at the APK actually on the release, with the
pending source signature promoted. (Deleting the record instead left the
app with NO manifest entry at all whenever the planning baseline had none,
e.g. YouTube: released v21.30.216 APK present, manifest entry missing.)

Rules:
- built > released   -> keep (upgrade)
- built == released  -> keep (same-version rebuild)
- built < released   -> BLOCK (downgrade)
- no released asset for the identity -> keep (new app)
- unparseable version on either side -> keep (fail open; log a warning)
- release missing / asset list unreachable -> keep everything (fail open)

Version comparison reuses the project's own helpers so the guard, the
cleanup script and the planner always agree:
- cleanup_old_apks.identity_prefix() for the identity,
- record_build.extract_version_from_filename() for the version string,
- cleanup_old_apks.normalize_version()/compare_versions() for the numeric
  comparison (mirrors src/utils.normalize_version; kept in
  cleanup_old_apks.py so both scripts share one implementation).

Exit code is ALWAYS 0: the guard must never fail the release job. A blocked
APK is a warning, not an error — the release simply keeps the newer version.
If every APK were blocked, the upload step fails loudly with "No APKs found
to release" (its existing check) while the release itself stays untouched.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cleanup_old_apks import (  # noqa: E402
    compare_versions,
    identity_prefix,
    normalize_version,
)
from record_build import extract_version_from_filename  # noqa: E402

RELEASE_TAG = "latest"
RELEASE_APKS_DIR = Path("release-apks")
ALL_RECORDS_DIR = Path("all-records")


def _repo_slug() -> str:
    return (os.environ.get("GITHUB_REPOSITORY") or "codeiva11/Morphe-AutoBuilds").strip()


def _gh_env() -> dict:
    env = os.environ.copy()
    # gh honours GH_TOKEN; the workflow sets both GITHUB_TOKEN and GH_TOKEN.
    if "GH_TOKEN" not in env and env.get("GITHUB_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    return env


def fetch_release_apk_names(owner: str, repo: str, tag: str):
    """Return the .apk asset names currently on the release, or None if the
    release (or its asset list) cannot be retrieved. Uses the explicit-repo
    REST API first — the same call the update-check job already proves works
    (scripts/check_app_updates.py fetch_existing_apk_names) — with
    `gh release view --repo` as a fallback. Never raises."""
    attempts = [
        ["gh", "api", f"repos/{owner}/{repo}/releases/tags/{tag}",
         "--jq", ".assets[] | select(.name | endswith(\".apk\")) | .name"],
        ["gh", "release", "view", tag, "--repo", f"{owner}/{repo}",
         "--json", "assets", "--jq", ".assets[] | select(.name | endswith(\".apk\")) | .name"],
    ]
    for cmd in attempts:
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120, env=_gh_env()
            )
        except Exception as e:  # noqa: BLE001 - fail open, try the next method
            print(f"  (asset-list attempt failed: {e})")
            continue
        if result.returncode == 0:
            names = [ln.strip() for ln in (result.stdout or "").splitlines()
                     if ln.strip()]
            return names
        print(f"  (asset-list attempt failed: rc={result.returncode}: "
              f"{(result.stderr or result.stdout or '').strip()[:160]})")
    return None


def retarget_build_records(blocked_apk: str, released_apk: str,
                           released_version: str) -> list:
    """Point every per-build record JSON under ./all-records/ whose 'apk'
    field names the blocked (downgraded) APK at the asset already on the
    release instead: apk = released asset name, resolved_version = released
    version. merge_manifest.py then keeps a manifest entry for the app that
    references the APK actually being kept (and promotes its
    pending_source_sig), rather than the entry vanishing entirely.
    Returns the rewritten record paths."""
    rewritten = []
    if not ALL_RECORDS_DIR.is_dir():
        return rewritten
    for record_path in ALL_RECORDS_DIR.rglob("*.json"):
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a bad record is not the guard's problem
            continue
        if isinstance(record, dict) and str(record.get("apk", "")) == blocked_apk:
            record["apk"] = released_apk
            record["resolved_version"] = released_version
            try:
                record_path.write_text(
                    json.dumps(record, indent=2), encoding="utf-8")
                rewritten.append(str(record_path))
            except OSError as e:
                print(f"  ⚠️  could not rewrite build record {record_path}: {e}")
    return rewritten


def main() -> int:
    try:
        return _guard()
    except Exception as e:  # noqa: BLE001 - the guard must NEVER fail the release
        print(f"⚠️  guard_release_versions: unexpected error ({e}); "
              f"keeping all built APKs (fail open).", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 0


def _guard() -> int:
    built_apks = sorted(p for p in RELEASE_APKS_DIR.glob("*.apk") if p.is_file())
    if not built_apks:
        print("🛡️  guard: no built APKs in ./release-apks/ — nothing to check.")
        return 0

    owner, _, repo = _repo_slug().partition("/")
    current_names = fetch_release_apk_names(owner, repo, RELEASE_TAG)
    if current_names is None:
        print("🛡️  guard: could not list the current release's assets "
              "(release missing or API unreachable) — keeping all built APKs "
              "(fail open).")
        return 0

    # Newest released version per identity (there should be at most one asset
    # per identity, but take the max so a stale duplicate can never mask a
    # newer one).
    released = {}  # identity -> (version_tuple, version_str, asset_name)
    for name in current_names:
        version = extract_version_from_filename(name)
        if not version:
            print(f"  (skipping unparseable released asset: {name})")
            continue
        ident = identity_prefix(name)
        norm = normalize_version(version)
        prev = released.get(ident)
        if prev is None or compare_versions(norm, prev[0]) > 0:
            released[ident] = (norm, version, name)

    if not released:
        print("🛡️  guard: release has no parseable APK assets — "
              "keeping all built APKs.")
        return 0

    kept, blocked = [], []
    for apk_path in built_apks:
        name = apk_path.name
        version = extract_version_from_filename(name)
        ident = identity_prefix(name)
        rel = released.get(ident)
        if not version:
            print(f"  ⚠️  {name}: version unparseable — keeping (fail open).")
            kept.append(name)
            continue
        if rel is None:
            print(f"  ✅ {name}: no released asset for this identity — keeping (new).")
            kept.append(name)
            continue
        norm = normalize_version(version)
        cmp = compare_versions(norm, rel[0])
        if cmp < 0:
            print(f"  🚫 {name} (v{version}) is OLDER than released "
                  f"{rel[2]} (v{rel[1]}) — BLOCKING this downgrade.")
            blocked.append((name, rel[2], rel[1]))
        elif cmp == 0:
            print(f"  ✅ {name} (v{version}): same as released — keeping.")
            kept.append(name)
        else:
            print(f"  ✅ {name} (v{version}) is NEWER than released "
                  f"{rel[2]} (v{rel[1]}) — keeping (upgrade).")
            kept.append(name)

    for name, released_name, released_version in blocked:
        apk_path = RELEASE_APKS_DIR / name
        sidecar = RELEASE_APKS_DIR / f"{name}.sha256"
        try:
            apk_path.unlink()
            print(f"  🗑️  removed downgraded APK from release set: {name}")
        except OSError as e:
            print(f"  ⚠️  could not remove {name}: {e}", file=sys.stderr)
        try:
            if sidecar.is_file():
                sidecar.unlink()
                print(f"  🗑️  removed its sidecar: {sidecar.name}")
        except OSError as e:
            print(f"  ⚠️  could not remove {sidecar.name}: {e}", file=sys.stderr)
        rewritten_records = retarget_build_records(
            name, released_name, released_version)
        for rec in rewritten_records:
            print(f"  📝 retargeted build record to released "
                  f"{released_name} (v{released_version}): {rec}")

    print(f"🛡️  guard summary: kept {len(kept)} APK(s), "
          f"blocked {len(blocked)} downgrade(s)"
          + (f": {', '.join(b[0] for b in blocked)}" if blocked else "."))
    if blocked:
        print("    The release keeps the newer version(s) it already had; "
              "re-run the workflow (or wait for the next daily run) for the "
              "mirror to serve the newer build again.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
