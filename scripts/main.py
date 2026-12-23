"""
APK Update Pipeline — Orchestrator
"""
import json
import os
import re
import shutil
import sys
import tempfile
import traceback
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_SCRIPTS_DIR = Path(__file__).parent
sys.path.insert(0, str(_SCRIPTS_DIR))

from logger import get_logger
from state_manager import read_state, write_state
from drive_client import DriveClient, DriveError
from mixplorer_site_client import (
    MixplorerSiteClient,
    MixplorerSiteError,
    SiteRelease,
    base_version_tuple,
    strip_beta_suffix,
)
from apk_extractor import extract_apk_info, APKInfo
from apk_renamer import (
    load_rename_map,
    save_rename_map,
    auto_map_folder_name,
    get_display_name,
    finalize_filenames,
    _strip_version_suffix,
)
from release_manager import ReleaseManager, GitHubError
from notifier import Notifier
from changelog_fetcher import fetch_changelog

log = get_logger("main")

GDRIVE_API_KEY = os.environ.get("GDRIVE_API_KEY", "").strip()
GH_TOKEN       = os.environ["GH_TOKEN"]
GH_REPO        = os.environ["GH_REPO"]
ROOT_FOLDER_ID = os.environ.get("GDRIVE_ROOT_FOLDER_ID", "1BfeK39boriHy-9q76eXLLqbCwfV17-Gv")
DEBUG_MODE     = os.environ.get("DEBUG_MODE", "false").lower() == "true"

MANUAL_VERSIONS_FILE = Path("MANUAL_VERSIONS.md")
DESCRIPTIONS_FILE    = Path("config/descriptions.json")

GOOGLE_DRIVE_FOOTER = "*Mirrored from the developer's official Google Drive.*"
WEBSITE_FOOTER      = "*Mirrored from the developer's official MiXplorer website.*"


def load_json(path: Path, default):
    if path.exists():
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            return default
        return json.loads(content)
    return default





def load_manual_overrides() -> dict[str, dict]:
    overrides: dict[str, dict] = {}
    if not MANUAL_VERSIONS_FILE.exists():
        return overrides
    for line in MANUAL_VERSIONS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|") or "|---|" in line:
            continue
        parts = [p.strip() for p in line.strip("|").split("|")]
        if len(parts) < 4:
            continue
        filename, vn, vc = parts[0], parts[1], parts[2]
        arch = parts[3] if len(parts) > 3 else "java"
        if "FILL_ME" in (vn, vc) or not vn or not vc:
            continue
        if "Filename" in filename:
            continue
        overrides[filename] = {"version_name": vn, "version_code": vc, "arch": arch}
    log.info(f"Loaded {len(overrides)} manual override(s)")
    return overrides


def append_pending_overrides(entries: list[dict]) -> None:
    if not entries:
        return
    if not MANUAL_VERSIONS_FILE.exists():
        MANUAL_VERSIONS_FILE.write_text(
            "# Manual Version Overrides\n\n"
            "> Fill in `FILL_ME` cells, then set `STATE.md` to Resumed.\n\n"
            "## Pending\n\n"
            "| Filename | versionName | versionCode | arch | App |\n"
            "|---|---|---|---|---|\n",
            encoding="utf-8",
        )
    content  = MANUAL_VERSIONS_FILE.read_text(encoding="utf-8")
    new_rows = [
        f"| {e['filename']} | FILL_ME | FILL_ME | {e.get('arch', 'java')} | {e['app_name']} |"
        for e in entries
    ]
    lines = content.splitlines()
    for i, line in enumerate(lines):
        if "## Pending" in line:
            for j in range(i, min(i + 6, len(lines))):
                if "|---|" in lines[j]:
                    lines = lines[: j + 1] + new_rows + lines[j + 1:]
                    MANUAL_VERSIONS_FILE.write_text("\n".join(lines), encoding="utf-8")
                    return
    MANUAL_VERSIONS_FILE.write_text(content + "\n" + "\n".join(new_rows) + "\n", encoding="utf-8")


def load_obtainium_urls_from_readme() -> dict[str, str]:
    """
    Parses README.md for the 'Get it on Obtainium' section table.
    Returns a dictionary mapping app names (e.g. 'MiXplorer', 'MiX Archive', 'MiX_Archive')
    to their configured Obtainium redirect URLs.
    """
    readme_path = Path("README.md")
    if not readme_path.exists():
        return {}

    try:
        readme_text = readme_path.read_text(encoding="utf-8")
        urls = {}
        for line in readme_text.splitlines():
            if "|" in line and "obtainium://app" in line:
                parts = line.split("|")
                if len(parts) >= 3:
                    app_col = parts[1]
                    badge_col = parts[2]
                    clean_name = re.sub(r"[^\w\s]", "", app_col).strip()
                    url_match = re.search(r"\]\((https?://[^\)\s]*obtainium[^\)\s]*)\)", badge_col)
                    if url_match:
                        url = url_match.group(1)
                        urls[clean_name] = url
                        urls[clean_name.replace(" ", "_")] = url
        return urls
    except Exception as exc:
        log.warning(f"Could not load Obtainium URLs from README.md: {exc}")
        return {}


def _get_obtainium_url(app_name: str, display_name: str) -> str:
    """
    Return the Obtainium deep link for an app.
    First checks README.md for the exact link.
    If not found in README.md, dynamically generates clean, valid URI percent-encoded JSON configs.
    """
    readme_urls = load_obtainium_urls_from_readme()
    if display_name in readme_urls:
        return readme_urls[display_name]
    if app_name in readme_urls:
        return readme_urls[app_name]

    regex_filter = app_name.split("_")[-1] if "_" in app_name else app_name
    if app_name == "MiXplorer":
        app_id = "com.mixplorer"
    else:
        addon_suffix = app_name.lower().replace("mix_", "")
        app_id = f"com.mixplorer.addon.{addon_suffix}"

    cfg = {
        "id": app_id,
        "url": f"https://github.com/{GH_REPO}",
        "author": "nOneCode4u",
        "name": display_name,
        "additionalSettings": json.dumps({
            "includePrereleases": False,
            "fallbackToOlderReleases": True,
            "filterReleaseTitlesByRegEx": regex_filter,
            "filterReleaseNotesByRegEx": "",
            "verifyLatestTag": False,
            "sortMethodChoice": "date",
            "useLatestAssetDateAsReleaseDate": False,
            "releaseTitleAsVersion": False,
            "trackOnly": False,
            "versionExtractionRegEx": "",
            "matchGroupToUse": "",
            "versionDetection": True,
            "releaseDateAsVersion": False,
            "useVersionCodeAsOSVersion": False,
            "apkFilterRegEx": "",
            "invertAPKFilter": False,
            "autoApkFilterByArch": True,
            "appName": display_name,
            "appAuthor": "nOneCode4u",
            "shizukuPretendToBeGooglePlay": True,
            "allowInsecure": True,
            "exemptFromBackgroundUpdates": False,
            "skipUpdateNotifications": False,
            "refreshBeforeDownload": True,
            "includeZips": False,
            "zippedApkFilterRegEx": ""
        }, separators=(",", ":")),
        "overrideSource": "GitHub",
        "allowIdChange": True
    }
    json_str = json.dumps(cfg, separators=(",", ":"))
    return ("https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/"
            + urllib.parse.quote(json_str, safe=""))


def sync_all_release_obtainium_links(rm, descriptions: dict) -> int:
    """
    Syncs the Obtainium badge links in all GitHub release descriptions
    with the current links defined in README.md.
    Returns the number of releases updated.
    """
    log.info("Syncing Obtainium links in all GitHub release descriptions with README.md...")
    try:
        releases = rm.list_all_releases()
    except Exception as exc:
        log.error(f"Failed to fetch releases for Obtainium link sync: {exc}")
        return 0

    app_mapping = [
        ("MiX_Archive", "MiX Archive"),
        ("MiX_Codecs", "MiX Codecs"),
        ("MiX_Encrypt", "MiX Encrypt"),
        ("MiX_Image", "MiX Image"),
        ("MiX_PDF", "MiX PDF"),
        ("MiX_Tagger", "MiX Tagger"),
        ("MiXplorer", "MiXplorer"),
    ]

    pattern = re.compile(r'\[!\[Get on Obtainium\].*?(?=\r?\n---|\r?\n\r?\n---|\Z)', re.DOTALL)
    updated_count = 0

    for r in releases:
        rel_id = r.get("id")
        tag = r.get("tag_name", "")
        name = r.get("name", tag)
        body = r.get("body", "")

        matched_app_name = None
        matched_display_name = None
        for app_name, display_name in app_mapping:
            if app_name in tag or display_name in name:
                matched_app_name = app_name
                matched_display_name = display_name
                break

        if not matched_app_name:
            continue

        clean_url = _get_obtainium_url(matched_app_name, matched_display_name)
        new_badge_markdown = f"[![Get on Obtainium](https://img.shields.io/badge/Obtainium-Get%20App-7040D4?style=flat-square)]({clean_url})\n\n"

        if pattern.search(body):
            new_body = pattern.sub(new_badge_markdown, body)
            if new_body != body:
                try:
                    rm.update_release_body(rel_id, new_body)
                    log.info(f"Updated Obtainium link in release {name} ({tag})")
                    updated_count += 1
                except Exception as exc:
                    log.error(f"Failed to update release {name} ({tag}): {exc}")

    log.info(f"Obtainium link sync complete. Updated {updated_count} release(s).")
    return updated_count


def _body_is_valid(body: str) -> bool:
    """
    Check that a release body contains all required sections.
    Returns False if any required marker is missing — triggering a body update.
    """
    required_markers = [
        "Obtainium-Get%20App",       # Obtainium badge
        "Mirrored from the developer",  # Footer
    ]
    return all(marker in body for marker in required_markers)


def build_release_body(
    app_name: str,
    version_name: str,
    descriptions: dict,
    changelog: Optional[str],
    source_footer: str = GOOGLE_DRIVE_FOOTER,
) -> str:
    info          = descriptions.get(app_name, {})
    display       = info.get("display_name", get_display_name(app_name))
    icon          = info.get("icon", "📦")
    obtainium_url = _get_obtainium_url(app_name, display)

    if changelog:
        middle = f"### What's New\n\n{changelog}\n\n---\n\n"
    else:
        middle = ""

    return (
        f"## {icon} {display}\n\n"
        f"[![Get on Obtainium](https://img.shields.io/badge/Obtainium-Get%20App-7040D4?style=flat-square)]({obtainium_url})\n\n"
        f"---\n\n"
        f"{middle}"
        f"{source_footer}\n"
    )


def _extract_apks(
    downloaded: list[tuple[Path, str]],
    app_name: str,
    manual_overrides: dict[str, dict],
) -> tuple[list[tuple[Path, APKInfo]], list[str]]:
    apk_infos: list[tuple[Path, APKInfo]] = []
    failed_extractions: list[str] = []

    for path, orig_name in downloaded:
        override = manual_overrides.get(orig_name)
        if override:
            log.info(f"  Manual override applied for {orig_name}")
            info = APKInfo(
                version_name   = override["version_name"],
                version_code   = override["version_code"],
                package_name   = "manual-override",
                arch           = override.get("arch", "java"),
                source_methods = ["manual"],
                confidence     = "manual",
            )
            apk_infos.append((path, info))
            continue
        try:
            info = extract_apk_info(path)
        except Exception as exc:
            log.error(f"  Extraction exception for {orig_name}: {exc}")
            info = None
        if info is None:
            failed_extractions.append(orig_name)
        else:
            apk_infos.append((path, info))

    return apk_infos, failed_extractions


def _publish_apk_release(
    *,
    rm,
    notifier,
    app_name: str,
    version_name: str,
    apk_infos: list[tuple[Path, APKInfo]],
    app_dir: Path,
    descriptions: dict,
    existing: Optional[dict],
    missing: set[str],
    changelog: Optional[str],
    source_footer: str,
    make_latest: str,
    existing_asset_details: Optional[list[dict]] = None,
    replace_superseded: bool = False,
) -> tuple[bool, Optional[dict]]:
    renamed_pairs = finalize_filenames(app_name, apk_infos)
    final_files: list[Path] = []

    for src, new_name in renamed_pairs:
        dst = app_dir / new_name
        if src.resolve() == dst.resolve():
            log.info(f"  Already named correctly: {new_name}")
            final_files.append(dst)
        else:
            try:
                shutil.copy2(src, dst)
            except shutil.SameFileError:
                log.info(f"  Already in place: {new_name}")
            final_files.append(dst)
            log.info(f"  Renamed: {src.name}  →  {new_name}")

    for f in final_files:
        hits = re.findall(r"_v\d+[\.\d]*", f.name)
        if len(hits) > 1:
            log.error(f"  Double version detected in filename: {f.name}")
            write_state("Paused", "Filename validation failure", f.name)
            notifier.critical_error(
                "Double version in filename",
                f"'{f.name}' contains the version twice. Fix config/rename_map.json.",
            )
            return False, None

    display      = descriptions.get(app_name, {}).get("display_name", get_display_name(app_name))
    release_name = f"{display} v{version_name}"
    tag          = f"{app_name}_v{version_name}"
    release_body = build_release_body(
        app_name,
        version_name,
        descriptions,
        changelog,
        source_footer=source_footer,
    )

    if existing:
        release_id = existing["id"]
        log.info(f"  Uploading missing assets to existing release {tag}")
    else:
        release    = rm.create_release(tag, release_name, release_body, make_latest=make_latest)
        release_id = release["id"]

    for file_path in final_files:
        if existing and file_path.name not in missing:
            log.info(f"  Asset already present, skipping: {file_path.name}")
            continue
        try:
            rm.upload_asset(release_id, file_path)
        except Exception as exc:
            log.error(f"  Upload failed for {file_path.name}: {exc}")

    expected = [f.name for f in final_files]
    if not rm.verify_release(release_id, expected):
        notifier.upload_failure(tag, expected)
        return False, None

    if existing and replace_superseded:
        expected_set = set(expected)
        rm.update_release(release_id, body=release_body, make_latest=make_latest)
        superseded = [
            a for a in (existing_asset_details or [])
            if a.get("name") not in expected_set and a.get("id") is not None
        ]
        delete_errors: list[str] = []
        for asset in superseded:
            try:
                rm.delete_release_asset(asset["id"])
                log.info(f"  Removed superseded asset: {asset['name']}")
            except Exception as exc:
                err_msg = f"{asset.get('name')}: {exc}"
                log.error(f"  Failed to delete superseded asset {err_msg}")
                delete_errors.append(err_msg)
        if delete_errors:
            notifier.critical_error(
                f"Cleanup failed: {tag}",
                "New assets were verified, but deleting superseded asset(s) failed:\n"
                + "\n".join(f"- {e}" for e in delete_errors),
            )
            return False, None

    return True, {
        "version_name": version_name,
        "version_code": apk_infos[0][1].version_code,
        "release_tag":  tag,
        "release_id":   release_id,
        "assets":       expected,
        "updated_at":   datetime.now(timezone.utc).isoformat(),
    }


_BUILD_NUM_RE = re.compile(r"_B(\d+)(?:-[A-Za-z0-9_]+)?\.apk$", re.IGNORECASE)


def _max_build_from_names(names) -> Optional[int]:
    builds = []
    for name in names:
        m = _BUILD_NUM_RE.search(name)
        if m:
            builds.append(int(m.group(1)))
    return max(builds) if builds else None


def filter_superseded_site_releases(
    site_releases: list[SiteRelease],
) -> tuple[list[SiteRelease], list[SiteRelease]]:
    """
    Skip beta releases whose base version is equal to or older than an available
    stable release (both share the same tag/title/filename once '-BETA' is stripped).
    Returns (active_releases, skipped_betas).
    """
    stable_bases = [
        base_version_tuple(r.version)
        for r in site_releases
        if r.channel == "stable"
    ]
    if not stable_bases:
        return list(site_releases), []

    max_stable_base = max(stable_bases)
    active: list[SiteRelease] = []
    skipped: list[SiteRelease] = []
    for rel in site_releases:
        if rel.channel == "beta" and base_version_tuple(rel.version) <= max_stable_base:
            skipped.append(rel)
        else:
            active.append(rel)
    return active, skipped


def _expected_site_asset_names(release: SiteRelease) -> Optional[set[str]]:
    """
    Predict standardized filenames (without '-BETA') for fast-skip.
    Returns None if any asset lacks a parsed build number so fast-skip is
    bypassed (avoiding silently skipping unparsed assets).
    """
    public_version = release.public_version
    names: set[str] = set()
    for asset in release.assets:
        if not asset.build:
            return None
        suffix = "" if asset.arch == "java" else f"-{asset.arch}"
        names.add(f"MiXplorer_v{public_version}_B{asset.build}{suffix}.apk")
    return names if names else None


def process_site_release(
    *,
    site_client: MixplorerSiteClient,
    rm,
    notifier,
    site_release: SiteRelease,
    make_latest: str,
    descriptions: dict,
    manual_overrides: dict[str, dict],
    work_dir: Path,
) -> tuple[bool, Optional[dict]]:
    app_name   = "MiXplorer"
    channel    = site_release.channel
    label      = f"{app_name} ({channel})"
    public_ver = site_release.public_version
    tag        = f"{app_name}_v{public_ver}"

    log.info("─" * 50)
    log.info(
        f"Site release: {label}  v{site_release.version} → {tag}  "
        f"(build {site_release.build or 'unknown'})"
    )
    if not site_release.assets:
        msg = f"No APK assets listed for {label} v{site_release.version}"
        log.error(msg)
        notifier.critical_error(label, msg)
        if channel == "stable":
            write_state("Error", "Empty website release", msg)
        return False, None

    log.info(f"Found {len(site_release.assets)} APK(s): {[a.filename for a in site_release.assets]}")

    # Fast-skip before downloading APKs when the release is already complete on GitHub
    existing        = rm.get_release_by_tag(tag)
    existing_assets: set[str] = set()
    existing_details: list[dict] = []
    expected_fast   = _expected_site_asset_names(site_release)
    if existing:
        existing_details = rm.get_release_asset_details(existing["id"])
        existing_assets  = {a["name"] for a in existing_details}

        # Guard against beta overwriting an already-published newer stable build
        # (e.g., if /latest/index.json failed to fetch during this run).
        if channel == "beta":
            existing_max = _max_build_from_names(existing_assets)
            beta_max     = _max_build_from_names(a.filename for a in site_release.assets)
            if existing_max is not None and beta_max is not None and existing_max > beta_max:
                log.info(
                    f"  Skipping {label} v{site_release.version} — existing {tag} already has "
                    f"newer build B{existing_max} > B{beta_max}."
                )
                return True, None

        if expected_fast:
            missing_fast = expected_fast - existing_assets
            if not missing_fast:
                superseded_fast = (
                    [a for a in existing_details if a.get("name") not in expected_fast and a.get("id") is not None]
                    if channel == "stable"
                    else []
                )
                current_body = existing.get("body") or ""
                if _body_is_valid(current_body) and not superseded_fast:
                    log.info(f"  {tag} fully released — skipping download.")
                    return True, None

                changelog = site_release.changelog
                if not changelog and channel == "stable":
                    log.info(f"  {tag}: falling back to XDA/APKMirror changelog fetcher.")
                    changelog = fetch_changelog(None, public_ver, app_name=app_name)
                release_body = build_release_body(
                    app_name,
                    public_ver,
                    descriptions,
                    changelog,
                    source_footer=WEBSITE_FOOTER,
                )
                if superseded_fast:
                    log.info(f"  {tag}: stable assets complete; removing {len(superseded_fast)} superseded asset(s).")
                    rm.update_release(existing["id"], body=release_body, make_latest=make_latest)
                    delete_errors: list[str] = []
                    for asset in superseded_fast:
                        try:
                            rm.delete_release_asset(asset["id"])
                            log.info(f"  Removed superseded asset: {asset['name']}")
                        except Exception as exc:
                            err_msg = f"{asset.get('name')}: {exc}"
                            log.error(f"  Failed to delete superseded asset {err_msg}")
                            delete_errors.append(err_msg)
                    if delete_errors:
                        notifier.critical_error(
                            f"Cleanup failed: {tag}",
                            "Superseded asset deletion failed:\n"
                            + "\n".join(f"- {e}" for e in delete_errors),
                        )
                        return False, None
                    return True, {"version_name": public_ver, "cleaned_superseded": len(superseded_fast)}

                log.info(f"  {tag}: assets complete but body incomplete — will update")
                rm.update_release_body(existing["id"], release_body)
                log.info(f"  {tag}: body restored")
                return True, {"version_name": public_ver, "body_updated": True}

    app_dir = work_dir / f"{app_name}_{channel}"
    app_dir.mkdir(parents=True, exist_ok=True)

    downloaded:       list[tuple[Path, str]] = []
    failed_downloads: list[str]              = []
    failure_reasons:  dict[str, str]         = {}
    arch_by_filename: dict[str, str]         = {a.filename: a.arch for a in site_release.assets}

    for asset in site_release.assets:
        dest = app_dir / asset.filename
        ok, err_reason = site_client.download_asset(asset, dest)
        if ok:
            downloaded.append((dest, asset.filename))
        else:
            failed_downloads.append(asset.filename)
            if err_reason:
                failure_reasons[asset.filename] = err_reason

    if failed_downloads:
        should_pause = channel == "stable"
        notifier.download_failure(
            failed_downloads,
            label,
            source="mixplorer.com",
            reasons=failure_reasons,
            paused=should_pause,
        )
        if should_pause:
            write_state("Paused", "Download failure", f"{label}: {failed_downloads}")
        return False, None

    apk_infos, failed_extractions = _extract_apks(downloaded, app_name, manual_overrides)
    if failed_extractions:
        append_pending_overrides(
            [
                {"filename": f, "app_name": app_name, "arch": arch_by_filename.get(f, "unknown")}
                for f in failed_extractions
            ]
        )
        notifier.extraction_failure(failed_extractions, label)
        if channel == "stable":
            write_state("Paused", "Extraction failure", f"{label}: {failed_extractions}")
        return False, None

    if not apk_infos:
        msg = f"No APKInfo produced for {label} v{site_release.version}"
        log.error(msg)
        notifier.critical_error(label, msg)
        if channel == "stable":
            write_state("Error", "No APKInfo produced", msg)
        return False, None

    # Strip '-BETA' from released tag, title, and APK filenames (per user requirement)
    normalized_infos: list[tuple[Path, APKInfo]] = []
    for path, info in apk_infos:
        clean_vn = strip_beta_suffix(info.version_name)
        if clean_vn != info.version_name:
            info = APKInfo(
                version_name   = clean_vn,
                version_code   = info.version_code,
                package_name   = info.package_name,
                arch           = info.arch,
                source_methods = info.source_methods,
                confidence     = info.confidence,
            )
        normalized_infos.append((path, info))
    apk_infos = normalized_infos

    version_counts     = Counter(i.version_name for _, i in apk_infos)
    primary_version, _ = version_counts.most_common(1)[0]
    if len(version_counts) > 1:
        log.warning(f"Mixed versions in {label}: {dict(version_counts)}. Using majority: {primary_version}")
        apk_infos = [(p, i) for p, i in apk_infos if i.version_name == primary_version]

    version_name = primary_version
    tag          = f"{app_name}_v{version_name}"
    existing     = rm.get_release_by_tag(tag)
    existing_details = []
    missing: set[str] = set()

    if existing:
        existing_details = rm.get_release_asset_details(existing["id"])
        existing_assets  = {a["name"] for a in existing_details}

        if channel == "beta":
            existing_max = _max_build_from_names(existing_assets)
            beta_max     = _max_build_from_names(
                f"MiXplorer_v{version_name}_B{i.version_code}.apk" for _, i in apk_infos
            )
            if existing_max is not None and beta_max is not None and existing_max > beta_max:
                log.info(
                    f"  Skipping {label} v{site_release.version} — existing {tag} already has "
                    f"newer build B{existing_max} > B{beta_max}."
                )
                return True, None

        renamed_preview = finalize_filenames(app_name, apk_infos)
        expected_names  = {new_name for _, new_name in renamed_preview}
        missing         = expected_names - existing_assets

        if not missing:
            superseded = (
                [a for a in existing_details if a.get("name") not in expected_names and a.get("id") is not None]
                if channel == "stable"
                else []
            )
            current_body = existing.get("body") or ""
            if _body_is_valid(current_body) and not superseded:
                log.info(f"  {tag} fully released — nothing to do.")
                return True, None
            log.info(f"  {tag}: assets complete but body/assets need refresh — will update")

    changelog = site_release.changelog
    if not changelog and channel == "stable":
        log.info(f"  {tag}: falling back to XDA/APKMirror changelog fetcher.")
        changelog = fetch_changelog(None, version_name, app_name=app_name)

    if existing and not missing and channel != "stable":
        release_body = build_release_body(
            app_name,
            version_name,
            descriptions,
            changelog,
            source_footer=WEBSITE_FOOTER,
        )
        rm.update_release_body(existing["id"], release_body)
        log.info(f"  {tag}: body restored")
        return True, {"version_name": version_name, "body_updated": True}

    return _publish_apk_release(
        rm=rm,
        notifier=notifier,
        app_name=app_name,
        version_name=version_name,
        apk_infos=apk_infos,
        app_dir=app_dir,
        descriptions=descriptions,
        existing=existing,
        missing=missing,
        changelog=changelog,
        source_footer=WEBSITE_FOOTER,
        make_latest=make_latest,
        existing_asset_details=existing_details,
        replace_superseded=(channel == "stable"),
    )


def process_app(
    *,
    drive, rm, notifier, folder_info, app_name,
    descriptions, manual_overrides, work_dir,
) -> tuple[bool, Optional[dict]]:

    folder_id = folder_info["id"]
    log.info("─" * 50)
    log.info(f"App: {app_name}  (Drive folder: {folder_info['name']})")

    apk_metas = drive.list_apks(folder_id)
    if not apk_metas:
        log.warning(f"No APKs found for {app_name} — skipping.")
        return True, None

    log.info(f"Found {len(apk_metas)} APK(s): {[m['name'] for m in apk_metas]}")

    app_dir = work_dir / app_name
    app_dir.mkdir(parents=True, exist_ok=True)

    downloaded:       list[tuple[Path, dict]] = []
    failed_downloads: list[str]               = []

    for meta in apk_metas:
        dest = app_dir / meta["name"]
        ok   = drive.download_file(meta["id"], dest, expected_md5=meta.get("md5Checksum"))
        if ok:
            downloaded.append((dest, meta))
        else:
            failed_downloads.append(meta["name"])

    if failed_downloads:
        notifier.download_failure(failed_downloads, app_name)
        write_state("Paused", "Download failure", f"{app_name}: {failed_downloads}")
        return False, None

    apk_infos, failed_extractions = _extract_apks(
        [(path, meta["name"]) for path, meta in downloaded],
        app_name,
        manual_overrides,
    )

    if failed_extractions:
        append_pending_overrides(
            [{"filename": f, "app_name": app_name, "arch": "unknown"} for f in failed_extractions]
        )
        notifier.extraction_failure(failed_extractions, app_name)
        write_state("Paused", "Extraction failure", f"{app_name}: {failed_extractions}")
        return False, None

    if not apk_infos:
        log.error(f"No APKInfo produced for {app_name}")
        return False, None

    version_counts     = Counter(i.version_name for _, i in apk_infos)
    primary_version, _ = version_counts.most_common(1)[0]
    if len(version_counts) > 1:
        log.warning(f"Mixed versions in {app_name}: {dict(version_counts)}. Using majority: {primary_version}")
        apk_infos = [(p, i) for p, i in apk_infos if i.version_name == primary_version]

    version_name = primary_version

    # ── Check what actually exists on GitHub right now ──────────────────
    tag          = f"{app_name}_v{version_name}"
    existing     = rm.get_release_by_tag(tag)
    missing      = set()  # assets that need uploading; empty means all

    if existing:
        existing_assets = rm.get_release_assets(existing["id"])
        # Build the expected final filenames so we can compare
        renamed_preview = finalize_filenames(app_name, apk_infos)
        expected_names  = {new_name for _, new_name in renamed_preview}
        missing         = expected_names - existing_assets

        if not missing:
            # Also verify the release description is complete
            current_body = existing.get("body") or ""
            if _body_is_valid(current_body):
                log.info(f"  {app_name} v{version_name} fully released — nothing to do.")
                return True, None
            log.info(f"  {app_name} v{version_name}: assets complete but body incomplete — will update")

        log.info(
            f"  {app_name} v{version_name}: release exists but "
            f"{len(missing)} asset(s) missing — will upload: {missing}"
        )
    else:
        log.info(f"  New version detected: {app_name} v{version_name}")

    # ── Body-only update: no assets missing, just description incomplete ──
    # Skip APK download/extract/rename — just rebuild body and update.
    if existing and not missing:
        changelog     = fetch_changelog(None, version_name, app_name=app_name)
        release_body  = build_release_body(
            app_name,
            version_name,
            descriptions,
            changelog,
            source_footer=GOOGLE_DRIVE_FOOTER,
        )
        rm.update_release_body(existing["id"], release_body)
        log.info(f"  {app_name} v{version_name}: body restored")
        return True, {"version_name": version_name, "body_updated": True}

    changelog = fetch_changelog(None, version_name, app_name=app_name)
    return _publish_apk_release(
        rm=rm,
        notifier=notifier,
        app_name=app_name,
        version_name=version_name,
        apk_infos=apk_infos,
        app_dir=app_dir,
        descriptions=descriptions,
        existing=existing,
        missing=missing,
        changelog=changelog,
        source_footer=GOOGLE_DRIVE_FOOTER,
        make_latest="false",
    )


def main() -> None:
    log.info("=" * 60)
    log.info("APK Update Pipeline — Start")
    log.info(f"  Repository : {GH_REPO}")
    log.info(f"  Debug      : {DEBUG_MODE}")
    log.info("=" * 60)

    state = read_state()
    log.info(f"Workflow state: {state}")
    if state == "Paused":
        log.info("State is Paused — exiting without processing.")
        sys.exit(0)

    rm                = ReleaseManager(GH_TOKEN, GH_REPO)
    notifier          = Notifier(rm)
    descriptions      = load_json(DESCRIPTIONS_FILE, {})
    manual_overrides  = load_manual_overrides()
    rename_map        = load_rename_map()
    site_client       = MixplorerSiteClient()

    results: dict[str, str] = {}
    overall_success = True
    drive_status_note = ""

    with tempfile.TemporaryDirectory(prefix="apk_update_") as tmp:
        work_dir = Path(tmp)

        # ── 1. Official website (mixplorer.com): MiXplorer stable & beta ──────
        site_releases, site_errors = site_client.fetch_releases_independent()
        for err_channel, err_msg in site_errors.items():
            res_key = f"MiXplorer ({err_channel})"
            log.error(f"Cannot fetch {res_key} from mixplorer.com: {err_msg}")
            if err_channel == "stable":
                write_state("Error", f"mixplorer.com {err_channel} fetch failure", err_msg)
            notifier.critical_error(f"Fetching {res_key}", err_msg)
            results[res_key] = "api_error"
            overall_success = False

        site_releases, skipped_betas = filter_superseded_site_releases(site_releases)
        for skipped in skipped_betas:
            log.info(
                f"○ Skipping MiXplorer ({skipped.channel}) v{skipped.version} — "
                f"superseded by stable release sharing v{skipped.public_version}."
            )
            results[f"MiXplorer ({skipped.channel})"] = "no_update"

        if site_releases:
            # All site releases (including beta) are normal GitHub releases
            # (prerelease=False) with '-BETA' stripped from tags, titles, and APK names.
            # Only the highest-sorted release sets make_latest="true".
            latest_sort_key = max(r.sort_key for r in site_releases)
            for site_rel in site_releases:
                res_key = f"MiXplorer ({site_rel.channel})"
                make_latest = "true" if site_rel.sort_key == latest_sort_key else "false"
                try:
                    ok, release_info = process_site_release(
                        site_client      = site_client,
                        rm               = rm,
                        notifier         = notifier,
                        site_release     = site_rel,
                        make_latest      = make_latest,
                        descriptions     = descriptions,
                        manual_overrides = manual_overrides,
                        work_dir         = work_dir,
                    )
                except (MixplorerSiteError, GitHubError) as exc:
                    log.error(f"API error for {res_key}: {exc}")
                    if site_rel.channel == "stable":
                        write_state("Error", f"API error in {res_key}", str(exc))
                    notifier.critical_error(res_key, traceback.format_exc())
                    results[res_key] = "api_error"
                    overall_success  = False
                    continue
                except Exception as exc:
                    log.exception(f"Unexpected error for {res_key}: {exc}")
                    if site_rel.channel == "stable":
                        write_state("Error", f"Unexpected error in {res_key}", str(exc))
                    notifier.critical_error(res_key, traceback.format_exc())
                    results[res_key] = "exception"
                    overall_success  = False
                    continue

                if ok and release_info:
                    results[res_key] = "released"
                    log.info(f"✓ Released: {res_key} v{release_info['version_name']}")
                elif ok:
                    results[res_key] = "no_update"
                    log.info(f"○ No update: {res_key}")
                else:
                    results[res_key] = "failed"
                    overall_success  = False
                    log.error(f"✗ Failed: {res_key}")

        # ── 2. Google Drive: Official add-ons (skip any MiXplorer folder) ─────
        if not GDRIVE_API_KEY:
            log.warning("GDRIVE_API_KEY is not set — skipping Google Drive add-ons.")
            drive_status_note = "  Drive=Skipped(NoKey)"
            app_folders: list[tuple[dict, str]] = []
        else:
            drive = DriveClient(GDRIVE_API_KEY)
            try:
                subfolders = drive.list_subfolders(ROOT_FOLDER_ID)
            except DriveError as exc:
                log.error(f"Cannot list Drive root: {exc}")
                write_state("Error", "Drive API failure", str(exc))
                notifier.critical_error("Listing Drive root folder", str(exc))
                results["Google Drive (add-ons)"] = "api_error"
                overall_success = False
                subfolders = []

            log.info(f"Drive folders found: {[f['name'] for f in subfolders]}")

            app_folders = []
            for folder in subfolders:
                fname       = folder["name"]
                clean_fname = _strip_version_suffix(fname)
                lookup_key  = fname if fname in rename_map else clean_fname

                if lookup_key in rename_map:
                    app_name = rename_map[lookup_key]
                else:
                    app_name = auto_map_folder_name(fname)
                    log.info(f"Auto-mapped: {fname!r} → {app_name!r} (stored as {clean_fname!r})")
                    rename_map[clean_fname] = app_name
                    if clean_fname != fname:
                        rename_map[fname] = app_name
                    save_rename_map(rename_map)
                    notifier.new_app_discovered(fname, app_name)

                if app_name == "MiXplorer":
                    log.info(f"Skipping Drive folder '{fname}' (MiXplorer is mirrored from mixplorer.com).")
                    continue

                app_folders.append((folder, app_name))

            for folder_info, app_name in app_folders:
                try:
                    ok, release_info = process_app(
                        drive             = drive,
                        rm                = rm,
                        notifier          = notifier,
                        folder_info       = folder_info,
                        app_name          = app_name,
                        descriptions      = descriptions,
                        manual_overrides  = manual_overrides,
                        work_dir          = work_dir,
                    )
                except (DriveError, GitHubError) as exc:
                    log.error(f"API error for {app_name}: {exc}")
                    write_state("Error", f"API error in {app_name}", str(exc))
                    notifier.critical_error(app_name, traceback.format_exc())
                    results[app_name] = "api_error"
                    overall_success   = False
                    break
                except Exception as exc:
                    log.exception(f"Unexpected error for {app_name}: {exc}")
                    write_state("Error", f"Unexpected error in {app_name}", str(exc))
                    notifier.critical_error(app_name, traceback.format_exc())
                    results[app_name] = "exception"
                    overall_success   = False
                    break

                if ok and release_info:
                    results[app_name] = "released"
                    log.info(f"✓ Released: {app_name} v{release_info['version_name']}")
                elif ok:
                    results[app_name] = "no_update"
                    log.info(f"○ No update: {app_name}")
                else:
                    results[app_name] = "failed"
                    overall_success   = False
                    log.error(f"✗ Failed: {app_name}")
                    break

    # Automatically sync Obtainium links across all existing GitHub release descriptions with README.md
    try:
        sync_all_release_obtainium_links(rm, descriptions)
    except Exception as exc:
        log.error(f"Failed to sync Obtainium links across releases: {exc}")

    released_n = sum(1 for v in results.values() if v == "released")
    skipped_n  = sum(1 for v in results.values() if v == "no_update")
    failed_n   = sum(1 for v in results.values() if v not in ("released", "no_update"))
    summary    = f"Released={released_n}  Skipped={skipped_n}  Failed={failed_n}{drive_status_note}"

    log.info("=" * 60)
    log.info(f"Pipeline complete — {summary}")
    log.info(f"Results: {results}")
    log.info("=" * 60)

    if overall_success:
        write_state("Running", "Success", summary)

    sys.exit(0 if overall_success else 1)


if __name__ == "__main__":
    main()
