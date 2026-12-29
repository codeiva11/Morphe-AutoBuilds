"""Offline unit tests for scripts/publish_release.py.

Run with: python tests/test_publish_release.py
"""

import importlib.util
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def _load_publish():
    spec = importlib.util.spec_from_file_location(
        "publish_release_for_tests", ROOT / "scripts" / "publish_release.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pub = _load_publish()


def test_compute_plan_carries_over_untouched_and_drops_superseded():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        rebuilt_apk = d / "youtube-universal-morphe-v21.35.448.apk"
        rebuilt_sha = d / "youtube-universal-morphe-v21.35.448.apk.sha256"
        manifest = d / "manifest.json"
        rebuilt_apk.write_bytes(b"new-apk")
        rebuilt_sha.write_text("deadbeef", encoding="utf-8")
        manifest.write_text("{}", encoding="utf-8")

        local = pub.collect_local_assets(d)
        existing = [
            {"name": "youtube-universal-morphe-v21.30.216.apk", "size": 100},
            {"name": "youtube-universal-morphe-v21.30.216.apk.sha256", "size": 65},
            {"name": "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk", "size": 200},
            {"name": "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk.sha256", "size": 65},
            {"name": "manifest.json", "size": 50},
        ]

        kept_local, carry_over, dropped = pub.compute_release_plan(
            existing, local, multi_apps=set()
        )
        assert dropped == []
        assert set(kept_local.keys()) == {
            "youtube-universal-morphe-v21.35.448.apk",
            "youtube-universal-morphe-v21.35.448.apk.sha256",
            "manifest.json",
        }
        assert [a["name"] for a in carry_over] == [
            "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk",
            "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk.sha256",
        ]


def test_compute_plan_cross_arch_fallback_supersedes_old_arch_and_sidecar():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "x-new-arm64-v8a-piko-patches-v12.54.3-prod.01.apk").write_bytes(b"new")
        (d / "x-new-arm64-v8a-piko-patches-v12.54.3-prod.01.apk.sha256").write_text("aa", encoding="utf-8")

        local = pub.collect_local_assets(d)
        existing = [
            {"name": "x-new-universal-piko-patches-v12.53.0-prod.01.apk", "size": 100},
            {"name": "x-new-universal-piko-patches-v12.53.0-prod.01.apk.sha256", "size": 65},
            {"name": "proton-vpn-universal-morphe-patches-v5.22.38.0.apk", "size": 80},
        ]
        _, carry_over, _ = pub.compute_release_plan(existing, local, multi_apps=set())
        assert [a["name"] for a in carry_over] == [
            "proton-vpn-universal-morphe-patches-v5.22.38.0.apk",
        ]


def test_compute_plan_refresh_only_preserves_existing_manifest():
    existing = [
        {"name": "youtube-universal-morphe-v21.35.448.apk", "size": 100},
        {"name": "youtube-universal-morphe-v21.35.448.apk.sha256", "size": 65},
        {"name": "manifest.json", "size": 50},
    ]
    kept_local, carry_over, dropped = pub.compute_release_plan(
        existing, {}, multi_apps=set()
    )
    assert kept_local == {}
    assert dropped == []
    assert [a["name"] for a in carry_over] == [
        "youtube-universal-morphe-v21.35.448.apk",
        "youtube-universal-morphe-v21.35.448.apk.sha256",
        "manifest.json",
    ]


def test_compute_plan_blocks_regression_and_keeps_newer_existing():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "youtube-universal-morphe-v20.26.46.apk").write_bytes(b"old")
        (d / "youtube-universal-morphe-v20.26.46.apk.sha256").write_text("aa", encoding="utf-8")

        local = pub.collect_local_assets(d)
        existing = [
            {"name": "youtube-universal-morphe-v21.35.448.apk", "size": 100},
            {"name": "youtube-universal-morphe-v21.35.448.apk.sha256", "size": 65},
        ]
        kept_local, carry_over, dropped = pub.compute_release_plan(
            existing, local, multi_apps=set()
        )
        assert dropped == ["youtube-universal-morphe-v20.26.46.apk"]
        assert kept_local == {}
        assert [a["name"] for a in carry_over] == [
            "youtube-universal-morphe-v21.35.448.apk",
            "youtube-universal-morphe-v21.35.448.apk.sha256",
        ]


def test_staging_failure_falls_back_without_deleting_release():
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "youtube-universal-morphe-v21.35.448.apk").write_bytes(b"new-apk")
        notes = d / "notes.md"

        with mock.patch.object(
            pub, "fetch_existing_assets",
            return_value=(True, [{"name": "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk", "size": 999}]),
        ), mock.patch.object(
            pub, "download_and_verify_carryover",
            return_value=(False, {}, "simulated download error"),
        ), mock.patch.object(pub, "_delete_release_and_tag") as del_mock, \
             mock.patch.object(pub, "_fallback_inplace_update") as fallback_mock:
            rc = pub.publish_release(
                release="latest",
                assets_dir=d,
                title="Morphe APKs - Test",
                notes_file=notes,
            )
            assert rc == 0
            del_mock.assert_not_called()
            fallback_mock.assert_called_once()


def test_build_release_notes_lists_sorted_unique_assets():
    text = pub.build_release_notes(
        ["b.apk", "a.apk", "b.apk", "manifest.json"],
        header="# Title",
        footer="Footer text",
    )
    assert "- a.apk\n- b.apk\n- manifest.json" in text
    assert text.startswith("# Title\n")
    assert text.strip().endswith("Footer text")


def test_download_verify_rejects_size_mismatch():
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        (stage / "app.apk").write_bytes(b"short")
        assets = [{"name": "app.apk", "size": 9999}]
        with mock.patch.object(
            pub.subprocess, "run",
            return_value=mock.Mock(returncode=0, stdout="", stderr=""),
        ):
            ok, staged, reason = pub.download_and_verify_carryover("latest", assets, stage)
            assert not ok
            assert staged == {}
            assert "size mismatch" in reason


def test_recreate_combines_rebuilt_and_carryover_assets():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        apks_dir = root / "release-apks"
        apks_dir.mkdir()
        (apks_dir / "whatsapp-arm64-v8a-morphe-patches-v2.26.47.82.apk").write_bytes(b"wa-new")
        (apks_dir / "whatsapp-arm64-v8a-morphe-patches-v2.26.47.82.apk.sha256").write_text("aa", encoding="utf-8")
        (apks_dir / "manifest.json").write_text("{}", encoding="utf-8")
        notes = root / "notes.md"

        def fake_download(release, carry_over, stage_dir):
            staged = {}
            for a in carry_over:
                p = stage_dir / a["name"]
                p.write_bytes(b"x" * a["size"])
                staged[a["name"]] = p
            return True, staged, ""

        existing = [
            {"name": "whatsapp-arm64-v8a-morphe-patches-v2.26.46.0.apk", "size": 5},
            {"name": "whatsapp-arm64-v8a-morphe-patches-v2.26.46.0.apk.sha256", "size": 4},
            {"name": "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk", "size": 10},
            {"name": "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk.sha256", "size": 4},
            {"name": "manifest.json", "size": 2},
        ]
        created_cmds = []

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "release", "create"]:
                created_cmds.append(cmd)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(pub, "fetch_existing_assets", return_value=(True, existing)), \
             mock.patch.object(pub, "download_and_verify_carryover", side_effect=fake_download), \
             mock.patch.object(pub, "_delete_release_and_tag") as del_mock, \
             mock.patch.object(pub, "_verify_and_repair_uploads") as verify_mock, \
             mock.patch.object(pub.time, "sleep"), \
             mock.patch.object(pub.subprocess, "run", side_effect=fake_run):
            rc = pub.publish_release(
                release="latest",
                assets_dir=apks_dir,
                title="Morphe APKs - Today",
                target="deadbeef",
                notes_file=notes,
            )
            assert rc == 0
            del_mock.assert_called_once_with("latest")
            verify_mock.assert_called_once()
            expected_names = set(verify_mock.call_args[0][1].keys())
            assert expected_names == {
                "whatsapp-arm64-v8a-morphe-patches-v2.26.47.82.apk",
                "whatsapp-arm64-v8a-morphe-patches-v2.26.47.82.apk.sha256",
                "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk",
                "instagram-arm64-v8a-piko-patches-v456.0.0.53.78.apk.sha256",
                "manifest.json",
            }
            assert "--target" in created_cmds[0] and "deadbeef" in created_cmds[0]
            assert "--latest" in created_cmds[0]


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
