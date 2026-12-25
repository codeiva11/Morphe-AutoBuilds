"""Offline tests for the incremental update planner's rebuild triggers.

The planner must rebuild when:
1. the patch source publishes anything new (source signature changes);
2. the patches declare support for a newer app version (patches-list target);
3. the patches are version-agnostic and the app itself got a newer release
   (recorded on the manifest entry as ``version_agnostic``).

And it must NOT rebuild version-pinned apps merely because the store moved on.

Run with: python tests/test_update_planner.py
"""

import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load_planner():
    spec = importlib.util.spec_from_file_location(
        "check_app_updates_for_tests", ROOT / "scripts" / "check_app_updates.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


planner = _load_planner()


def _entry(apk="app-universal-src-v1.0.apk", built="1.0", sig="sig-1",
           agnostic=False, config_version="", build_sig="cfg-1"):
    return {
        "app_name": "app",
        "source": "src",
        "arch": "universal",
        "config_version": config_version,
        "source_sig": sig,
        "build_config_sig": build_sig,
        "apk": apk,
        "built_version": built,
        "version_agnostic": agnostic,
    }


def _plan(entry, store_latest="2.0", recommended="", current_sig="sig-1",
          current_build_sig=None, has_morphe_selection=False):
    if current_build_sig is None:
        current_build_sig = entry.get("build_config_sig", "cfg-1")
    matrix = [{"app_name": "app", "source": "src", "arch": "universal"}]
    manifest = {"entries": {"app|src|universal": entry}}
    with mock.patch.object(planner, "load_app_config_version", lambda app: entry["config_version"]), \
         mock.patch.object(planner, "get_source_signature", lambda src: current_sig), \
         mock.patch.object(planner, "get_build_config_signature",
                           lambda app, src: current_build_sig), \
         mock.patch.object(planner, "_has_morphe_selection",
                           lambda app, src: has_morphe_selection), \
         mock.patch.object(planner, "fetch_recommended_version", lambda app, src: recommended), \
         mock.patch.object(planner, "fetch_latest_app_version", lambda app: store_latest):
        return planner.plan_incremental(matrix, manifest, [entry["apk"]])


def test_version_agnostic_app_rebuilds_when_store_releases_newer_version():
    build, carry, entries = _plan(_entry(agnostic=True), store_latest="2.0")
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    assert entries["app|src|universal"]["apk"] == "app-universal-src-v1.0.apk"


def test_version_agnostic_app_carries_when_store_version_unchanged():
    build, carry, _ = _plan(_entry(agnostic=True), store_latest="1.0")
    assert build == []
    assert carry == ["app-universal-src-v1.0.apk"]


def test_pinned_patch_app_does_not_rebuild_on_store_bump():
    build, carry, _ = _plan(_entry(agnostic=False), store_latest="9.9")
    assert build == [], "version-specific patches must not rebuild just because the store moved"
    assert carry == ["app-universal-src-v1.0.apk"]


def test_pinned_config_version_does_not_rebuild_on_store_bump():
    entry = _entry(agnostic=True, config_version="1.0")
    build, carry, _ = _plan(entry, store_latest="9.9")
    assert build == [], "an explicitly pinned config version must win"
    assert carry == ["app-universal-src-v1.0.apk"]


def test_patches_declaring_a_newer_version_trigger_rebuild():
    build, _, _ = _plan(_entry(agnostic=False), store_latest="1.0", recommended="2.0")
    assert build == [{"app_name": "app", "source": "src"}]


def test_patch_source_change_triggers_rebuild():
    build, _, _ = _plan(_entry(agnostic=False), store_latest="1.0", current_sig="sig-2")
    assert build == [{"app_name": "app", "source": "src"}]


def test_new_app_entry_triggers_rebuild():
    build, _, _ = _plan(_entry(apk="", built=""), store_latest="1.0", current_sig="sig-1")
    assert build == [{"app_name": "app", "source": "src"}]


def test_fetch_existing_manifest_passes_explicit_repo():
    """gh must not resolve the 'upstream' remote (no 'latest' release there):
    the manifest download has to carry --repo from GITHUB_REPOSITORY, else it
    404s and every run falls back to a full rebuild."""
    calls = []

    def fake_run_gh(args, timeout=120):
        calls.append(list(args))
        return 1, "", "release not found"

    with tempfile.TemporaryDirectory() as td:
        cwd = os.getcwd()
        os.chdir(td)
        try:
            with mock.patch.dict(
                    os.environ,
                    {"GITHUB_REPOSITORY": "codeiva11/Morphe-AutoBuilds"}), \
                 mock.patch.object(planner, "run_gh", fake_run_gh):
                os.environ.pop("MORPHE_PLATFORM", None)
                assert planner.fetch_existing_manifest() is None
        finally:
            os.chdir(cwd)
    assert len(calls) == 1
    assert calls[0][:2] == ["release", "download"]
    assert "--repo" in calls[0], f"missing --repo in {calls[0]}"
    assert calls[0][calls[0].index("--repo") + 1] == "codeiva11/Morphe-AutoBuilds"


def test_fetch_existing_manifest_omits_repo_without_env():
    calls = []

    def fake_run_gh(args, timeout=120):
        calls.append(list(args))
        return 1, "", "release not found"

    with tempfile.TemporaryDirectory() as td:
        cwd = os.getcwd()
        os.chdir(td)
        try:
            with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}), \
                 mock.patch.object(planner, "run_gh", fake_run_gh):
                os.environ.pop("MORPHE_PLATFORM", None)
                assert planner.fetch_existing_manifest() is None
        finally:
            os.chdir(cwd)
    assert len(calls) == 1
    assert "--repo" not in calls[0]


def test_fetch_existing_apk_names_fallback_passes_explicit_repo():
    """The `gh release view` fallback needs the same explicit --repo."""
    calls = []

    def fake_run_gh(args, timeout=120):
        calls.append(list(args))
        if args[:1] == ["api"]:
            return 1, "", "boom"  # force the release-view fallback
        return 0, '{"assets": [{"name": "app-universal-src-v1.0.apk"}]}', ""

    with mock.patch.dict(
            os.environ,
            {"GITHUB_REPOSITORY": "codeiva11/Morphe-AutoBuilds"}), \
         mock.patch.object(planner, "run_gh", fake_run_gh):
        os.environ.pop("MORPHE_PLATFORM", None)
        names = planner.fetch_existing_apk_names()
    assert names == ["app-universal-src-v1.0.apk"]
    view_calls = [c for c in calls if c[:2] == ["release", "view"]]
    assert len(view_calls) == 1
    assert "--repo" in view_calls[0], f"missing --repo in {view_calls[0]}"
    assert view_calls[0][view_calls[0].index("--repo") + 1] == \
        "codeiva11/Morphe-AutoBuilds"


def _plan_manifest(entries, current_sig="sig-1", config_version=""):
    matrix = [{"app_name": "app", "source": "src", "arch": "universal"}]
    apks = [e["apk"] for e in entries.values() if e.get("apk")]
    with mock.patch.object(planner, "load_app_config_version", lambda app: config_version), \
         mock.patch.object(planner, "get_source_signature", lambda src: current_sig), \
         mock.patch.object(planner, "get_build_config_signature",
                           lambda app, src: "cfg-1"), \
         mock.patch.object(planner, "_has_morphe_selection",
                           lambda app, src: False), \
         mock.patch.object(planner, "fetch_recommended_version", lambda app, src: ""), \
         mock.patch.object(planner, "fetch_latest_app_version", lambda app: ""):
        return planner.plan_incremental(matrix, {"entries": entries}, apks)


def _sibling_entries(sibling_sig="sig-1"):
    """Empty 'universal' skeleton + populated 'arm64-v8a' record, as published
    for instagram/prime-video/jiohotstar (planned universal, shipped arm64)."""
    skeleton = _entry(apk="", built="", sig="")
    sibling = _entry(apk="app-arm64-v8a-src-v1.0.apk", built="1.0", sig=sibling_sig)
    sibling["arch"] = "arm64-v8a"
    return {"app|src|universal": skeleton, "app|src|arm64-v8a": sibling}


def test_empty_universal_skeleton_adopts_populated_sibling_and_carries():
    build, carry, entries = _plan_manifest(_sibling_entries())
    assert build == [], "unchanged app must not rebuild over an empty skeleton"
    assert carry == ["app-arm64-v8a-src-v1.0.apk"]
    assert sorted(entries) == ["app|src|arm64-v8a"], \
        "empty skeleton must be dropped, populated entry kept"


def test_sibling_without_signature_rebuilds_once_and_stamps_pending():
    # Real published state: the arm64 record's source_sig was never stamped
    # (the pending sig sat on the universal skeleton). One rebuild stamps it;
    # the entry is keyed by the sibling arch so the next run can carry.
    build, carry, entries = _plan_manifest(_sibling_entries(sibling_sig=""))
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    assert sorted(entries) == ["app|src|arm64-v8a"]
    assert entries["app|src|arm64-v8a"]["pending_source_sig"] == "sig-1"


def test_merge_prunes_empty_skeleton_and_transfers_pending_sig():
    spec = importlib.util.spec_from_file_location(
        "merge_manifest_for_tests", ROOT / "scripts" / "merge_manifest.py")
    merge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge)
    entries = _sibling_entries(sibling_sig="")
    entries["app|src|universal"]["pending_source_sig"] = "sig-1"
    entries["app|src|universal"]["pending_build_config_sig"] = "cfg-2"
    entries["app|src|arm64-v8a"]["build_config_sig"] = ""
    dropped = merge.prune_empty_skeletons(entries, {"app|src|arm64-v8a"})
    assert dropped == ["app|src|universal"]
    assert entries["app|src|arm64-v8a"]["source_sig"] == "sig-1"
    assert entries["app|src|arm64-v8a"]["build_config_sig"] == "cfg-2"
    # A skeleton with no populated sibling is kept (nothing supersedes it).
    lonely = {"app|src|universal": _entry(apk="", built="", sig="")}
    assert merge.prune_empty_skeletons(lonely) == []
    assert sorted(lonely) == ["app|src|universal"]


def test_build_config_change_triggers_rebuild_and_stamps_pending():
    # Adding/editing a local patch selection (or a new second bundle) must
    # rebuild even when the primary patch source is unchanged; the old
    # signature stays until the build succeeds.
    build, carry, entries = _plan(
        _entry(agnostic=False), store_latest="1.0", current_build_sig="cfg-2")
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    entry = entries["app|src|universal"]
    assert entry["build_config_sig"] == "cfg-1"
    assert entry["pending_build_config_sig"] == "cfg-2"


def test_legacy_entry_with_new_morphe_selection_rebuilds_once():
    # Manifest written before build_config_sig existed + a new
    # patches/<app>-morphe.txt (e.g. cloning JioHotstar): the shipped APK
    # predates the selection, so rebuild once and stamp the signature.
    legacy = _entry(agnostic=False, build_sig="")
    build, carry, entries = _plan(
        legacy, store_latest="1.0", current_build_sig="cfg-2",
        has_morphe_selection=True)
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    assert entries["app|src|universal"]["pending_build_config_sig"] == "cfg-2"


def test_legacy_entry_without_selection_adopts_build_config_sig():
    # No selection file: adopting the new field must not rebuild the whole
    # catalog; the current signature is recorded on carry.
    legacy = _entry(agnostic=False, build_sig="")
    build, carry, entries = _plan(
        legacy, store_latest="1.0", current_build_sig="cfg-2",
        has_morphe_selection=False)
    assert build == []
    assert carry == ["app-universal-src-v1.0.apk"]
    assert entries["app|src|universal"]["build_config_sig"] == "cfg-2"


def test_build_config_signature_hashes_selection_and_second_bundle():
    with tempfile.TemporaryDirectory() as td:
        patches = Path(td)
        (patches / "app-morphe.txt").write_text(
            "+ Clone app {packageName=com.example.morphe}\n")
        planner._build_config_sig_cache.clear()
        with mock.patch.object(planner, "PATCHES_DIR", patches), \
             mock.patch.object(planner, "fetch_repo_signature",
                               lambda user, repo, tag: "bundle-1"):
            sig1 = planner.get_build_config_signature("app", "src")
            planner._build_config_sig_cache.clear()
            (patches / "app-morphe.txt").write_text(
                "+ Clone app {packageName=com.example.other}\n")
            sig2 = planner.get_build_config_signature("app", "src")
        assert sig1 != sig2, "selection content must change the signature"
        assert "morphe-bundle:bundle-1" in sig1
        planner._build_config_sig_cache.clear()



def test_removed_app_entry_is_pruned_not_carried():
    """Removing an app from patch-config must remove it completely: its old
    manifest entry is pruned and its APK is not carried over, so it leaves
    the release instead of being kept forever."""
    removed = _entry(apk="removed-arm64-v8a-src-v3.0.apk", built="3.0")
    removed["app_name"] = "removed"
    removed["arch"] = "arm64-v8a"
    matrix = [{"app_name": "app", "source": "src", "arch": "universal"}]
    manifest = {"entries": {
        "app|src|universal": _entry(),
        "removed|src|arm64-v8a": removed,
    }}
    with mock.patch.object(planner, "load_app_config_version", lambda app: ""), \
         mock.patch.object(planner, "get_source_signature", lambda src: "sig-1"), \
         mock.patch.object(planner, "get_build_config_signature",
                           lambda app, src: "cfg-1"), \
         mock.patch.object(planner, "_has_morphe_selection",
                           lambda app, src: False), \
         mock.patch.object(planner, "fetch_recommended_version",
                           lambda app, src: ""), \
         mock.patch.object(planner, "fetch_latest_app_version",
                           lambda app: "1.0"):
        build, carry, entries = planner.plan_incremental(
            matrix, manifest,
            ["app-universal-src-v1.0.apk", "removed-arm64-v8a-src-v3.0.apk"])
    assert build == []
    assert carry == ["app-universal-src-v1.0.apk"]
    assert set(entries) == {"app|src|universal"}


def test_duplicate_populated_arches_rebuild_once_and_drop_stale_entry():
    # Published x-new state 2026-12-24: universal entry (populated, signed)
    # from the previous run plus the arm64-v8a fallback entry (populated,
    # source_sig never stamped). Even with the source signature unchanged
    # the planner must rebuild once, key the entry by the shipped arch and
    # drop the stale universal entry instead of carrying the duplicate.
    universal = _entry(apk="app-universal-src-v1.0.apk", built="1.0", sig="sig-1")
    arm64 = _entry(apk="app-arm64-v8a-src-v1.0.apk", built="1.0", sig="",
                   build_sig="")
    arm64["arch"] = "arm64-v8a"
    entries = {"app|src|universal": universal, "app|src|arm64-v8a": arm64}
    build, carry, new_entries = _plan_manifest(entries, current_sig="sig-1")
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    assert sorted(new_entries) == ["app|src|arm64-v8a"]
    assert new_entries["app|src|arm64-v8a"]["pending_source_sig"] == "sig-1"


def test_duplicate_populated_arches_both_signed_still_rebuild():
    universal = _entry(apk="app-universal-src-v1.0.apk", built="1.0", sig="sig-1")
    arm64 = _entry(apk="app-arm64-v8a-src-v1.0.apk", built="1.0", sig="sig-1")
    arm64["arch"] = "arm64-v8a"
    entries = {"app|src|universal": universal, "app|src|arm64-v8a": arm64}
    build, carry, new_entries = _plan_manifest(entries, current_sig="sig-1")
    assert build == [{"app_name": "app", "source": "src"}]
    assert carry == []
    assert sorted(new_entries) == ["app|src|universal"]


def test_merge_arch_fallback_supersedes_populated_planned_entry():
    # Exact arch-transition scenario: universal entry exists and is planned
    # for rebuild (pending signatures), but the build falls back to
    # arm64-v8a. The merged manifest must hold ONE entry, keyed by the
    # shipped arch, with the pending signatures finalised -- not the old
    # universal entry beside a signature-less arm64 entry.
    spec = importlib.util.spec_from_file_location(
        "merge_manifest_for_tests", ROOT / "scripts" / "merge_manifest.py")
    merge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge)
    planned = _entry(apk="app-universal-src-v1.0.apk", built="1.0", sig="sig-1")
    planned["pending_source_sig"] = "sig-2"
    planned["pending_build_config_sig"] = "cfg-2"
    with tempfile.TemporaryDirectory() as td:
        cwd = os.getcwd()
        os.chdir(td)
        try:
            Path("new_manifest.json").write_text(json.dumps(
                {"entries": {"app|src|universal": planned}}))
            Path("build_records").mkdir()
            Path("build_records/app__src__arm64-v8a.json").write_text(json.dumps({
                "key": "app|src|arm64-v8a",
                "apk": "app-arm64-v8a-src-v1.0.apk",
                "resolved_version": "1.0",
                "app_name": "app", "source": "src", "arch": "arm64-v8a",
            }))
            assert merge.main() == 0
            manifest = json.loads(Path("manifest.json").read_text())
        finally:
            os.chdir(cwd)
    assert sorted(manifest["entries"]) == ["app|src|arm64-v8a"]
    entry = manifest["entries"]["app|src|arm64-v8a"]
    assert entry["apk"] == "app-arm64-v8a-src-v1.0.apk"
    assert entry["source_sig"] == "sig-2"
    assert entry["build_config_sig"] == "cfg-2"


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
