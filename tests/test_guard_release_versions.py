"""Offline tests for scripts/guard_release_versions.py.

The guard blocks mirror-fallback downgrades (built APK older than the one
already on the 'latest' release). A blocked build's record must be
RETARGETED at the released asset -- not deleted -- so merge_manifest.py
still writes a manifest entry for the app pointing at the APK actually on
the release. (Deleting the record left YouTube with a released
v21.30.216 APK but no manifest entry at all.)

Run with: python tests/test_guard_release_versions.py
"""

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "guard_release_versions_for_tests",
        ROOT / "scripts" / "guard_release_versions.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()

BUILT = "youtube-universal-morphe-v20.26.46.apk"      # mirror-fallback build
RELEASED = "youtube-universal-morphe-v21.30.216.apk"  # already on the release


def _setup(td, built_name=BUILT, built_version="20.26.46"):
    apks = Path(td) / "release-apks"
    records = Path(td) / "all-records"
    apks.mkdir()
    records.mkdir()
    (apks / built_name).write_bytes(b"apk")
    (apks / f"{built_name}.sha256").write_text("deadbeef  " + built_name)
    record = {
        "key": "youtube|morphe|universal",
        "app_name": "youtube",
        "source": "morphe",
        "arch": "universal",
        "apk": built_name,
        "resolved_version": built_version,
    }
    (records / "youtube.json").write_text(json.dumps(record))
    return apks, records


def _run_guard(apks, records, released_names):
    with mock.patch.object(guard, "RELEASE_APKS_DIR", apks), \
         mock.patch.object(guard, "ALL_RECORDS_DIR", records), \
         mock.patch.object(
             guard, "fetch_release_apk_names",
             lambda owner, repo, tag: released_names):
        return guard.main()


def test_blocked_downgrade_retargets_record_to_released_asset():
    with tempfile.TemporaryDirectory() as td:
        apks, records = _setup(td)
        rc = _run_guard(apks, records, [RELEASED])
        assert rc == 0
        # Downgraded APK + sidecar removed from the upload set...
        assert not (apks / BUILT).exists()
        assert not (apks / f"{BUILT}.sha256").exists()
        # ...but the build record survives, retargeted at the released asset
        # so the manifest keeps a youtube entry for the kept APK.
        record = json.loads((records / "youtube.json").read_text())
        assert record["apk"] == RELEASED
        assert record["resolved_version"] == "21.30.216"
        assert record["key"] == "youtube|morphe|universal"


def test_upgrade_is_kept_and_record_untouched():
    newer = "youtube-universal-morphe-v21.40.100.apk"
    with tempfile.TemporaryDirectory() as td:
        apks, records = _setup(td, built_name=newer, built_version="21.40.100")
        rc = _run_guard(apks, records, [RELEASED])
        assert rc == 0
        assert (apks / newer).exists()
        record = json.loads((records / "youtube.json").read_text())
        assert record["apk"] == newer
        assert record["resolved_version"] == "21.40.100"


def test_retarget_leaves_other_records_alone():
    with tempfile.TemporaryDirectory() as td:
        records = Path(td)
        other = {"key": "x-new|piko-dev|universal",
                 "apk": "x-new-universal-piko-patches-v12.50.0-prod.01.apk",
                 "resolved_version": "12.50.0-prod.01"}
        (records / "x.json").write_text(json.dumps(other))
        with mock.patch.object(guard, "ALL_RECORDS_DIR", records):
            rewritten = guard.retarget_build_records(
                BUILT, RELEASED, "21.30.216")
        assert rewritten == []
        assert json.loads((records / "x.json").read_text()) == other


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
