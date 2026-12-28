"""Real apk-tools v3 integration tests.

Run with APK_BIN=/path/to/apk python3 -m unittest discover -s scripts/ci -v.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import publish

APK_BIN = os.environ.get("APK_BIN")
COMMIT = "a" * 40
URL = "https://coolkids.github.io/immortalwrt"
RUN = "https://github.com/Coolkids/immortalwrt/actions/runs/1"
IMAGE = "immortalwrt-x86-64-generic-erofs-combined.img.gz"


class OutputLayoutTests(unittest.TestCase):
    def test_paths_agree_with_actual_build_rules(self):
        # Evaluate the repository's rules.mk directly with x86/64 config
        # variables. No OpenWrt toolchain or package build is required.
        source = Path(__file__).resolve().parents[2]
        makefile = (
            f"TOPDIR:={source}\n"
            "include $(TOPDIR)/rules.mk\n"
            "paths:\n"
            '\t@printf "%s\\n" "$(BIN_DIR)" "$(PACKAGE_DIR)" '
            '"$(OUTPUT_DIR)/packages/$(ARCH_PACKAGES)"\n'
        )
        for libc in ("musl", "glibc"):
            with self.subTest(libc=libc):
                actual = subprocess.check_output(
                    ["make", "-s", "-f", "-", "paths",
                     "CONFIG_TARGET_BOARD=x86", "CONFIG_TARGET_SUBTARGET=64",
                     "CONFIG_TARGET_ARCH_PACKAGES=x86_64", "CONFIG_ARCH=x86_64",
                     "CONFIG_BINARY_FOLDER=", "CONFIG_EXTERNAL_TOOLCHAIN=",
                     f"CONFIG_LIBC={libc}",
                     f"CONFIG_USE_MUSL={'y' if libc == 'musl' else ''}",
                     f"CONFIG_USE_GLIBC={'y' if libc == 'glibc' else ''}"],
                    input=makefile, text=True, cwd=source).splitlines()
                target = publish.target_output_dir(source, libc)
                self.assertEqual(actual, [str(target), str(target / "packages"),
                                          str(source / "bin" / publish.ARCH_PACKAGES)])


class FeedLockTests(unittest.TestCase):
    def test_lock_branch_head_and_existing_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "feeds.conf.default"
            output = Path(tmp) / "feeds.conf"
            source.write_text("# comment\nsrc-git packages https://example.com/a.git\n"
                              "src-git luci https://example.com/b.git;master\n"
                              f"src-git custom https://example.com/c.git^{COMMIT}\n")
            with patch("publish.subprocess.check_output",
                       side_effect=[f"{'b' * 40}\tHEAD\n",
                                    f"{'c' * 40}\trefs/heads/master\n"]) as git:
                publish.freeze_feeds(source, output)
            self.assertEqual(git.call_count, 2)
            self.assertIn(f"a.git^{'b' * 40}", output.read_text())
            self.assertIn(f"b.git^{'c' * 40}", output.read_text())
            self.assertIn(f"c.git^{COMMIT}", output.read_text())

    def test_lock_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "feeds.conf.default"
            output = Path(tmp) / "feeds.conf"
            source.write_text("src-git packages https://example.com/a.git\n")
            with patch("publish.subprocess.check_output", return_value=""):
                with self.assertRaises(ValueError):
                    publish.freeze_feeds(source, output)
            self.assertFalse(output.exists())


@unittest.skipUnless(APK_BIN and Path(APK_BIN).is_file(), "Set APK_BIN to real apk-tools v3")
class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / "private-key.pem"
        self.keys = self.root / "keys"
        self.keys.mkdir()
        self.public = self.keys / "public-key.pem"
        self.keypair(self.private, self.public)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.release_artifacts = self.root / "release-artifacts"
        self.release_artifacts.mkdir()

    @staticmethod
    def keypair(private, public):
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey",
                        "-noout", "-out", str(private)], check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", str(private), "-pubout", "-out",
                        str(public)], check=True, capture_output=True)

    def make_source(self, libc):
        root = self.root / libc
        root.mkdir()
        (root / ".config").write_text(f'CONFIG_LIBC="{libc}"\n'
                                     f"CONFIG_USE_{libc.upper()}=y\n"
                                     "CONFIG_TARGET_x86_64=y\nCONFIG_USE_APK=y\n"
                                     "CONFIG_SIGNED_PACKAGES=y\nCONFIG_SIGN_EACH_PACKAGE=y\n"
                                     "CONFIG_PER_FEED_REPO=y\n")
        (root / "feeds.conf").write_text(f"src-git packages https://example.com/a.git^{COMMIT}\n")
        (root / "public-key.pem").write_bytes(self.public.read_bytes())
        binary = root / "staging_dir/host/bin/apk"
        binary.parent.mkdir(parents=True)
        binary.symlink_to(Path(APK_BIN).resolve())
        # Independent fixture: glibc changes the target directory only,
        # not the generic feed directory or the published URL structure.
        target = root / ("bin/targets/x86/64-glibc" if libc == "glibc"
                         else "bin/targets/x86/64")
        for feed in (target / "packages", root / "bin/packages/x86_64/base",
                     root / "bin/packages/x86_64/packages"):
            feed.mkdir(parents=True)
            # Same APK filename (including legal ~), but variant-specific contents.
            payload = self.root / f"payload-{libc}-{feed.name}"
            payload.mkdir(exist_ok=True)
            (payload / "libc-marker").write_text(libc)
            pkg = feed / "test-2026.12.28~abcd-r1.apk"
            subprocess.run([APK_BIN, "--keys-dir", str(self.keys), "--sign", str(self.private),
                            "mkpkg", "--info", "name:test", "--info", "version:2026.12.28~abcd-r1",
                            "--info", "arch:x86_64", "--files", str(payload), "--output", str(pkg)],
                           check=True, capture_output=True)
            subprocess.run([APK_BIN, "--keys-dir", str(self.keys), "--sign", str(self.private),
                            "mkndx", "--output", str(feed / "packages.adb"), str(pkg)],
                           check=True, capture_output=True)
            # Only approved artifact files must be copied, never this secret.
            (feed / "private-key.pem").write_bytes(self.private.read_bytes())
        (target / IMAGE).write_text(f"firmware-{libc}")
        (target / "config.buildinfo").write_text(libc)
        (target / "sha256sums").write_text(f"{publish.digest(target / IMAGE)} *{IMAGE}\n")
        return root

    def stage(self, libc, root=None):
        root = root or self.make_source(libc)
        output = self.artifacts / f"apk-repository-{libc}"
        firmware = self.root / f"build-{libc}"
        publish.stage_pages(root, output, libc, URL, COMMIT, RUN)
        publish.stage_firmware(root, firmware, libc)
        (firmware / "firmware").rename(self.release_artifacts / f"openwrt-firmware-{libc}")
        return output

    def stage_both(self):
        for libc in publish.VARIANTS:
            self.stage(libc)

    def test_dual_pages_and_release(self):
        self.stage_both()
        site = self.root / "site"
        publish.combine_pages(self.artifacts, site)
        relative = publish.ARCH_PACKAGES / "packages/test-2026.12.28~abcd-r1.apk"
        self.assertNotEqual((site / "musl" / relative).read_bytes(),
                            (site / "glibc" / relative).read_bytes())
        self.assertEqual((site / relative).read_bytes(), (site / "musl" / relative).read_bytes())
        self.assertEqual((site / "repositories.list").read_bytes(),
                         (site / "musl/repositories.list").read_bytes())
        for libc in publish.VARIANTS:
            urls = (site / libc / "repositories.list").read_text()
            self.assertIn(f"{URL}/{libc}/packages/x86_64/packages/packages.adb", urls)
            self.assertIn(f"# {URL}/{libc}/targets/x86/64/packages/packages.adb", urls)
            self.assertIn(f"# {URL}/{libc}/packages/x86_64/base/packages.adb", urls)
            other = "musl" if libc == "glibc" else "glibc"
            self.assertNotIn(f"{URL}/{other}/", urls)
            for path in (site / libc).rglob("*.apk"):
                subprocess.run([APK_BIN, "--keys-dir", str(self.keys), "verify", str(path)],
                               check=True, capture_output=True)
            for path in (site / libc).rglob("packages.adb"):
                subprocess.run([APK_BIN, "--keys-dir", str(self.keys), "verify", str(path)],
                               check=True, capture_output=True)
        self.assertFalse(list(site.rglob("private-key.pem")))
        output = self.root / "release"
        publish.combine_release(self.release_artifacts, output)
        self.assertEqual(len(list(output.iterdir())), 4)
        for libc in publish.VARIANTS:
            self.assertEqual((output / f"{libc}-{IMAGE}").read_text(), f"firmware-{libc}")
            subprocess.run(["sha256sum", "-c", f"sha256sums-{libc}"], cwd=output,
                           check=True, capture_output=True)

    def test_glibc_cli_uses_actual_target_and_ignores_musl_decoy(self):
        root = self.make_source("glibc")
        musl = self.make_source("musl")
        shutil.copytree(musl / "bin/targets/x86/64", root / "bin/targets/x86/64")
        pages = self.root / "glibc-pages"
        firmware = self.root / "glibc-firmware"
        subprocess.run([sys.executable, str(Path(publish.__file__).resolve()),
                        "stage", str(root), str(firmware), str(pages),
                        "glibc", URL, COMMIT, RUN], check=True, capture_output=True)
        self.assertEqual((firmware / "firmware" / IMAGE).read_text(), "firmware-glibc")
        package = "test-2026.12.28~abcd-r1.apk"
        self.assertEqual((pages / publish.TARGET_PACKAGES / package).read_bytes(),
                         (root / "bin/targets/x86/64-glibc/packages" / package).read_bytes())
        self.assertNotEqual((pages / publish.TARGET_PACKAGES / package).read_bytes(),
                            (root / "bin/targets/x86/64/packages" / package).read_bytes())
        self.assertFalse((pages / "targets/x86/64-glibc").exists())

    def test_missing_variant_target_does_not_fall_back(self):
        for libc, actual, wrong in (("glibc", "64-glibc", "64"),
                                    ("musl", "64", "64-glibc")):
            with self.subTest(libc=libc):
                root = self.make_source(libc)
                target = root / "bin/targets/x86"
                (target / actual).rename(target / wrong)
                with self.assertRaisesRegex(ValueError, f"Missing {libc} target APK directory"):
                    self.stage(libc, root)
                with self.assertRaisesRegex(ValueError, f"Missing x86/64 {libc} firmware output"):
                    publish.stage_firmware(root, self.root / f"missing-{libc}", libc)

    def test_wrong_libc(self):
        root = self.make_source("musl")
        with self.assertRaisesRegex(ValueError, "configuration"):
            self.stage("glibc", root)

    def test_wrong_key(self):
        root = self.make_source("musl")
        self.keypair(self.root / "wrong.pem", root / "public-key.pem")
        with self.assertRaises(subprocess.CalledProcessError):
            self.stage("musl", root)

    def test_tampered_apk(self):
        root = self.make_source("glibc")
        package = next((root / "bin" / publish.ARCH_PACKAGES / "packages").glob("*.apk"))
        package.write_bytes(b"tampered")
        with self.assertRaises(subprocess.CalledProcessError):
            self.stage("glibc", root)

    def test_missing_target_index(self):
        root = self.make_source("musl")
        (root / "bin" / publish.TARGET_PACKAGES / "packages.adb").unlink()
        with self.assertRaisesRegex(ValueError, "Missing signed index"):
            self.stage("musl", root)

    def test_missing_variant_cannot_publish(self):
        self.stage("musl")
        with self.assertRaises(OSError):
            publish.combine_pages(self.artifacts, self.root / "site")
        with self.assertRaisesRegex(ValueError, "Missing firmware artifact"):
            publish.combine_release(self.release_artifacts, self.root / "release")

    def test_mismatched_pinned_feeds(self):
        self.stage_both()
        path = self.artifacts / "apk-repository-glibc/build.json"
        data = json.loads(path.read_text())
        data["feeds_sha256"] = "different"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "feeds_sha256"):
            publish.combine_pages(self.artifacts, self.root / "site")

    def test_wrong_artifact_libc(self):
        self.stage_both()
        path = self.artifacts / "apk-repository-glibc/build.json"
        data = json.loads(path.read_text())
        data["libc"] = "musl"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "libc mismatch"):
            publish.combine_pages(self.artifacts, self.root / "site")

    def test_invalid_firmware_checksum(self):
        self.stage_both()
        (self.release_artifacts / "openwrt-firmware-glibc" / IMAGE).write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            publish.combine_release(self.release_artifacts, self.root / "release")

    def test_pages_size_limit(self):
        self.stage_both()
        with patch("publish.MAX_SITE_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "1 GB"):
                publish.combine_pages(self.artifacts, self.root / "site")


if __name__ == "__main__":
    unittest.main()
