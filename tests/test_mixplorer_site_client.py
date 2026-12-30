import hashlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# Set required env vars before importing main
os.environ.setdefault("GH_TOKEN", "dummy-token")
os.environ.setdefault("GH_REPO", "nOneCode4u/mixplorer-google-drive")

import mixplorer_site_client as msc  # noqa: E402
import main as pipeline_main  # noqa: E402
from apk_extractor import APKInfo  # noqa: E402
from notifier import Notifier  # noqa: E402


def _make_valid_zip_bytes(payload: bytes = b"dummy-apk-payload") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("AndroidManifest.xml", payload)
    return buf.getvalue()


class TestCRC32AndUrls(unittest.TestCase):
    def test_verified_live_crc32_vectors(self):
        cases = {
            "MiXplorer_v6.72.5_B26123020.apk": "f206ca02",
            "MiXplorer_v6.72.5_B26123021-arm.apk": "02d0b57e",
            "MiXplorer_v6.72.5_B26123022-arm64.apk": "347308ff",
            "MiXplorer_v6.72.5_B26123023-x86.apk": "8a23a035",
            "MiXplorer_v6.72.5_B26123024-x64.apk": "48196c44",
            "MiXplorer_v6.72.4_B26122710.apk": "b1852454",
            "MiXplorer_v6.72.4_B26122711-arm.apk": "b0b1c308",
            "MiXplorer_v6.72.4_B26122712-arm64.apk": "f470b0e7",
            "MiXplorer_v6.72.4_B26122713-x86.apk": "3842d643",
            "MiXplorer_v6.72.4_B26122714-x64.apk": "fa781a32",
            "MiXplorer_v6.72.3_B26122110.apk": "d8e16ff4",
            "Changelog_v6.txt": "8c6a51cb",
        }
        for filename, expected_hex in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(msc.compute_crc32_hex(filename), expected_hex)

    def test_crc32_is_zero_padded_lowercase(self):
        candidate = None
        for i in range(1000):
            name = f"test_{i}.apk"
            if (msc.zlib.crc32(f"{name}.MiXplorer".encode("utf-8")) & 0xFFFFFFFF) < 0x10000000:
                candidate = name
                break
        self.assertIsNotNone(candidate)
        result = msc.compute_crc32_hex(candidate)
        self.assertTrue(result.startswith("0"))
        self.assertEqual(result, result.lower())
        self.assertEqual(len(result), 8)

    def test_stable_download_url(self):
        url = msc.build_stable_download_url("MiXplorer_v6.72.5_B26123021-arm.apk")
        self.assertEqual(
            url,
            "https://mixplorer.com/latest/download.php?n=MiXplorer_v6.72.5_B26123021-arm.apk&h=02d0b57e",
        )


class TestStableParsingAndBetaSkip(unittest.TestCase):
    def test_resolve_stable_derives_five_arches(self):
        payload = {
            "MiX": {
                "version": "6.72.4",
                "build": 26122710,
                "filename": "MiXplorer_v6.72.4_B26122710.apk",
                "checksums": {
                    "md5": "9629c296757c9548377feb2400b6cfd2",
                    "sha-1": "c583e97faff280bfe3fee0c10d9c4ae4331abb54",
                },
                "changelog": [
                    "B26122710-v6.72.4:",
                    "Fixed AutoTask issue.",
                    "Fixed sorting issue.",
                    "",
                    "B26122110-v6.72.3:",
                    "Old entry that must NOT appear.",
                ],
            }
        }
        rel = msc.resolve_stable_release(payload)
        self.assertEqual(rel.version, "6.72.4")
        self.assertEqual(rel.build, "26122710")
        self.assertEqual([a.arch for a in rel.assets], ["universal", "arm", "arm64", "x86", "x64"])
        self.assertEqual(
            [a.filename for a in rel.assets],
            [
                "MiXplorer_v6.72.4_B26122710.apk",
                "MiXplorer_v6.72.4_B26122711-arm.apk",
                "MiXplorer_v6.72.4_B26122712-arm64.apk",
                "MiXplorer_v6.72.4_B26122713-x86.apk",
                "MiXplorer_v6.72.4_B26122714-x64.apk",
            ],
        )
        self.assertEqual(rel.assets[0].md5, "9629c296757c9548377feb2400b6cfd2")
        self.assertEqual(rel.assets[0].sha1, "c583e97faff280bfe3fee0c10d9c4ae4331abb54")
        for a in rel.assets[1:]:
            self.assertIsNone(a.md5)
            self.assertIsNone(a.sha1)
        self.assertEqual(
            rel.changelog,
            "- Fixed AutoTask issue.\n- Fixed sorting issue.",
        )

    def test_resolve_stable_rejects_null_empty_and_beta_fields(self):
        bad_payloads = [
            {"MiX": {"version": None, "filename": "MiXplorer_v6.72.4_B26122710.apk"}},
            {"MiX": {"version": "6.72.4", "filename": None}},
            {"MiX": {"version": "6.72.4", "filename": "MiXplorer_v6.72.4_B26122710.apk", "filenames": [""]}},
            {"MiX": {"version": "6.72.4", "filename": "MiXplorer_v6.72.4_B26122710.apk", "build": "bad"}},
            {"MiX": {"version": "6.72.4", "filename": "MiXplorer_v6.72.4_B26122710.apk", "filenames": "oops"}},
            {"MiX": {"version": "6.72.4-BETA", "filename": "MiXplorer_v6.72.4-BETA_B26122510.apk"}},
            {"MiX": {"version": "6.72.4", "filename": "MiXplorer_v6.72.4-BETA_B26122510.apk"}},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(msc.MixplorerSiteError):
                    msc.resolve_stable_release(payload)

    def test_resolve_stable_uses_explicit_filenames(self):
        payload = {
            "MiX": {
                "version": "7.0.0",
                "build": 27010100,
                "filename": "MiXplorer_v7.0.0_B27010100.apk",
                "filenames": [
                    "MiXplorer_v7.0.0_B27010100.apk",
                    "MiXplorer_v7.0.0_B27010109-arm64.apk",
                ],
                "changelog": [],
            }
        }
        rel = msc.resolve_stable_release(payload)
        self.assertEqual([a.filename for a in rel.assets], [
            "MiXplorer_v7.0.0_B27010100.apk",
            "MiXplorer_v7.0.0_B27010109-arm64.apk",
        ])
        self.assertIsNone(rel.changelog)

    def test_parse_version_changelog_exact_only(self):
        lines = [
            "v6.72.4:",
            "• Stable note.",
            "",
            "v6.72.4-BETA:",
            "• Beta note.",
            "",
            "v6.72.3:",
            "• Old note.",
        ]
        self.assertEqual(msc.parse_version_changelog(lines, "6.72.4"), "- Stable note.")
        self.assertEqual(msc.parse_version_changelog(lines, "6.72.4-BETA"), "- Beta note.")
        self.assertIsNone(msc.parse_version_changelog(lines, "9.9.9"))

    def test_fetch_releases_independent_only_fetches_stable_and_skips_beta(self):
        client = msc.MixplorerSiteClient()
        stable_rel = msc.SiteRelease("6.72.4", "26122710", [], None, ((6, 72, 4), 26122710))
        with patch.object(client, "fetch_stable_release", return_value=stable_rel), \
             patch.object(client, "_get", side_effect=AssertionError("must not fetch /beta/")) as mock_get:
            releases, errors = client.fetch_releases_independent()
        self.assertEqual(releases, [stable_rel])
        self.assertEqual(errors, {})
        self.assertEqual(mock_get.call_count, 0)

    def test_sort_key_orders_by_version_then_build(self):
        self.assertLess(
            msc.make_sort_key("6.72.3", "26122110"),
            msc.make_sort_key("6.72.4", "26122710"),
        )
        self.assertLess(
            msc.make_sort_key("6.72.4", "26122710"),
            msc.make_sort_key("6.72.4", "26122720"),
        )


class TestDownloadAssetValidation(unittest.TestCase):
    def _mock_response(self, content: bytes, content_type: str, headers=None, url: str = "https://mixplorer.com/x"):
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"Content-Type": content_type, **(headers or {})}
        resp.url = url
        resp.raise_for_status.return_value = None
        resp.iter_content.return_value = [content]
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    @patch.object(msc.time, "sleep", return_value=None)
    def test_validation_guards_and_non_retryable_errors(self, _mock_sleep):
        fake_zip = _make_valid_zip_bytes()
        good_md5 = hashlib.md5(fake_zip).hexdigest()
        good_sha1 = hashlib.sha1(fake_zip).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "test.apk"

            sess = MagicMock()
            sess.get.return_value = self._mock_response(b'{"MiX":{}}', "application/json")
            client = msc.MixplorerSiteClient(session=sess)
            asset = msc.SiteAsset("a.apk", "https://mixplorer.com/a", "1", "universal")
            ok, err = client.download_asset(asset, dest)
            self.assertFalse(ok)
            self.assertIn("application/json", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            sess.reset_mock()
            sess.get.return_value = self._mock_response(b"NOT_A_ZIP", "application/vnd.android.package-archive")
            ok, err = client.download_asset(asset, dest)
            self.assertFalse(ok)
            self.assertIn("magic=", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            sess.reset_mock()
            sess.get.return_value = self._mock_response(
                fake_zip[:10],
                "application/vnd.android.package-archive",
                headers={"Content-Length": str(len(fake_zip))},
            )
            ok, err = client.download_asset(asset, dest)
            self.assertFalse(ok)
            self.assertIn("Incomplete download", err)
            self.assertEqual(sess.get.call_count, 3)
            self.assertFalse(dest.exists())

            sess.reset_mock()
            sess.get.return_value = self._mock_response(fake_zip, "application/vnd.android.package-archive")
            bad_asset = msc.SiteAsset("a.apk", "https://mixplorer.com/a", "1", "universal", md5="0" * 32)
            ok, err = client.download_asset(bad_asset, dest)
            self.assertFalse(ok)
            self.assertIn("MD5 mismatch", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            sess.reset_mock()
            sess.get.return_value = self._mock_response(
                fake_zip,
                "application/vnd.android.package-archive",
                headers={"Content-Length": str(len(fake_zip))},
            )
            good_asset = msc.SiteAsset(
                "a.apk", "https://mixplorer.com/a", "1", "universal", md5=good_md5, sha1=good_sha1
            )
            ok, err = client.download_asset(good_asset, dest)
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(dest.read_bytes(), fake_zip)


class TestReleaseBodyAndFormatting(unittest.TestCase):
    def test_release_body_template_and_validity(self):
        descriptions = {"MiXplorer": {"display_name": "MiXplorer", "icon": "📁"}}
        body = pipeline_main.build_release_body(
            "MiXplorer",
            "6.72.4",
            descriptions,
            "- Fixed AutoTask issue.\n- Fixed sorting issue.",
            source_footer=pipeline_main.WEBSITE_FOOTER,
        )
        self.assertTrue(body.startswith("## 📁 MiXplorer\n\n[![Get on Obtainium]("))
        self.assertIn("https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/", body)
        self.assertIn("### What's New\n\n- Fixed AutoTask issue.\n- Fixed sorting issue.", body)
        self.assertTrue(body.endswith("*Mirrored from the developer's official MiXplorer website.*\n"))
        self.assertTrue(pipeline_main._body_is_valid(body))

        drive_body = pipeline_main.build_release_body(
            "MiX_Archive",
            "3.25",
            {"MiX_Archive": {"display_name": "MiX Archive", "icon": "🗜️"}},
            None,
        )
        self.assertTrue(drive_body.endswith("*Mirrored from the developer's official Google Drive.*\n"))
        self.assertTrue(pipeline_main._body_is_valid(drive_body))

    def test_expected_site_asset_names_returns_none_when_build_missing(self):
        rel = msc.SiteRelease(
            "6.72.4",
            None,
            [msc.SiteAsset("weird.apk", "https://mixplorer.com/latest/weird.apk", None, "universal")],
            None,
            ((6, 72, 4), 0),
        )
        self.assertIsNone(pipeline_main._expected_site_asset_names(rel))

    def test_notifier_download_failure_includes_reason_and_pause_note(self):
        rm = MagicMock()
        notifier = Notifier(rm)
        notifier.download_failure(
            ["MiXplorer_v6.72.4_B26122710.apk"],
            "MiXplorer",
            source="mixplorer.com",
            reasons={"MiXplorer_v6.72.4_B26122710.apk": "HTTP 404 Not Found"},
            paused=True,
        )
        _, kwargs = rm.create_issue.call_args
        self.assertIn("HTTP 404 Not Found", kwargs["body"])
        self.assertNotIn("GDRIVE_API_KEY", kwargs["body"])


class TestStableReleasePublishing(unittest.TestCase):
    def test_expected_names_for_stable_release(self):
        rel = msc.SiteRelease(
            "6.72.4",
            "26122710",
            [
                msc.SiteAsset("MiXplorer_v6.72.4_B26122710.apk", "https://mixplorer.com/latest/u", "26122710", "universal"),
                msc.SiteAsset("MiXplorer_v6.72.4_B26122712-arm64.apk", "https://mixplorer.com/latest/a64", "26122712", "arm64"),
            ],
            "- Stable note.",
            ((6, 72, 4), 26122710),
        )
        self.assertEqual(
            pipeline_main._expected_site_asset_names(rel),
            {
                "MiXplorer_v6.72.4_B26122710-universal.apk",
                "MiXplorer_v6.72.4_B26122712-arm64.apk",
            },
        )

    def test_process_site_release_creates_stable_release(self):
        stable_rel = msc.SiteRelease(
            "6.72.4",
            "26122710",
            [msc.SiteAsset("MiXplorer_v6.72.4_B26122710.apk", "https://mixplorer.com/latest/u", "26122710", "universal")],
            "- Stable fix.",
            ((6, 72, 4), 26122710),
        )
        site_client = MagicMock()
        def fake_dl(asset, dest):
            dest.write_bytes(_make_valid_zip_bytes())
            return True, None
        site_client.download_asset.side_effect = fake_dl

        rm = MagicMock()
        rm.get_release_by_tag.return_value = None
        rm.create_release.return_value = {"id": 42}
        rm.verify_release.return_value = True
        notifier = MagicMock()

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                pipeline_main,
                "extract_apk_info",
                return_value=APKInfo("6.72.4", "26122710", "com.mixplorer", "universal"),
            ):
                ok, info = pipeline_main.process_site_release(
                    site_client=site_client,
                    rm=rm,
                    notifier=notifier,
                    site_release=stable_rel,
                    make_latest="true",
                    descriptions={"MiXplorer": {"display_name": "MiXplorer", "icon": "📁"}},
                    manual_overrides={},
                    work_dir=Path(tmp),
                )

        self.assertTrue(ok)
        self.assertEqual(info["release_tag"], "MiXplorer_v6.72.4")
        self.assertEqual(info["assets"], ["MiXplorer_v6.72.4_B26122710-universal.apk"])
        tag, title, body = rm.create_release.call_args.args
        self.assertEqual(tag, "MiXplorer_v6.72.4")
        self.assertEqual(title, "MiXplorer v6.72.4")
        self.assertIn("- Stable fix.", body)
        self.assertNotIn("BETA", body)
        uploaded_path = rm.upload_asset.call_args.args[1]
        self.assertEqual(uploaded_path.name, "MiXplorer_v6.72.4_B26122710-universal.apk")

    def test_stable_replaces_superseded_assets_after_verify(self):
        stable_rel = msc.SiteRelease(
            "6.72.4",
            "26122610",
            [msc.SiteAsset("MiXplorer_v6.72.4_B26122610.apk", "https://mixplorer.com/latest/u", "26122610", "universal")],
            "- Final stable fix.",
            ((6, 72, 4), 26122610),
        )
        site_client = MagicMock()
        def fake_dl(asset, dest):
            dest.write_bytes(_make_valid_zip_bytes())
            return True, None
        site_client.download_asset.side_effect = fake_dl

        rm = MagicMock()
        rm.get_release_by_tag.return_value = {"id": 55, "body": "old"}
        rm.get_release_asset_details.return_value = [
            {"id": 900, "name": "MiXplorer_v6.72.4_B26122510-universal.apk"},
        ]
        rm.verify_release.return_value = True

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                pipeline_main,
                "extract_apk_info",
                return_value=APKInfo("6.72.4", "26122610", "com.mixplorer", "universal"),
            ):
                ok, info = pipeline_main.process_site_release(
                    site_client=site_client,
                    rm=rm,
                    notifier=MagicMock(),
                    site_release=stable_rel,
                    make_latest="true",
                    descriptions={"MiXplorer": {"display_name": "MiXplorer", "icon": "📁"}},
                    manual_overrides={},
                    work_dir=Path(tmp),
                )

        self.assertTrue(ok)
        self.assertEqual(info["assets"], ["MiXplorer_v6.72.4_B26122610-universal.apk"])
        rm.upload_asset.assert_called_once()
        rm.verify_release.assert_called_once_with(55, ["MiXplorer_v6.72.4_B26122610-universal.apk"])
        rm.update_release.assert_called_once()
        self.assertEqual(rm.update_release.call_args.kwargs["make_latest"], "true")
        self.assertIn("- Final stable fix.", rm.update_release.call_args.kwargs["body"])
        rm.delete_release_asset.assert_called_once_with(900)

    def test_stable_does_not_delete_old_assets_when_verify_fails(self):
        stable_rel = msc.SiteRelease(
            "6.72.4",
            "26122610",
            [msc.SiteAsset("MiXplorer_v6.72.4_B26122610.apk", "https://mixplorer.com/latest/u", "26122610", "universal")],
            "- Final stable fix.",
            ((6, 72, 4), 26122610),
        )
        site_client = MagicMock()
        site_client.download_asset.side_effect = lambda a, d: (d.write_bytes(_make_valid_zip_bytes()), None)[1] or (True, None)

        rm = MagicMock()
        rm.get_release_by_tag.return_value = {"id": 55, "body": "old"}
        rm.get_release_asset_details.return_value = [
            {"id": 900, "name": "MiXplorer_v6.72.4_B26122510-universal.apk"},
        ]
        rm.verify_release.return_value = False

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                pipeline_main,
                "extract_apk_info",
                return_value=APKInfo("6.72.4", "26122610", "com.mixplorer", "universal"),
            ):
                ok, _ = pipeline_main.process_site_release(
                    site_client=site_client,
                    rm=rm,
                    notifier=MagicMock(),
                    site_release=stable_rel,
                    make_latest="true",
                    descriptions={},
                    manual_overrides={},
                    work_dir=Path(tmp),
                )

        self.assertFalse(ok)
        rm.delete_release_asset.assert_not_called()
        rm.update_release.assert_not_called()


if __name__ == "__main__":
    unittest.main()
