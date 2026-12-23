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
            "MiXplorer_v6.72.3_B26122110.apk": "d8e16ff4",
            "MiXplorer_v6.72.3_B26122111-arm.apk": "b4eacf73",
            "MiXplorer_v6.72.3_B26122112-arm64.apk": "310d58aa",
            "MiXplorer_v6.72.3_B26122113-x86.apk": "3c19da38",
            "MiXplorer_v6.72.3_B26122114-x64.apk": "fe231649",
            "Changelog_v6.txt": "8c6a51cb",
        }
        for filename, expected_hex in cases.items():
            with self.subTest(filename=filename):
                self.assertEqual(msc.compute_crc32_hex(filename), expected_hex)

    def test_crc32_is_unpadded_lowercase(self):
        candidate = None
        for i in range(1000):
            name = f"test_{i}.apk"
            if (msc.zlib.crc32(f"{name}.MiXplorer".encode("utf-8")) & 0xFFFFFFFF) < 0x10000000:
                candidate = name
                break
        self.assertIsNotNone(candidate)
        result = msc.compute_crc32_hex(candidate)
        self.assertFalse(result.startswith("0"))
        self.assertEqual(result, result.lower())
        self.assertLess(len(result), 8)

    def test_stable_download_url(self):
        url = msc.build_stable_download_url("MiXplorer_v6.72.3_B26122110.apk")
        self.assertEqual(
            url,
            "https://mixplorer.com/latest/download.php?n=MiXplorer_v6.72.3_B26122110.apk&h=d8e16ff4",
        )


class TestStableAndBetaParsing(unittest.TestCase):
    def test_resolve_stable_derives_five_arches(self):
        payload = {
            "MiX": {
                "version": "6.72.3",
                "build": 26122110,
                "filename": "MiXplorer_v6.72.3_B26122110.apk",
                "checksums": {
                    "md5": "4ca7f93f11c93e76c9d509ead481a61b",
                    "sha-1": "776df48a1c276b03d54686146ee880e0f969b646",
                },
                "changelog": [
                    "B26122110-v6.72.3:",
                    "Fixed ZIP encoding flag.",
                    "Fixed root daemon zombie process leaks.",
                    "",
                    "B26121710-v6.72.2:",
                    "Old entry that must NOT appear.",
                ],
            }
        }
        rel = msc.resolve_stable_release(payload)
        self.assertEqual(rel.channel, "stable")
        self.assertEqual(rel.version, "6.72.3")
        self.assertEqual(rel.build, "26122110")
        self.assertEqual([a.arch for a in rel.assets], ["universal", "arm", "arm64", "x86", "x64"])
        self.assertEqual(
            [a.filename for a in rel.assets],
            [
                "MiXplorer_v6.72.3_B26122110.apk",
                "MiXplorer_v6.72.3_B26122111-arm.apk",
                "MiXplorer_v6.72.3_B26122112-arm64.apk",
                "MiXplorer_v6.72.3_B26122113-x86.apk",
                "MiXplorer_v6.72.3_B26122114-x64.apk",
            ],
        )
        self.assertEqual(rel.assets[0].md5, "4ca7f93f11c93e76c9d509ead481a61b")
        self.assertEqual(rel.assets[0].sha1, "776df48a1c276b03d54686146ee880e0f969b646")
        for a in rel.assets[1:]:
            self.assertIsNone(a.md5)
            self.assertIsNone(a.sha1)
        self.assertEqual(
            rel.changelog,
            "- Fixed ZIP encoding flag.\n- Fixed root daemon zombie process leaks.",
        )

    def test_resolve_stable_rejects_null_and_empty_fields(self):
        bad_payloads = [
            {"MiX": {"version": None, "filename": "MiXplorer_v6.72.3_B26122110.apk"}},
            {"MiX": {"version": "6.72.3", "filename": None}},
            {"MiX": {"version": "6.72.3", "filename": "MiXplorer_v6.72.3_B26122110.apk", "filenames": [""]}},
            {"MiX": {"version": "6.72.3", "filename": "MiXplorer_v6.72.3_B26122110.apk", "build": "bad"}},
            {"MiX": {"version": "6.72.3", "filename": "MiXplorer_v6.72.3_B26122110.apk", "filenames": "oops"}},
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

    def test_parse_beta_html_and_changelog_txt(self):
        html = """
        <div class="release-card beta-card">
          <div class="download-buttons-group beta-downloads">
            <a href="MiXplorer_v6.72.3-BETA_B26122010.apk">Universal</a>
            <a href="MiXplorer_v6.72.3-BETA_B26122012-arm64.apk">ARM64</a>
            <a href="MiXplorer_v6.72.3-BETA_B26122011-arm.apk">ARM</a>
            <a href="MiXplorer_v6.72.3-BETA_B26122013-x86.apk">x86</a>
            <a href="MiXplorer_v6.72.3-BETA_B26122014-x64.apk">x64</a>
          </div>
          <div class="changelog-box">
            <ul>
              <li>v6.72.3:</li>
              <li>• Fallback HTML note.</li>
            </ul>
          </div>
        </div>
        """
        cl_txt = "v6.72.3:\n• Fixed beta issue A.\n• Fixed beta issue B.\n\nv6.72.2:\n• Old beta note.\n"
        rel = msc.parse_beta_html(html, changelog_txt=cl_txt)
        self.assertIsNotNone(rel)
        self.assertEqual(rel.channel, "beta")
        self.assertEqual(rel.version, "6.72.3-BETA")
        self.assertEqual(rel.build, "26122010")
        self.assertEqual(len(rel.assets), 5)
        self.assertEqual(
            rel.assets[0].url,
            "https://mixplorer.com/beta/MiXplorer_v6.72.3-BETA_B26122010.apk",
        )
        self.assertEqual(rel.changelog, "- Fixed beta issue A.\n- Fixed beta issue B.")

    def test_parse_beta_html_fallback_empty_and_structural_errors(self):
        html = """
        <div class="release-card beta-card">
          <div class="download-buttons-group beta-downloads">
            <a href="MiXplorer_v6.72.4-BETA_B26122510.apk">Universal</a>
          </div>
          <div class="changelog-box">
            <ul>
              <li>v6.72.4:</li>
              <li>• HTML-only beta bullet.</li>
            </ul>
          </div>
        </div>
        """
        rel = msc.parse_beta_html(html, changelog_txt="v6.72.3:\n• Wrong version.\n")
        self.assertIsNotNone(rel)
        self.assertEqual(rel.changelog, "- HTML-only beta bullet.")

        empty_html = '<div class="release-card beta-card"><div class="download-buttons-group beta-downloads"></div></div>'
        self.assertIsNone(msc.parse_beta_html(empty_html))

        with self.assertRaises(msc.MixplorerSiteError):
            msc.parse_beta_html("<html><body>WAF challenge</body></html>")

        bad_apk_html = (
            '<div class="release-card beta-card">'
            '<div class="download-buttons-group beta-downloads">'
            '<a href="weird_unparseable.apk">APK</a>'
            '</div></div>'
        )
        with self.assertRaises(msc.MixplorerSiteError):
            msc.parse_beta_html(bad_apk_html)

    def test_parse_version_changelog_prefers_exact_match(self):
        lines = [
            "v6.72.3:",
            "• Stable note.",
            "",
            "v6.72.3-BETA:",
            "• Exact beta note.",
            "",
            "v6.72.2:",
            "• Old note.",
        ]
        self.assertEqual(msc.parse_version_changelog(lines, "6.72.3-BETA"), "- Exact beta note.")
        self.assertEqual(msc.parse_version_changelog(lines, "6.72.3"), "- Stable note.")

    def test_fetch_beta_decodes_utf8_bullets_without_charset_header(self):
        html_bytes = (
            '<div class="release-card beta-card">'
            '<div class="download-buttons-group beta-downloads">'
            '<a href="MiXplorer_v6.72.3-BETA_B26122010.apk">Universal</a>'
            '</div></div>'
        ).encode("utf-8")
        cl_bytes = "v6.72.3:\n• Fixed bullet.\n".encode("utf-8")

        def make_resp(content: bytes):
            r = MagicMock()
            r.status_code = 200
            r.content = content
            r.text = content.decode("iso-8859-1")
            r.raise_for_status.return_value = None
            return r

        sess = MagicMock()
        sess.get.side_effect = [make_resp(html_bytes), make_resp(cl_bytes)]
        client = msc.MixplorerSiteClient(session=sess)
        rel = client.fetch_beta_release()
        self.assertIsNotNone(rel)
        self.assertEqual(rel.changelog, "- Fixed bullet.")

    def test_fetch_releases_independent_isolates_beta_failure(self):
        client = msc.MixplorerSiteClient()
        stable_rel = msc.SiteRelease("stable", "6.72.3", "26122110", [], None, ((6, 72, 3), 1, 26122110))
        with patch.object(client, "fetch_stable_release", return_value=stable_rel), \
             patch.object(client, "fetch_beta_release", side_effect=msc.MixplorerSiteError("HTTP 503")):
            releases, errors = client.fetch_releases_independent()
        self.assertEqual(releases, [stable_rel])
        self.assertEqual(errors, {"beta": "HTTP 503"})

    def test_fetch_beta_raises_on_404(self):
        resp_404 = MagicMock()
        resp_404.status_code = 404
        http_err = requests.HTTPError("404 Not Found", response=resp_404)
        resp_404.raise_for_status.side_effect = http_err

        sess = MagicMock()
        sess.get.return_value = resp_404
        client = msc.MixplorerSiteClient(session=sess)
        with self.assertRaises(msc.MixplorerSiteError):
            client.fetch_beta_release()
        # Permanent 404 must not retry 3 times
        self.assertEqual(sess.get.call_count, 1)

    def test_sort_key_orders_beta_before_same_stable_and_after_older_stable(self):
        beta_6723 = msc.make_sort_key("6.72.3-BETA", "beta", "26122010")
        stable_6723 = msc.make_sort_key("6.72.3", "stable", "26122110")
        beta_6724 = msc.make_sort_key("6.72.4-BETA", "beta", "26122510")
        self.assertLess(beta_6723, stable_6723)
        self.assertLess(stable_6723, beta_6724)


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

            # 1. JSON Content-Type trap (non-retryable -> 1 call)
            sess = MagicMock()
            sess.get.return_value = self._mock_response(b'{"MiX":{}}', "application/json")
            client = msc.MixplorerSiteClient(session=sess)
            asset = msc.SiteAsset("a.apk", "https://mixplorer.com/a", "1", "universal")
            ok, err = client.download_asset(asset, dest)
            self.assertFalse(ok)
            self.assertIn("application/json", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            # 2. Bad magic bytes (non-retryable -> 1 call)
            sess.reset_mock()
            sess.get.return_value = self._mock_response(b"NOT_A_ZIP", "application/vnd.android.package-archive")
            ok, err = client.download_asset(asset, dest)
            self.assertFalse(ok)
            self.assertIn("magic=", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            # 3. Truncated Content-Length (retryable -> 3 calls)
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

            # 4. Bad MD5 (non-retryable -> 1 call)
            sess.reset_mock()
            sess.get.return_value = self._mock_response(fake_zip, "application/vnd.android.package-archive")
            bad_asset = msc.SiteAsset("a.apk", "https://mixplorer.com/a", "1", "universal", md5="0" * 32)
            ok, err = client.download_asset(bad_asset, dest)
            self.assertFalse(ok)
            self.assertIn("MD5 mismatch", err)
            self.assertEqual(sess.get.call_count, 1)
            self.assertFalse(dest.exists())

            # 5. Valid ZIP + matching MD5 and SHA-1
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
            "6.72.3",
            descriptions,
            "- Fixed ZIP encoding flag.\n- Fixed root daemon zombie process leaks.",
            source_footer=pipeline_main.WEBSITE_FOOTER,
        )
        self.assertTrue(body.startswith("## 📁 MiXplorer\n\n[![Get on Obtainium]("))
        self.assertIn("https://apps.obtainium.imranr.dev/redirect?r=obtainium://app/", body)
        self.assertIn("### What's New\n\n- Fixed ZIP encoding flag.\n- Fixed root daemon zombie process leaks.", body)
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
            "beta",
            "6.72.3-BETA",
            None,
            [msc.SiteAsset("weird.apk", "https://mixplorer.com/beta/weird.apk", None, "universal")],
            None,
            ((6, 72, 3), 0, 0),
        )
        self.assertIsNone(pipeline_main._expected_site_asset_names(rel))

    def test_notifier_download_failure_includes_reason_and_pause_note(self):
        rm = MagicMock()
        notifier = Notifier(rm)
        notifier.download_failure(
            ["MiXplorer_v6.72.3_B26122110.apk"],
            "MiXplorer (beta)",
            source="mixplorer.com",
            reasons={"MiXplorer_v6.72.3_B26122110.apk": "HTTP 404 Not Found"},
            paused=False,
        )
        _, kwargs = rm.create_issue.call_args
        self.assertIn("HTTP 404 Not Found", kwargs["body"])
        self.assertIn("not** paused", kwargs["body"])
        self.assertNotIn("GDRIVE_API_KEY", kwargs["body"])


class TestBetaStrippingAndReplacement(unittest.TestCase):
    def test_strip_beta_suffix_and_expected_names(self):
        self.assertEqual(msc.strip_beta_suffix("6.72.3-BETA"), "6.72.3")
        self.assertEqual(msc.strip_beta_suffix("6.72.3-beta"), "6.72.3")
        self.assertEqual(msc.strip_beta_suffix("6.72.3"), "6.72.3")
        self.assertEqual(msc.strip_beta_suffix("6.72.3-BETA2"), "6.72.3-BETA2")

        rel = msc.SiteRelease(
            "beta",
            "6.72.4-BETA",
            "26122510",
            [
                msc.SiteAsset("MiXplorer_v6.72.4-BETA_B26122510.apk", "https://mixplorer.com/beta/u.apk", "26122510", "universal"),
                msc.SiteAsset("MiXplorer_v6.72.4-BETA_B26122512-arm64.apk", "https://mixplorer.com/beta/a64.apk", "26122512", "arm64"),
            ],
            "- Beta note.",
            msc.make_sort_key("6.72.4-BETA", "beta", "26122510"),
        )
        self.assertEqual(rel.public_version, "6.72.4")
        self.assertEqual(
            pipeline_main._expected_site_asset_names(rel),
            {
                "MiXplorer_v6.72.4_B26122510-universal.apk",
                "MiXplorer_v6.72.4_B26122512-arm64.apk",
            },
        )

    def test_filter_superseded_site_releases(self):
        beta_6723 = msc.SiteRelease("beta", "6.72.3-BETA", "26122010", [], None, msc.make_sort_key("6.72.3-BETA", "beta", "26122010"))
        stable_6723 = msc.SiteRelease("stable", "6.72.3", "26122110", [], None, msc.make_sort_key("6.72.3", "stable", "26122110"))
        beta_6724 = msc.SiteRelease("beta", "6.72.4-BETA", "26122510", [], None, msc.make_sort_key("6.72.4-BETA", "beta", "26122510"))

        active, skipped = pipeline_main.filter_superseded_site_releases([beta_6723, stable_6723])
        self.assertEqual(active, [stable_6723])
        self.assertEqual(skipped, [beta_6723])

        active2, skipped2 = pipeline_main.filter_superseded_site_releases([stable_6723, beta_6724])
        self.assertEqual(active2, [stable_6723, beta_6724])
        self.assertEqual(skipped2, [])

    def test_process_site_release_strips_beta_from_tag_title_and_filename(self):
        beta_rel = msc.SiteRelease(
            "beta",
            "6.72.4-BETA",
            "26122510",
            [msc.SiteAsset("MiXplorer_v6.72.4-BETA_B26122510.apk", "https://mixplorer.com/beta/u.apk", "26122510", "universal")],
            "- New beta fix.",
            msc.make_sort_key("6.72.4-BETA", "beta", "26122510"),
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
                return_value=APKInfo("6.72.4-BETA", "26122510", "com.mixplorer.beta", "universal"),
            ):
                ok, info = pipeline_main.process_site_release(
                    site_client=site_client,
                    rm=rm,
                    notifier=notifier,
                    site_release=beta_rel,
                    make_latest="true",
                    descriptions={"MiXplorer": {"display_name": "MiXplorer", "icon": "📁"}},
                    manual_overrides={},
                    work_dir=Path(tmp),
                )

        self.assertTrue(ok)
        self.assertEqual(info["release_tag"], "MiXplorer_v6.72.4")
        self.assertEqual(info["assets"], ["MiXplorer_v6.72.4_B26122510-universal.apk"])
        tag, title, body = rm.create_release.call_args.args
        self.assertEqual(tag, "MiXplorer_v6.72.4")
        self.assertEqual(title, "MiXplorer v6.72.4")
        self.assertNotIn("BETA", tag)
        self.assertNotIn("BETA", title)
        self.assertIn("- New beta fix.", body)
        uploaded_path = rm.upload_asset.call_args.args[1]
        self.assertEqual(uploaded_path.name, "MiXplorer_v6.72.4_B26122510-universal.apk")

    def test_beta_skips_when_existing_release_has_newer_build(self):
        beta_rel = msc.SiteRelease(
            "beta",
            "6.72.3-BETA",
            "26122010",
            [msc.SiteAsset("MiXplorer_v6.72.3-BETA_B26122010.apk", "https://mixplorer.com/beta/u.apk", "26122010", "universal")],
            "- Old beta.",
            msc.make_sort_key("6.72.3-BETA", "beta", "26122010"),
        )
        site_client = MagicMock()
        rm = MagicMock()
        rm.get_release_by_tag.return_value = {"id": 10, "body": ""}
        rm.get_release_asset_details.return_value = [
            {"id": 101, "name": "MiXplorer_v6.72.3_B26122110-universal.apk"},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            ok, info = pipeline_main.process_site_release(
                site_client=site_client,
                rm=rm,
                notifier=MagicMock(),
                site_release=beta_rel,
                make_latest="false",
                descriptions={},
                manual_overrides={},
                work_dir=Path(tmp),
            )
        self.assertTrue(ok)
        self.assertIsNone(info)
        site_client.download_asset.assert_not_called()
        rm.upload_asset.assert_not_called()

    def test_stable_replaces_superseded_beta_assets_after_verify(self):
        stable_rel = msc.SiteRelease(
            "stable",
            "6.72.4",
            "26122610",
            [msc.SiteAsset("MiXplorer_v6.72.4_B26122610.apk", "https://mixplorer.com/latest/u", "26122610", "universal")],
            "- Final stable fix.",
            msc.make_sort_key("6.72.4", "stable", "26122610"),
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
            "stable",
            "6.72.4",
            "26122610",
            [msc.SiteAsset("MiXplorer_v6.72.4_B26122610.apk", "https://mixplorer.com/latest/u", "26122610", "universal")],
            "- Final stable fix.",
            msc.make_sort_key("6.72.4", "stable", "26122610"),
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
