#!/usr/bin/env python3
"""Merge per-build records into the final manifest.json before uploading.

Inputs:
  - new_manifest.json      (planning-time manifest, has all entries with old apk
                            filenames as fallback for carry-overs)
  - build_records/*.json   (one record per built APK, written by record_build.py)

Output:
  - manifest.json          (final manifest to attach to the release)
"""
import json
import sys
from pathlib import Path


def _multi_arch_pairs() -> set:
    """(app, source) pairs arch-config.json plans for more than one arch.

    Those pairs legitimately ship one APK per arch, so a build record for
    one arch must never supersede a populated sibling entry for another.
    Pairs absent from arch-config.json are planned as a single arch
    (default 'universal'); when their build falls back to another arch,
    the shipped APK replaces the planned arch's entry.
    """
    for candidate in (Path("arch-config.json"),
                      Path(__file__).resolve().parent.parent / "arch-config.json"):
        try:
            config = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        pairs = set()
        for item in config if isinstance(config, list) else []:
            if isinstance(item, dict) and len(item.get("arches") or []) > 1:
                pairs.add((item.get("app_name", ""), item.get("source", "")))
        return pairs
    return set()


def prune_empty_skeletons(entries: dict, merged_keys=()) -> list:
    """Drop entries superseded by a sibling built under a different arch.

    The planner keys entries by the arch from arch-config.json (default
    'universal'), but a build can fall back to an arch-specific APK whose
    record lands under a different arch (e.g. 'arm64-v8a'). Two shapes:

    - Empty skeleton: the planned arch never shipped; the skeleton stays
      empty forever and forces a rebuild on every run.
    - Populated planned entry: the planned arch shipped in an earlier run,
      this run planned a rebuild of it (so it carries pending signatures)
      but the build fell back to another arch. Keeping both entries leaves
      a duplicate in the manifest/release, and the new entry -- created
      fresh by the merge -- has an empty source_sig, so the planner
      rebuilds the app on every run (x-new, 2026-12-24: universal entry
      from 2026-12-23 plus a new arm64-v8a entry with no signature).

    In both shapes the entry built in this run is the one that ships, so
    the superseded entry is removed and its pending signatures are
    transferred to the built sibling first, finalising the signature the
    build was planned with. A populated sibling is only superseded when
    it was planned for rebuild this run (pending signature present) and
    the pair is not an explicit multi-arch pair; a sibling that also
    built this run is never dropped.
    Returns the dropped keys.
    """
    merged = set(merged_keys)
    multi_arch = _multi_arch_pairs()
    dropped = []
    for key in sorted(entries):
        if key in merged:
            continue
        entry = entries[key]
        prefix = key.rsplit("|", 1)[0] + "|"
        siblings = [k for k in sorted(entries)
                    if k != key and k.startswith(prefix) and entries[k].get("apk")]
        if not siblings:
            continue
        is_skeleton = not entry.get("apk") and not entry.get("built_version")
        pending = entry.get("pending_source_sig", "")
        pending_build = entry.get("pending_build_config_sig", "")
        if not is_skeleton:
            # Populated entry: supersede only on an arch-fallback rebuild
            # of a single-arch pair (see docstring).
            pair = (entry.get("app_name", ""), entry.get("source", ""))
            if pair in multi_arch or not (pending or pending_build):
                continue
            if not any(k in merged for k in siblings):
                continue
        for sib_key in siblings:
            sib = entries[sib_key]
            if sib_key not in merged:
                continue
            moved = False
            if pending and sib.get("source_sig") != pending:
                sib["source_sig"] = pending
                print(f"  transferred pending_source_sig {key} -> {sib_key}")
                moved = True
            if pending_build and sib.get("build_config_sig") != pending_build:
                sib["build_config_sig"] = pending_build
                print(f"  transferred pending_build_config_sig {key} -> {sib_key}")
                moved = True
            if moved:
                break
        dropped.append(key)
    for key in dropped:
        del entries[key]
        print(f"  dropped superseded manifest entry {key}")
    return dropped


def main() -> int:
    new_manifest_path = Path("new_manifest.json")
    if not new_manifest_path.exists():
        print("No new_manifest.json found; nothing to merge")
        return 0

    with new_manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    entries = manifest.setdefault("entries", {})
    merged_keys = set()

    rec_dir = Path("build_records")
    if rec_dir.exists():
        for rec_file in sorted(rec_dir.rglob("*.json")):
            try:
                with rec_file.open("r", encoding="utf-8") as f:
                    rec = json.load(f)
            except Exception as e:
                print(f"  skip bad record {rec_file}: {e}")
                continue
            key = rec.get("key")
            apk = rec.get("apk", "")
            # resolved_version is the version actually embedded in the built APK
            # filename (extracted by record_build.py). Propagate it as
            # 'built_version' so check_app_updates.py can detect on the next run
            # when a newer app version becomes available, even for apps whose
            # config 'version' is empty (meaning "latest at build time").
            resolved_version = (rec.get("resolved_version") or "").strip()
            if not key:
                continue
            entry = entries.get(key)
            if not entry:
                # Record exists but planning didn't list this combo; create it.
                entry = {
                    "app_name": rec.get("app_name", ""),
                    "source": rec.get("source", ""),
                    "arch": rec.get("arch", "universal"),
                    "config_version": "",
                    "source_sig": "",
                    "build_config_sig": "",
                    "apk": "",
                    "built_version": "",
                }
                entries[key] = entry
            if apk:
                entry["apk"] = apk
            if resolved_version:
                entry["built_version"] = resolved_version
            if "version_agnostic" in rec:
                entry["version_agnostic"] = bool(rec.get("version_agnostic"))
            if rec.get("version_mode"):
                entry["version_mode"] = rec["version_mode"]
            # Promote pending_source_sig -> source_sig now that the build
            # succeeded.  The planner deliberately keeps the OLD source_sig
            # for rebuild entries so that a failed build doesn't "consume"
            # the signature change.  Only a successful build (= this code
            # path) finalises the new signature.
            pending_sig = entry.get("pending_source_sig", "")
            if pending_sig:
                entry["source_sig"] = pending_sig
                del entry["pending_source_sig"]
            pending_build_sig = entry.get("pending_build_config_sig", "")
            if pending_build_sig:
                entry["build_config_sig"] = pending_build_sig
                del entry["pending_build_config_sig"]
            merged_keys.add(key)
            print(f"  merged {key} -> apk={apk!r} built_version={resolved_version!r}")
    prune_empty_skeletons(entries, merged_keys)
    # Clean up leftover pending_source_sig for entries whose build never
    # completed (no build record).  The OLD source_sig stays in place so the
    # next planner run will detect the difference and retry.
    for entry in entries.values():
        entry.pop("pending_source_sig", None)
        entry.pop("pending_build_config_sig", None)

    with open("manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    print(f"Wrote manifest.json with {len(entries)} entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
