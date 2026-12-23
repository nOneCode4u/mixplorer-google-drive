"""
Official MiXplorer website client (https://mixplorer.com/#download).

The homepage HTML contains empty placeholders populated client-side by
/js/main.js from:
  • Stable metadata & changelog : https://mixplorer.com/latest/index.json
  • Stable APK downloads        : https://mixplorer.com/latest/download.php?n=<file>&h=<crc32hex>
    (direct /latest/<file>.apk silently redirects to index.json with HTTP 200!)
  • Beta APK listing (PHP HTML) : https://mixplorer.com/beta/
  • Beta changelog              : https://mixplorer.com/beta/Changelog.txt
"""
from __future__ import annotations

import hashlib
import re
import time
import urllib.parse
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests
from bs4 import BeautifulSoup

from logger import get_logger

log = get_logger(__name__)

BASE_URL = "https://mixplorer.com"
LATEST_INDEX_URL = f"{BASE_URL}/latest/index.json"
LATEST_DOWNLOAD_URL = f"{BASE_URL}/latest/download.php"
BETA_INDEX_URL = f"{BASE_URL}/beta/"
BETA_CHANGELOG_URL = f"{BASE_URL}/beta/Changelog.txt"

_MAX_RETRIES = 3
_RETRY_DELAYS = (30, 60, 120)
_META_TIMEOUT = 30
_DOWNLOAD_TIMEOUT = 180

_ZIP_MAGIC = b"PK\x03\x04"

# Matches e.g. MiXplorer_v6.72.3_B26122110.apk
_STABLE_FILENAME_RE = re.compile(
    r"^MiXplorer_v([0-9][0-9A-Za-z.\-]*)_B([0-9]+)\.apk$",
    re.IGNORECASE,
)

# Matches version + build in beta/stable filenames, e.g. v6.72.3-BETA_B26122012-arm64.apk
_VERSION_BUILD_RE = re.compile(
    r"_v([0-9][0-9A-Za-z.\-]*)_B([0-9]+)(?:-[A-Za-z0-9_]+)?\.apk$",
    re.IGNORECASE,
)

# Matches changelog headers like "B26122110-v6.72.3:", "v6.72.3:", "6.72.3-BETA:"
_CHANGELOG_HEADER_RE = re.compile(
    r"^(?:B\d+-)?v?([0-9][0-9A-Za-z.\-]*):\s*$",
    re.IGNORECASE,
)

# Strips trailing pre-release channel suffixes when matching beta changelogs
_CHANNEL_SUFFIX_RE = re.compile(r"-(?:BETA|ALPHA|RC\d*)$", re.IGNORECASE)
_BETA_SUFFIX_RE = re.compile(r"-BETA$", re.IGNORECASE)

_LEADING_BULLET_RE = re.compile(r"^[•\-\*·▪▸➤→\u2022]\s*")


def strip_beta_suffix(version_name: str) -> str:
    """Remove a trailing '-BETA' suffix (case-insensitive) for public release tags/titles/filenames."""
    return _BETA_SUFFIX_RE.sub("", version_name.strip())


def base_version_tuple(version_name: str) -> tuple[int, ...]:
    """Return numeric version tuple ignoring trailing channel suffixes (e.g. '-BETA')."""
    return _numeric_version_tuple(version_name)


class MixplorerSiteError(RuntimeError):
    """Raised when mixplorer.com returns an unrecoverable error or invalid data."""


class _NonRetryableDownloadError(MixplorerSiteError):
    """Raised for deterministic HTTP 4xx or validation failures that should not be retried."""


@dataclass(frozen=True)
class SiteAsset:
    filename: str
    url: str
    build: Optional[str]
    arch: str
    md5: Optional[str] = None
    sha1: Optional[str] = None


@dataclass(frozen=True)
class SiteRelease:
    channel: str  # "stable" | "beta"
    version: str
    build: Optional[str]
    assets: list[SiteAsset]
    changelog: Optional[str]
    sort_key: tuple[tuple[int, ...], int, int]

    @property
    def public_version(self) -> str:
        """Version string used in GitHub release tag, title, and uploaded APK filenames."""
        return strip_beta_suffix(self.version)


def compute_crc32_hex(filename: str) -> str:
    """
    Compute the lowercase, unpadded CRC32b hex hash expected by
    /latest/download.php?n=<file>&h=<hash>.

    Matches mixplorer.com/js/main.js:
      crcHex = (crc32(filename + ".MiXplorer") >>> 0).toString(16)
    """
    payload = f"{filename}.MiXplorer".encode("utf-8")
    crc_int = zlib.crc32(payload) & 0xFFFFFFFF
    return format(crc_int, "x")


def build_stable_download_url(filename: str) -> str:
    crc_hex = compute_crc32_hex(filename)
    return (
        f"{LATEST_DOWNLOAD_URL}"
        f"?n={urllib.parse.quote(filename, safe='')}"
        f"&h={urllib.parse.quote(crc_hex, safe='')}"
    )


def infer_arch_from_filename(filename: str) -> str:
    """Infer standardized architecture label matching apk_extractor.py."""
    lower = filename.lower()
    if "-arm64" in lower:
        return "arm64"
    if "-arm" in lower:
        return "arm"
    if "-x64" in lower or "-x86_64" in lower:
        return "x64"
    if "-x86" in lower:
        return "x86"
    return "universal"


def _parse_build_from_filename(filename: str) -> Optional[str]:
    m = _VERSION_BUILD_RE.search(filename)
    return m.group(2) if m else None


def _parse_version_from_filename(filename: str) -> Optional[str]:
    m = _VERSION_BUILD_RE.search(filename)
    return m.group(1) if m else None


def _numeric_version_tuple(version_name: str) -> tuple[int, ...]:
    base = _CHANNEL_SUFFIX_RE.sub("", version_name.strip())
    parts: list[int] = []
    for token in re.split(r"[^0-9]+", base):
        if token:
            parts.append(int(token))
    if not parts:
        log.warning(f"Could not parse numeric version from {version_name!r} — sorting as (0,)")
        return (0,)
    return tuple(parts)


def make_sort_key(version_name: str, channel: str, build: Optional[str]) -> tuple[tuple[int, ...], int, int]:
    """
    Sort oldest-first: (numeric_version, is_stable, universal_build).

    Examples:
      6.72.3-BETA (build 26122010) -> ((6, 72, 3), 0, 26122010)
      6.72.3      (build 26122110) -> ((6, 72, 3), 1, 26122110)
      6.72.4-BETA (build 26122510) -> ((6, 72, 4), 0, 26122510)
    """
    is_stable = 1 if channel == "stable" else 0
    if build is None:
        build_int = 0
    else:
        try:
            build_int = int(build)
        except ValueError:
            log.warning(f"Could not parse numeric build from {build!r} ({version_name}) — sorting as 0")
            build_int = 0
    return (_numeric_version_tuple(version_name), is_stable, build_int)


def _extract_changelog_section(lines: list[str], match_mode: str, target_exact: str, target_base: str) -> Optional[str]:
    collecting = False
    bullets: list[str] = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        header_match = _CHANGELOG_HEADER_RE.match(line)
        if header_match:
            if collecting:
                break
            hdr_ver = header_match.group(1).strip().lower()
            hdr_base = _CHANNEL_SUFFIX_RE.sub("", hdr_ver)
            if match_mode == "exact":
                matched = hdr_ver == target_exact
            else:
                matched = hdr_ver == target_base or hdr_base == target_base
            if matched:
                collecting = True
            continue

        if collecting:
            cleaned = _LEADING_BULLET_RE.sub("", line).strip()
            if cleaned:
                bullets.append(f"- {cleaned}")

    return "\n".join(bullets) if bullets else None


def parse_version_changelog(lines: list[str], version_name: str) -> Optional[str]:
    """
    Extract ONLY the bullet items belonging to *version_name*.

    Two-pass matching prefers an exact version header (e.g. '6.72.3-BETA:')
    before falling back to a channel-stripped base version header (e.g.
    'v6.72.3:' in /beta/Changelog.txt for '6.72.3-BETA'). Stops immediately
    at the next version header so history from other versions is never included.
    """
    if not lines or not version_name:
        return None

    target_exact = version_name.strip().lower().lstrip("v")
    target_base = _CHANNEL_SUFFIX_RE.sub("", target_exact)

    exact = _extract_changelog_section(lines, "exact", target_exact, target_base)
    if exact:
        return exact
    if target_base != target_exact:
        return _extract_changelog_section(lines, "base", target_exact, target_base)
    return None


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MixplorerSiteError(f"Invalid or missing '{field_name}' in /latest/index.json: {value!r}")
    return value.strip()


def resolve_stable_release(index_data: dict) -> SiteRelease:
    """Parse /latest/index.json payload into a SiteRelease."""
    mix = index_data.get("MiX") if isinstance(index_data, dict) else None
    if not isinstance(mix, dict):
        raise MixplorerSiteError("Missing 'MiX' object in /latest/index.json")

    version = _require_non_empty_str(mix.get("version"), "version")
    primary_filename = _require_non_empty_str(mix.get("filename"), "filename")
    raw_build = mix.get("build")

    raw_filenames = mix.get("filenames")
    if raw_filenames is not None:
        if not isinstance(raw_filenames, list):
            raise MixplorerSiteError(f"Invalid 'filenames' field in /latest/index.json: {raw_filenames!r}")
        filenames = [f.strip() for f in raw_filenames if isinstance(f, str) and f.strip()]
        if not filenames:
            raise MixplorerSiteError("Empty or invalid 'filenames' list in /latest/index.json")
        if len(filenames) != len(raw_filenames):
            log.warning(
                f"Ignored {len(raw_filenames) - len(filenames)} invalid entry/entries in MiX.filenames"
            )
    else:
        m = _STABLE_FILENAME_RE.match(primary_filename)
        if m:
            if raw_build is not None:
                try:
                    build_int = int(raw_build)
                except (ValueError, TypeError) as exc:
                    raise MixplorerSiteError(
                        f"Invalid non-numeric 'build' in /latest/index.json: {raw_build!r}"
                    ) from exc
            else:
                build_int = int(m.group(2))
            filenames = [
                f"MiXplorer_v{version}_B{build_int}.apk",
                f"MiXplorer_v{version}_B{build_int + 1}-arm.apk",
                f"MiXplorer_v{version}_B{build_int + 2}-arm64.apk",
                f"MiXplorer_v{version}_B{build_int + 3}-x86.apk",
                f"MiXplorer_v{version}_B{build_int + 4}-x64.apk",
            ]
            log.info(
                f"MiX.filenames absent in index.json — derived {len(filenames)} "
                f"architecture filenames from build {build_int}."
            )
        else:
            log.warning(
                f"MiX.filenames absent and primary filename {primary_filename!r} did not match "
                "stable pattern — using single filename only."
            )
            filenames = [primary_filename]

    checksums = mix.get("checksums")
    if isinstance(checksums, dict):
        raw_md5 = checksums.get("md5")
        raw_sha1 = checksums.get("sha-1")
        univ_md5 = raw_md5.strip().lower() if isinstance(raw_md5, str) and raw_md5.strip() else None
        univ_sha1 = raw_sha1.strip().lower() if isinstance(raw_sha1, str) and raw_sha1.strip() else None
    else:
        univ_md5 = None
        univ_sha1 = None

    if not univ_md5 and not univ_sha1:
        log.warning(
            f"No checksums (md5/sha-1) published in index.json for {primary_filename} — "
            "primary APK hash verification will be skipped (ZIP integrity still verified)."
        )

    assets: list[SiteAsset] = []
    for fname in filenames:
        arch = infer_arch_from_filename(fname)
        is_primary = fname == primary_filename or (
            arch == "universal" and len(filenames) == 1
        )
        assets.append(
            SiteAsset(
                filename=fname,
                url=build_stable_download_url(fname),
                build=_parse_build_from_filename(fname),
                arch=arch,
                md5=univ_md5 if is_primary else None,
                sha1=univ_sha1 if is_primary else None,
            )
        )

    if not assets:
        raise MixplorerSiteError("No assets resolved from /latest/index.json")

    changelog_lines = mix.get("changelog")
    changelog = (
        parse_version_changelog([str(x) for x in changelog_lines], version)
        if isinstance(changelog_lines, list)
        else None
    )
    if not changelog:
        log.warning(f"No changelog entry matched v{version} in /latest/index.json.")

    if raw_build is not None:
        try:
            build_str: Optional[str] = str(int(raw_build))
        except (ValueError, TypeError) as exc:
            raise MixplorerSiteError(
                f"Invalid non-numeric 'build' in /latest/index.json: {raw_build!r}"
            ) from exc
    else:
        build_str = _parse_build_from_filename(primary_filename)

    return SiteRelease(
        channel="stable",
        version=version,
        build=build_str,
        assets=assets,
        changelog=changelog,
        sort_key=make_sort_key(version, "stable", build_str),
    )


def parse_beta_html(
    html: str,
    changelog_txt: Optional[str] = None,
    page_url: str = BETA_INDEX_URL,
) -> Optional[SiteRelease]:
    """
    Parse server-rendered /beta/ HTML (and optional /beta/Changelog.txt)
    into a SiteRelease.

    Returns None ONLY when the expected container is present and legitimately
    has zero APK links (no active beta). Raises MixplorerSiteError when the
    container is missing (DOM change/challenge page) or APK filenames cannot
    be parsed.
    """
    soup = BeautifulSoup(html, "html.parser")
    downloads_container = soup.select_one(".download-buttons-group.beta-downloads") or soup.select_one(
        ".release-card.beta-card"
    )
    if downloads_container is None:
        raise MixplorerSiteError(
            "Beta page missing expected container (.download-buttons-group.beta-downloads / .release-card.beta-card)"
        )

    discovered: list[tuple[str, str, Optional[str], Optional[str]]] = []
    seen_filenames: set[str] = set()

    for link in downloads_container.find_all("a", href=True):
        href = link["href"].strip()
        if not href:
            continue
        parsed = urllib.parse.urlparse(href)
        path_name = Path(urllib.parse.unquote(parsed.path)).name
        if not path_name.lower().endswith(".apk"):
            continue
        if path_name in seen_filenames:
            continue
        seen_filenames.add(path_name)
        full_url = urllib.parse.urljoin(page_url, href)
        discovered.append(
            (
                path_name,
                full_url,
                _parse_version_from_filename(path_name),
                _parse_build_from_filename(path_name),
            )
        )

    if not discovered:
        log.info("No active beta APK links found on /beta/ — skipping beta.")
        return None

    versions = [v for _, _, v, _ in discovered if v]
    if not versions:
        raise MixplorerSiteError(
            f"Could not parse version from any beta APK filename: {[d[0] for d in discovered]}"
        )

    version_counts = Counter(versions)
    primary_version, _ = version_counts.most_common(1)[0]
    if len(version_counts) > 1:
        log.warning(
            f"Mixed beta versions on /beta/: {dict(version_counts)}. Using majority: {primary_version}"
        )
        discovered = [d for d in discovered if d[2] == primary_version]

    assets: list[SiteAsset] = []
    universal_build: Optional[str] = None
    for fname, full_url, _, build in discovered:
        arch = infer_arch_from_filename(fname)
        if arch == "universal" and build is not None:
            universal_build = build
        assets.append(
            SiteAsset(
                filename=fname,
                url=full_url,
                build=build,
                arch=arch,
            )
        )

    if universal_build is None:
        builds = [int(a.build) for a in assets if a.build and a.build.isdigit()]
        universal_build = str(min(builds)) if builds else None

    changelog: Optional[str] = None
    if changelog_txt:
        changelog = parse_version_changelog(changelog_txt.splitlines(), primary_version)
        if not changelog:
            log.warning(
                f"/beta/Changelog.txt did not match v{primary_version} — falling back to /beta/ HTML changelog box."
            )

    if not changelog:
        changelog_box = soup.select_one(".release-card.beta-card .changelog-box") or soup.select_one(
            ".changelog-box"
        )
        if changelog_box is not None:
            li_lines = [li.get_text(" ", strip=True) for li in changelog_box.find_all("li")]
            changelog = parse_version_changelog(li_lines, primary_version)
        if not changelog:
            log.warning(f"No beta changelog matched v{primary_version} in Changelog.txt or HTML.")

    return SiteRelease(
        channel="beta",
        version=primary_version,
        build=universal_build,
        assets=assets,
        changelog=changelog,
        sort_key=make_sort_key(primary_version, "beta", universal_build),
    )


def _is_permanent_http_error(exc: requests.RequestException) -> bool:
    resp = getattr(exc, "response", None)
    if resp is None:
        return False
    status = resp.status_code
    return 400 <= status < 500 and status not in (408, 429)


def _verify_zip_integrity(path: Path, filename: str) -> None:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            bad_entry = zf.testzip()
            if bad_entry is not None:
                raise _NonRetryableDownloadError(
                    f"Corrupt ZIP entry '{bad_entry}' in {filename}"
                )
    except zipfile.BadZipFile as exc:
        raise _NonRetryableDownloadError(f"Invalid/truncated APK ZIP archive {filename}: {exc}") from exc


class MixplorerSiteClient:
    def __init__(self, session: Optional[requests.Session] = None) -> None:
        self._session = session or requests.Session()
        self._session.headers.setdefault("User-Agent", "APK-Mirror-Bot/1.0 (GitHub Actions)")

    def _get(
        self,
        url: str,
        *,
        allow_404: bool = False,
        timeout: int = _META_TIMEOUT,
    ) -> Optional[requests.Response]:
        for attempt in range(_MAX_RETRIES):
            try:
                resp = self._session.get(url, timeout=timeout, allow_redirects=True)
                if allow_404 and resp.status_code == 404:
                    return None
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                if _is_permanent_http_error(exc):
                    raise MixplorerSiteError(f"Permanent HTTP error fetching {url}: {exc}") from exc
                log.warning(
                    f"mixplorer.com request error ({url}, attempt {attempt + 1}/{_MAX_RETRIES}): {exc}"
                )
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(_RETRY_DELAYS[attempt])
                else:
                    raise MixplorerSiteError(
                        f"Failed to fetch {url} after {_MAX_RETRIES} attempts: {exc}"
                    ) from exc
        raise MixplorerSiteError("Unreachable")

    def fetch_stable_release(self) -> SiteRelease:
        resp = self._get(f"{LATEST_INDEX_URL}?_t={int(time.time())}")
        assert resp is not None
        try:
            data = resp.json()
        except ValueError as exc:
            raise MixplorerSiteError(f"Invalid JSON from {LATEST_INDEX_URL}: {exc}") from exc
        return resolve_stable_release(data)

    def fetch_beta_release(self) -> Optional[SiteRelease]:
        ts = int(time.time())
        html_resp = self._get(f"{BETA_INDEX_URL}?_t={ts}", allow_404=False)
        assert html_resp is not None

        changelog_txt: Optional[str] = None
        try:
            cl_resp = self._get(f"{BETA_CHANGELOG_URL}?_t={ts}", allow_404=True)
            if cl_resp is None:
                log.warning(f"{BETA_CHANGELOG_URL} returned 404 — falling back to /beta/ HTML changelog box.")
            else:
                # text/plain may omit charset; requests defaults to ISO-8859-1,
                # which mojibakes UTF-8 bullet bytes (e.g. "•" -> "â€¢").
                changelog_txt = cl_resp.content.decode("utf-8", errors="replace")
        except MixplorerSiteError as exc:
            log.warning(f"Could not fetch beta changelog ({exc}) — falling back to /beta/ HTML.")

        html_text = html_resp.content.decode("utf-8", errors="replace")
        return parse_beta_html(html_text, changelog_txt=changelog_txt, page_url=BETA_INDEX_URL)

    def fetch_releases_independent(self) -> tuple[list[SiteRelease], dict[str, str]]:
        """
        Fetch stable and beta releases independently so an outage or breakage
        on /beta/ never discards a valid stable release (and vice versa).

        Returns (releases_sorted_oldest_first, channel_errors).
        """
        releases: list[SiteRelease] = []
        errors: dict[str, str] = {}

        try:
            releases.append(self.fetch_stable_release())
        except MixplorerSiteError as exc:
            log.error(f"Failed to fetch stable release from mixplorer.com: {exc}")
            errors["stable"] = str(exc)

        try:
            beta = self.fetch_beta_release()
            if beta is not None:
                releases.append(beta)
        except MixplorerSiteError as exc:
            log.error(f"Failed to fetch beta release from mixplorer.com: {exc}")
            errors["beta"] = str(exc)

        releases.sort(key=lambda r: r.sort_key)
        return releases, errors

    def fetch_releases(self) -> list[SiteRelease]:
        """Convenience wrapper returning fetched releases sorted oldest-first."""
        releases, errors = self.fetch_releases_independent()
        if errors and not releases:
            raise MixplorerSiteError("; ".join(f"{k}: {v}" for k, v in errors.items()))
        return releases

    def download_asset(self, asset: SiteAsset, dest: Path) -> tuple[bool, Optional[str]]:
        """
        Stream-download *asset* to *dest* with retries (transient errors only)
        and strict validation:
          • HTTP 200
          • Content-Type is not JSON/HTML (guards against /latest/*.apk redirect trap)
          • Content-Length matches received bytes (when unencoded)
          • Starts with PK\\x03\\x04 ZIP magic bytes and passes ZipFile.testzip()
          • Matches MD5 / SHA-1 when provided by index.json

        Returns (True, None) on success or (False, error_reason) on failure.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        last_error: Optional[str] = None

        for attempt in range(_MAX_RETRIES):
            try:
                log.info(f"Downloading {asset.filename} (attempt {attempt + 1}/{_MAX_RETRIES}) …")
                md5 = hashlib.md5()
                sha1 = hashlib.sha1()
                header = b""
                received = 0

                with self._session.get(
                    asset.url,
                    stream=True,
                    timeout=_DOWNLOAD_TIMEOUT,
                    allow_redirects=True,
                ) as resp:
                    resp.raise_for_status()
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "json" in ctype or "text/html" in ctype:
                        raise _NonRetryableDownloadError(
                            f"Unexpected Content-Type '{ctype}' for {asset.filename} ({resp.url})"
                        )

                    content_encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
                    raw_cl = resp.headers.get("Content-Length")
                    expected_len: Optional[int] = None
                    if raw_cl and content_encoding in ("", "identity"):
                        try:
                            expected_len = int(raw_cl)
                        except ValueError:
                            log.warning(f"Invalid Content-Length header {raw_cl!r} for {asset.filename}")

                    with open(dest, "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=65_536):
                            if not chunk:
                                continue
                            if len(header) < len(_ZIP_MAGIC):
                                needed = len(_ZIP_MAGIC) - len(header)
                                header += chunk[:needed]
                            fh.write(chunk)
                            md5.update(chunk)
                            sha1.update(chunk)
                            received += len(chunk)

                if expected_len is not None and received != expected_len:
                    raise MixplorerSiteError(
                        f"Incomplete download for {asset.filename}: expected {expected_len} bytes, got {received}"
                    )

                if header != _ZIP_MAGIC:
                    raise _NonRetryableDownloadError(
                        f"Downloaded file is not a valid APK/ZIP (magic={header!r}): {asset.filename}"
                    )

                _verify_zip_integrity(dest, asset.filename)

                if asset.md5:
                    actual_md5 = md5.hexdigest()
                    if actual_md5 != asset.md5.lower():
                        raise _NonRetryableDownloadError(
                            f"MD5 mismatch for {asset.filename}: expected={asset.md5} actual={actual_md5}"
                        )

                if asset.sha1:
                    actual_sha1 = sha1.hexdigest()
                    if actual_sha1 != asset.sha1.lower():
                        raise _NonRetryableDownloadError(
                            f"SHA-1 mismatch for {asset.filename}: expected={asset.sha1} actual={actual_sha1}"
                        )

                size = dest.stat().st_size
                log.info(f"Downloaded {asset.filename} ({size:,} bytes)")
                return True, None

            except _NonRetryableDownloadError as exc:
                last_error = str(exc)
                log.error(f"Non-retryable download error for {asset.filename}: {last_error}")
                dest.unlink(missing_ok=True)
                return False, last_error

            except requests.RequestException as exc:
                last_error = str(exc)
                dest.unlink(missing_ok=True)
                if _is_permanent_http_error(exc):
                    log.error(f"Permanent HTTP error for {asset.filename}: {last_error}")
                    return False, last_error
                log.error(f"Download error for {asset.filename} (attempt {attempt + 1}/{_MAX_RETRIES}): {last_error}")
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(_RETRY_DELAYS[attempt])

            except (MixplorerSiteError, OSError) as exc:
                last_error = str(exc)
                log.error(f"Download error for {asset.filename} (attempt {attempt + 1}/{_MAX_RETRIES}): {last_error}")
                dest.unlink(missing_ok=True)
                if isinstance(exc, OSError):
                    return False, last_error
                if attempt < _MAX_RETRIES - 1:
                    time.sleep(_RETRY_DELAYS[attempt])

        log.error(f"All download attempts failed for {asset.filename}: {last_error}")
        return False, last_error or "Unknown download error"
