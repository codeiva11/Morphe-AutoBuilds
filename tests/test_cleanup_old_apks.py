"""Offline tests for scripts/cleanup_old_apks.py arch-transition cleanup.

When a single-arch app's build falls back to another arch (x-new:
universal on 2026-12-23, arm64-v8a on 2026-12-24, same version), the old
arch's release asset is superseded and must be deleted; identity_prefix()
includes the arch, so the same-identity rule alone kept both APKs.

Run with: python tests/test_cleanup_old_apks.py
"""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def _load_cleanup():
    spec = importlib.util.spec_from_file_location(
        "cleanup_old_apks_for_tests", ROOT / "scripts" / "cleanup_old_apks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cleanup = _load_cleanup()

OLD_UNIVERSAL = "x-new-universal-piko-patches-v12.53.0-prod.01.apk"
NEW_ARM64 = "x-new-arm64-v8a-piko-patches-v12.53.0-prod.01.apk"


def test_archless_identity_matches_across_arches():
    assert cleanup.archless_identity(OLD_UNIVERSAL) == \
        cleanup.archless_identity(NEW_ARM64) == "x-new-piko-patches"


def test_arch_fallback_same_version_supersedes_old_arch_asset():
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {NEW_ARM64}, multi_apps=set()) == NEW_ARM64


def test_arch_fallback_newer_version_supersedes_old_arch_asset():
    newer = "x-new-arm64-v8a-piko-patches-v12.54.0-prod.01.apk"
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {newer}, multi_apps=set()) == newer


def test_newer_released_asset_is_never_superseded_by_older_build():
    older = "x-new-arm64-v8a-piko-patches-v12.52.0-prod.01.apk"
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {older}, multi_apps=set()) is None


def test_multi_arch_app_keeps_every_arch():
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {NEW_ARM64}, multi_apps={"x-new"}) is None


def test_prime_video_tv_allabis_version_marker():
    old_tv = "prime-video-tv-universal-aapam-v6.24.8+v16.0.0.361-allAbis.apk"
    new_tv = "prime-video-tv-universal-aapam-v6.24.15+v16.0.1.422-allAbis.apk"
    assert cleanup.identity_prefix(old_tv) == "prime-video-tv-universal-aapam"
    assert cleanup.identity_prefix(new_tv) == "prime-video-tv-universal-aapam"
    assert cleanup.archless_identity(old_tv) == "prime-video-tv-aapam"
    assert cleanup.compare_versions(
        cleanup.normalize_version("6.24.15+v16.0.1.422-allAbis"),
        cleanup.normalize_version("6.24.8+v16.0.0.361-allAbis"),
    ) > 0


def test_same_arch_and_other_flavor_are_not_cross_arch():
    same_arch = "x-new-universal-piko-patches-v12.54.0-prod.01.apk"
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {same_arch}, multi_apps=set()) is None
    other_flavor = "x-new-arm64-v8a-other-patches-v12.53.0-prod.01.apk"
    assert cleanup.cross_arch_superseded_by(
        OLD_UNIVERSAL, {other_flavor}, multi_apps=set()) is None


def main():
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")


if __name__ == "__main__":
    main()
