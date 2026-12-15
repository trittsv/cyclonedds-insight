"""
 * Copyright(c) 2026 Sven Trittler
 *
 * This program and the accompanying materials are made available under the
 * terms of the Eclipse Public License v. 2.0 which is available at
 * http://www.eclipse.org/legal/epl-2.0, or the Eclipse Distribution License
 * v. 1.0 which is available at
 * http://www.eclipse.org/org/documents/edl-v10.php.
 *
 * SPDX-License-Identifier: EPL-2.0 OR BSD-3-Clause
"""

import hashlib
import json
import os
import tempfile
import unittest

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QNetworkReply

from models import updater_model as um


NIGHTLY_BODY = (
    "Rolling build of the `master` branch, refreshed by every push. Not a stable release.\n"
    "\n"
    "build-id: 20123456789\n"
    "version: 11.2.0\n"
    "commit: 0123456789abcdef0123456789abcdef01234567\n"
)


def nightly_release(body=NIGHTLY_BODY):
    return {
        "tag_name": "nightly",
        "prerelease": True,
        "draft": False,
        "body": body,
        "assets": [
            {"name": "cyclonedds-insight-11.2.0-linux-x64.tar.gz", "browser_download_url": "https://x/linux"},
            {"name": "cyclonedds-insight-11.2.0-macos-x64.tar.gz", "browser_download_url": "https://x/macos"},
            {"name": "cyclonedds-insight-11.2.0-windows-x64.exe", "browser_download_url": "https://x/win"},
            {"name": "cyclonedds-insight_11.2.0_amd64.deb", "browser_download_url": "https://x/deb"},
        ],
    }


def tagged_release(tag="11.2.0", prerelease=False, draft=False):
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "body": "notes", "assets": []}


class ChannelTest(unittest.TestCase):

    def test_tag_builds_follow_releases(self):
        self.assertEqual(um.select_channel("refs/tags/11.1.0"), um.RELEASE_CHANNEL)

    def test_other_builds_follow_nightly(self):
        for branch in ("refs/heads/master", "refs/heads/feature/x", "feature/x", "n/a", ""):
            self.assertEqual(um.select_channel(branch), um.NIGHTLY_CHANNEL, branch)

    def test_release_urls(self):
        repo = "eclipse-cyclonedds/cyclonedds-insight"
        self.assertEqual(um.release_url(repo, um.RELEASE_CHANNEL),
                         "https://api.github.com/repos/eclipse-cyclonedds/cyclonedds-insight/releases/latest")
        self.assertEqual(um.release_url(repo, um.NIGHTLY_CHANNEL),
                         "https://api.github.com/repos/eclipse-cyclonedds/cyclonedds-insight/releases/tags/nightly")
        self.assertEqual(um.release_by_tag_url(repo, "11.2.0"),
                         "https://api.github.com/repos/eclipse-cyclonedds/cyclonedds-insight/releases/tags/11.2.0")


class VersionTest(unittest.TestCase):

    def test_parse_version(self):
        self.assertEqual(um.parse_version("11.1.0"), (11, 1, 0))
        self.assertEqual(um.parse_version("v11.2"), (11, 2, 0))
        self.assertIsNone(um.parse_version("nightly"))
        self.assertIsNone(um.parse_version("11.2.0rc1"))
        self.assertIsNone(um.parse_version(""))

    def test_numeric_not_lexical_comparison(self):
        self.assertTrue(um.is_newer_version("11.10.0", "11.9.0"))
        self.assertTrue(um.is_newer_version("12.0.0", "11.99.99"))
        self.assertFalse(um.is_newer_version("11.1.0", "11.1.0"))
        self.assertFalse(um.is_newer_version("11.0.1", "11.1.0"))
        self.assertFalse(um.is_newer_version("not-a-version", "11.1.0"))


class MetadataTest(unittest.TestCase):

    def test_parse_nightly_body(self):
        metadata = um.parse_release_metadata(NIGHTLY_BODY)
        self.assertEqual(metadata["build-id"], "20123456789")
        self.assertEqual(metadata["version"], "11.2.0")
        self.assertEqual(metadata["commit"], "0123456789abcdef0123456789abcdef01234567")

    def test_crlf_and_prose_are_tolerated(self):
        metadata = um.parse_release_metadata("Some text: with spaces\r\nbuild-id: 5\r\n")
        self.assertEqual(metadata, {"build-id": "5"})

    def test_release_version(self):
        self.assertEqual(um.release_version(nightly_release()), "11.2.0")
        self.assertEqual(um.release_version(tagged_release("11.3.0")), "11.3.0")
        with self.assertRaises(ValueError):
            um.release_version(nightly_release(body="build-id: 1\n"))


class EvaluateUpdateTest(unittest.TestCase):

    def test_azure_master_build_sees_first_github_nightly(self):
        # The bridge: an Azure build id is far below any GitHub run id.
        tag = um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(), "11.1.0", "13579", "refs/heads/master")
        self.assertEqual(tag, "nightly")

    def test_same_nightly_is_up_to_date(self):
        tag = um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(), "11.2.0", "20123456789", "refs/heads/master")
        self.assertEqual(tag, "")

    def test_newer_local_master_build_is_up_to_date(self):
        tag = um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(), "11.2.0", "20999999999", "refs/heads/master")
        self.assertEqual(tag, "")

    def test_branch_builds_are_offered_nightly(self):
        tag = um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(), "11.2.0", "20999999999", "refs/heads/feature/x")
        self.assertEqual(tag, "nightly")

    def test_non_numeric_build_id_counts_as_oldest(self):
        tag = um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(), "11.2.0", "n/a", "refs/heads/master")
        self.assertEqual(tag, "nightly")

    def test_nightly_without_build_id_is_an_error(self):
        with self.assertRaises(ValueError):
            um.evaluate_update(um.NIGHTLY_CHANNEL, nightly_release(body="no metadata"), "11.1.0", "1", "refs/heads/master")

    def test_release_channel_offers_newer_version(self):
        tag = um.evaluate_update(um.RELEASE_CHANNEL, tagged_release("11.2.0"), "11.1.0", "1", "refs/tags/11.1.0")
        self.assertEqual(tag, "11.2.0")

    def test_release_channel_same_or_older_version(self):
        for latest in ("11.1.0", "11.0.1"):
            tag = um.evaluate_update(um.RELEASE_CHANNEL, tagged_release(latest), "11.1.0", "1", "refs/tags/11.1.0")
            self.assertEqual(tag, "", latest)

    def test_release_channel_ignores_drafts_and_prereleases(self):
        self.assertEqual(um.evaluate_update(um.RELEASE_CHANNEL, tagged_release("12.0.0", draft=True),
                                            "11.1.0", "1", "refs/tags/11.1.0"), "")
        self.assertEqual(um.evaluate_update(um.RELEASE_CHANNEL, tagged_release("12.0.0", prerelease=True),
                                            "11.1.0", "1", "refs/tags/11.1.0"), "")


class AssetTest(unittest.TestCase):

    def test_asset_names_match_the_workflow(self):
        self.assertEqual(um.platform_asset_name("11.2.0", "linux", "x86_64"),
                         "cyclonedds-insight-11.2.0-linux-x64.tar.gz")
        self.assertEqual(um.platform_asset_name("11.2.0", "win32", "AMD64"),
                         "cyclonedds-insight-11.2.0-windows-x64.exe")
        self.assertEqual(um.platform_asset_name("11.2.0", "darwin", "x86_64"),
                         "cyclonedds-insight-11.2.0-macos-x64.tar.gz")

    def test_apple_silicon_uses_the_x64_bundle(self):
        self.assertEqual(um.platform_asset_name("11.2.0", "darwin", "arm64"),
                         "cyclonedds-insight-11.2.0-macos-x64.tar.gz")

    def test_linux_arm_does_not_pick_the_x64_package(self):
        name = um.platform_asset_name("11.2.0", "linux", "aarch64")
        self.assertEqual(name, "cyclonedds-insight-11.2.0-linux-arm64.tar.gz")
        self.assertIsNone(um.find_asset(nightly_release(), name))

    def test_unknown_platform(self):
        with self.assertRaises(ValueError):
            um.platform_asset_name("11.2.0", "sunos5", "sparc")

    def test_find_asset_is_exact(self):
        release = nightly_release()
        asset = um.find_asset(release, "cyclonedds-insight-11.2.0-linux-x64.tar.gz")
        self.assertEqual(asset["browser_download_url"], "https://x/linux")
        self.assertIsNone(um.find_asset(release, "cyclonedds-insight-11.1.0-linux-x64.tar.gz"))


class DigestTest(unittest.TestCase):

    def setUp(self):
        handle, self.path = tempfile.mkstemp()
        with os.fdopen(handle, "wb") as f:
            f.write(b"package")

    def tearDown(self):
        os.remove(self.path)

    def test_matching_digest(self):
        um.verify_digest(self.path, "sha256:" + hashlib.sha256(b"package").hexdigest())

    def test_mismatching_digest(self):
        with self.assertRaises(ValueError):
            um.verify_digest(self.path, "sha256:" + hashlib.sha256(b"other").hexdigest())

    def test_missing_digest_is_skipped(self):
        um.verify_digest(self.path, "")
        um.verify_digest(self.path, None)


class FakeReply:

    def __init__(self, payload, error=QNetworkReply.NetworkError.NoError):
        self.payload = payload
        self._error = error
        self.deleted = False

    def error(self):
        return self._error

    def errorString(self):
        return "failed"

    def readAll(self):
        return json.dumps(self.payload).encode()

    def deleteLater(self):
        self.deleted = True


class UpdaterModelTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def model(self, branch, buildId="13579", version="11.1.0",
              repository="eclipse-cyclonedds/cyclonedds-insight"):
        model = um.UpdaterModel("19", buildId, branch, currentVersion=version, repository=repository)
        self.found = []
        self.errors = []
        model.newBuildFound.connect(self.found.append)
        model.newBuildError.connect(lambda: self.errors.append(True))
        return model

    def test_master_build_checks_nightly(self):
        model = self.model("refs/heads/master")
        self.assertEqual(model.latestBuildUrl.toString(),
                         "https://api.github.com/repos/eclipse-cyclonedds/cyclonedds-insight/releases/tags/nightly")
        reply = FakeReply(nightly_release())
        model.checkForUpdateRequestFinished(reply)
        self.assertEqual(self.found, ["nightly"])
        self.assertTrue(reply.deleted)

    def test_tag_build_checks_latest_release(self):
        model = self.model("refs/tags/11.1.0")
        self.assertTrue(model.latestBuildUrl.toString().endswith("/releases/latest"))
        model.checkForUpdateRequestFinished(FakeReply(tagged_release("11.1.0")))
        self.assertEqual(self.found, [""])

    def test_repository_comes_from_the_build(self):
        model = self.model("refs/heads/master", repository="someone/fork")
        self.assertEqual(model.getRepositoryOwner(), "someone")
        self.assertEqual(model.getRepositoryName(), "fork")
        self.assertIn("/repos/someone/fork/", model.latestBuildUrl.toString())

    def test_invalid_repository_falls_back_to_upstream(self):
        model = self.model("refs/heads/master", repository="n/a/b")
        self.assertEqual(model.getRepositoryOwner(), "eclipse-cyclonedds")

    def test_malformed_response_reports_error(self):
        model = self.model("refs/heads/master")
        model.checkForUpdateRequestFinished(FakeReply({"message": "Not Found"}))
        self.assertEqual(self.found, [])
        self.assertEqual(self.errors, [True])

    def test_network_error_reports_error(self):
        model = self.model("refs/heads/master")
        model.checkForUpdateRequestFinished(
            FakeReply({}, error=QNetworkReply.NetworkError.ContentNotFoundError))
        self.assertEqual(self.errors, [True])


if __name__ == "__main__":
    unittest.main()
