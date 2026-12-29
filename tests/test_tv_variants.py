"""Offline tests for Android TV variant isolation and Prime Video TV version parsing.

Run with: python tests/test_tv_variants.py
"""

import importlib.util
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from src import apkmirror, downloader, utils  # noqa: E402


def _load_planner():
    spec = importlib.util.spec_from_file_location(
        "check_app_updates_for_tv_tests", ROOT / "scripts" / "check_app_updates.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_jiohotstar_tv_restricts_mirrors_to_apkmirror():
    assert downloader.allowed_mirrors("jiohotstar-tv") == {"apkmirror"}
    assert downloader.download_platform(
        "jiohotstar-tv", "apkpure", "cli.jar", "patches.mpp"
    ) == (None, None, [])


def test_planner_filters_targets_by_form_factor():
    planner = _load_planner()
    patches_json = {
        "patches": [
            {
                "name": "Aapam Extended Settings",
                "compatiblePackages": [
                    {
                        "packageName": "in.startv.hotstar",
                        "formFactor": "TV",
                        "targets": [
                            {"version": "26.11.23.1", "isExperimental": False},
                            {"version": "26.12.07.0", "isExperimental": False},
                        ],
                    }
                ],
            },
            {
                "name": "Auto-mute live ads",
                "compatiblePackages": [
                    {
                        "packageName": "in.startv.hotstar",
                        "formFactor": "MOBILE",
                        "targets": [
                            {"version": "26.12.07.1", "isExperimental": False},
                        ],
                    }
                ],
            },
        ]
    }
    assert (
        planner._pick_recommended_target(patches_json, "in.startv.hotstar", form_factor="TV")
        == "26.12.07.0"
    )
    assert (
        planner._pick_recommended_target(patches_json, "in.startv.hotstar", form_factor="MOBILE")
        == "26.12.07.1"
    )


def test_downloader_filters_candidates_by_form_factor():
    doc = {
        "patches": [
            {
                "compatiblePackages": [
                    {
                        "packageName": "in.startv.hotstar",
                        "formFactor": "TV",
                        "targets": [{"version": "26.12.07.0"}, {"version": "26.11.23.1"}],
                    },
                    {
                        "packageName": "in.startv.hotstar",
                        "formFactor": "MOBILE",
                        "targets": [{"version": "26.12.07.1"}],
                    },
                ]
            }
        ]
    }
    with mock.patch.object(utils, "fetch_json", lambda url: doc):
        filtered = downloader.filter_versions_by_form_factor(
            "jiohotstar-tv", "aapam", ["26.12.07.1", "26.12.07.0", "26.11.23.1"]
        )
    assert filtered == ["26.12.07.0", "26.11.23.1"]


def test_downloader_recovers_tv_versions_omitted_from_cli_candidates():
    zee5_doc = {
        "patches": [
            {
                "compatiblePackages": [
                    {
                        "packageName": "com.graymatrix.did",
                        "formFactor": "TV",
                        "targets": [{"version": "5.83.2"}, {"version": "5.92.4"}],
                    },
                    {
                        "packageName": "com.graymatrix.did",
                        "formFactor": "MOBILE",
                        "targets": [{"version": "39.64.5"}],
                    },
                ]
            }
        ]
    }
    with mock.patch.object(utils, "fetch_json", lambda url: zee5_doc):
        resolved = downloader.filter_versions_by_form_factor(
            "zee5-tv", "morphe", ["39.64.5"]
        )
    assert resolved == ["5.92.4", "5.83.2"]

    hotstar_doc = {
        "patches": [
            {
                "compatiblePackages": [
                    {
                        "packageName": "in.startv.hotstar",
                        "formFactor": "TV",
                        "targets": [{"version": "26.11.23.1"}, {"version": "26.12.07.0"}],
                    }
                ]
            }
        ]
    }
    with mock.patch.object(utils, "fetch_json", lambda url: hotstar_doc):
        merged = downloader.filter_versions_by_form_factor(
            "jiohotstar-tv", "morphe", ["26.11.23.1"]
        )
    assert merged == ["26.12.07.0", "26.11.23.1"]


def test_ensure_usable_apk_accepts_prime_video_tv_allabis():
    with tempfile.TemporaryDirectory() as td:
        for name in (
            "com.amazon.amazonvideo.livingroom_6.24.15+v16.0.1.422-allAbis_apkpure.zip",
            "Prime Video Android TV_6.24.15_APKPure.xapk",
        ):
            p = Path(td) / name
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("AndroidManifest.xml", b"dummy")
            assert utils.ensure_usable_apk(p, "prime-video-tv", "6.24.15+v16.0.1.422-allAbis") == p


def test_apkmirror_scrape_matches_prime_video_tv_slug_without_plus():
    from bs4 import BeautifulSoup

    html = (
        '<a href="/apk/amazon-mobile-llc/prime-video-android-tv/'
        'prime-video-android-tv-6-24-15v16-0-1-422-allabis-release/">'
        "Prime Video (Android TV) 6.24.15+v16.0.1.422-allAbis</a>"
    )
    soup = BeautifulSoup(html, "html.parser")
    cfg = {
        "org": "amazon-mobile-llc",
        "name": "prime-video-android-tv",
        "package": "com.amazon.amazonvideo.livingroom",
    }
    matched = apkmirror._scrape_release_url_from_soup(
        soup, "6.24.15+v16.0.1.422-allAbis", cfg
    )
    assert matched == (
        "https://www.apkmirror.com/apk/amazon-mobile-llc/prime-video-android-tv/"
        "prime-video-android-tv-6-24-15v16-0-1-422-allabis-release/"
    )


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
