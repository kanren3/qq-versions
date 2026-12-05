import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from scripts import sync_qq_release as sync


class SyncReleaseTests(unittest.TestCase):
    targets = ("windows-x64", "windows-x86", "windows-arm64")
    filenames = ("first.exe", "second.exe", "third.exe")
    base_url = "https://qqdl.gtimg.cn/qqfile/QQNTV2/test/"

    def run_sync(self, failures=None, *, dry_run=False, exists=False, signing_failure=None):
        failures = failures or {}
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        output_dir = directory / "release"
        output_dir.mkdir()
        github_output = directory / "github-output.txt"
        payloads = {name: f"installer: {name}".encode() for name in self.filenames}
        requests = []
        config = sync.ConfigCandidate("https://config.invalid/pcConfig.json", {
            "Windows": {
                "version": "1.0",
                "updateDate": "2026-12-02",
                "ntDownloadX64Url": self.base_url + self.filenames[0],
                "ntDownloadUrl": self.base_url + self.filenames[1],
                "ntDownloadARMUrl": self.base_url + self.filenames[2],
            },
        })
        # A previous run's installer must not leak into this release's assets.
        for filename in failures:
            (output_dir / filename).write_bytes(b"stale installer")

        def urlopen(request, timeout):
            if request.full_url == sync.SIGN_API_URL:
                url = json.loads(request.data)["url"]
                if url == self.base_url + str(signing_failure):
                    return io.BytesIO(b'{"retcode": 1}')
                return io.BytesIO(json.dumps({
                    "retcode": 0, "data": {"url": url + "?signed=1"},
                }).encode())
            self.assertTrue(request.full_url.endswith("?signed=1"))
            filename = request.full_url.split("?")[0].rsplit("/", 1)[1]
            requests.append(filename)
            if filename in failures:
                raise failures[filename]
            return io.BytesIO(payloads[filename])

        argv = ["sync_qq_release.py", "--targets", ",".join(self.targets),
                "--output-dir", str(output_dir)]
        if dry_run:
            argv.append("--dry-run")
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.dict(os.environ, {"GITHUB_OUTPUT": str(github_output),
                                    "QQ_FORCE_RELEASE": "false", "QQ_DRY_RUN": "false"}),
            patch.object(sync, "fetch_configs", return_value=[config]),
            patch.object(sync, "github_release_exists", return_value=exists),
            patch.object(sync.urllib.request, "urlopen", side_effect=urlopen),
            patch.object(sync.time, "sleep"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(sync.main(), 0)
        return (output_dir, github_output.read_text(encoding="utf-8"),
                stderr.getvalue(), requests, payloads)

    def assert_release_assets(self, directory, outputs, payloads, successful):
        expected_assets = [str(directory / name) for name in successful]
        if successful:
            expected_assets.append(str(directory / "SHA256SUMS.txt"))
        self.assertEqual((directory / "assets.txt").read_text().splitlines(), expected_assets)
        self.assertIn(f"should_release={'true' if successful else 'false'}\n", outputs)
        self.assertFalse(list(directory.glob("*.tmp")))
        if successful:
            expected_checksums = [
                f"{hashlib.sha256(payloads[name]).hexdigest()}  {name}"
                for name in sorted(successful)
            ]
            self.assertEqual((directory / "SHA256SUMS.txt").read_text().splitlines(),
                             expected_checksums)
            for name in successful:
                self.assertEqual((directory / name).read_bytes(), payloads[name])
                self.assertIn(str(directory / name), outputs)
        else:
            self.assertFalse((directory / "SHA256SUMS.txt").exists())
            self.assertIn("asset_paths=\n", outputs)

    def test_404_at_each_position_keeps_other_packages(self):
        for index, failed in enumerate(self.filenames):
            with self.subTest(failed=failed):
                error = urllib.error.HTTPError(self.base_url + failed, 404, "Not Found", {}, None)
                directory, outputs, warnings, requests, payloads = self.run_sync({failed: error})
                successful = [name for name in self.filenames if name != failed]
                self.assert_release_assets(directory, outputs, payloads, successful)
                expected_requests = [name for name in self.filenames
                                     for _ in range(3 if name == failed else 1)]
                self.assertEqual(requests, expected_requests)
                self.assertIn(f"skipping {self.targets[index]}", warnings)
                self.assertIn("404", warnings)
                self.assertNotIn(str(directory / failed), outputs)
                body = (directory / "release_body.md").read_text(encoding="utf-8")
                included, skipped = body.split("## Skipped downloads", 1)
                self.assertNotIn(failed, included)
                self.assertIn(self.targets[index], skipped)
                self.assertIn(failed, skipped)
                self.assertIn("404", skipped)
                for name in successful:
                    self.assertIn(name, included)

    def test_all_downloads_fail_without_creating_release(self):
        failures = {name: urllib.error.HTTPError(self.base_url + name, 404, "Not Found", {}, None)
                    for name in self.filenames}
        directory, outputs, warnings, requests, payloads = self.run_sync(failures)
        self.assert_release_assets(directory, outputs, payloads, [])
        self.assertEqual(requests, [name for name in self.filenames for _ in range(3)])
        self.assertIn("No packages downloaded successfully", warnings)
        body = (directory / "release_body.md").read_text(encoding="utf-8")
        included, skipped = body.split("## Skipped downloads", 1)
        for target in self.targets:
            self.assertNotIn(f"| `{target}`", included)
            self.assertIn(target, skipped)

    def test_all_downloads_succeed(self):
        directory, outputs, warnings, requests, payloads = self.run_sync()
        self.assert_release_assets(directory, outputs, payloads, self.filenames)
        self.assertEqual(requests, list(self.filenames))
        self.assertEqual(warnings, "")
        body = (directory / "release_body.md").read_text(encoding="utf-8")
        self.assertNotIn("Skipped downloads", body)
        for target in self.targets:
            self.assertIn(f"| `{target}`", body)

    def test_transport_errors_do_not_block_other_packages(self):
        failed = self.filenames[1]
        errors = (urllib.error.URLError("connection failed"), TimeoutError("timed out"),
                  sync.http.client.IncompleteRead(b"partial", 10))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                directory, outputs, warnings, requests, payloads = self.run_sync({failed: error})
                self.assert_release_assets(directory, outputs, payloads,
                                           [self.filenames[0], self.filenames[2]])
                self.assertEqual(requests[-1], self.filenames[2])
                self.assertIn(str(error), warnings)

    def test_signing_failure_does_not_block_other_packages(self):
        failed = self.filenames[1]
        directory, outputs, warnings, requests, payloads = self.run_sync(signing_failure=failed)
        successful = [self.filenames[0], self.filenames[2]]
        self.assert_release_assets(directory, outputs, payloads, successful)
        self.assertEqual(requests, successful)
        self.assertIn("Could not sign QQ download URL", warnings)

    def test_dry_run_does_not_download_or_publish(self):
        directory, outputs, warnings, requests, payloads = self.run_sync(dry_run=True)
        self.assert_release_assets(directory, outputs, payloads, [])
        self.assertEqual(requests, [])
        self.assertEqual(warnings, "")

    def test_existing_release_does_not_download_or_publish(self):
        directory, outputs, warnings, requests, payloads = self.run_sync(exists=True)
        self.assert_release_assets(directory, outputs, payloads, [])
        self.assertEqual(requests, [])
        self.assertEqual(warnings, "")


if __name__ == "__main__":
    unittest.main()
