#!/usr/bin/env python3
"""Stage and combine two isolated x86_64 ImmortalWrt build outputs."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

VARIANTS = ("musl", "glibc")
MAX_SITE_BYTES = 1_000_000_000
SAFE_FEED = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*")
SAFE_APK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+~-]*\.apk")
SAFE_FIRMWARE = re.compile(r"immortalwrt-[A-Za-z0-9_.+~-]+")
TARGET_PACKAGES = Path("targets/x86/64/packages")
ARCH_PACKAGES = Path("packages/x86_64")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(path):
    return path.is_file() and not path.is_symlink()


def empty_dir(path):
    require(not path.exists() or (path.is_dir() and not path.is_symlink()
                                 and not any(path.iterdir())), f"Output is not empty: {path}")
    path.mkdir(parents=True, exist_ok=True)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_config(source, libc):
    require(libc in VARIANTS, f"Unexpected libc: {libc}")
    config = (source / ".config").read_text().splitlines()
    for option in (
        f'CONFIG_LIBC="{libc}"', f"CONFIG_USE_{libc.upper()}=y",
        "CONFIG_TARGET_x86_64=y", "CONFIG_USE_APK=y",
        "CONFIG_SIGNED_PACKAGES=y", "CONFIG_SIGN_EACH_PACKAGE=y", "CONFIG_PER_FEED_REPO=y",
    ):
        require(option in config, f"Wrong build configuration: missing {option}")
    other = VARIANTS[1 - VARIANTS.index(libc)]
    require(f"CONFIG_USE_{other.upper()}=y" not in config,
            "Both libc implementations are enabled")


def freeze_feeds(source, output):
    """Resolve moving git feeds once; release inputs already use pinned commits."""
    lines = []
    for line in source.read_text().splitlines():
        parts = line.split()
        if parts and parts[0] in ("src-git", "src-git-full"):
            require(len(parts) == 3, f"Unexpected git feed format: {line}")
            kind, name, url = parts
            if "^" in url:
                require(re.fullmatch(r"[0-9a-f]{40}", url.rsplit("^", 1)[1]),
                        f"Expected a full pinned feed commit: {name}")
            else:
                url, sep, branch = url.partition(";")
                ref = f"refs/heads/{branch}" if sep else "HEAD"
                result = subprocess.check_output(
                    ["git", "ls-remote", "--exit-code", url, ref], text=True).splitlines()
                require(len(result) == 1, f"Could not resolve {name}: {ref}")
                sha = result[0].split()[0]
                require(re.fullmatch(r"[0-9a-f]{40}", sha), f"Invalid commit for {name}")
                url = f"{url}^{sha}"
            line = f"{kind} {name} {url}"
        lines.append(line)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines) + "\n")


def target_output_dir(source, libc):
    # rules.mk appends the libc suffix to BIN_DIR (the target directory),
    # not OUTPUT_DIR. Shared feed packages still live under bin/packages.
    require(libc in VARIANTS, f"Unexpected libc: {libc}")
    subtarget = "64" if libc == "musl" else "64-glibc"
    return source / "bin" / "targets" / "x86" / subtarget


def stage_firmware(source, output, libc):
    check_config(source, libc)
    target = target_output_dir(source, libc)
    require(target.is_dir(), f"Missing x86/64 {libc} firmware output: {target}")
    empty_dir(output)
    firmware = output / "firmware"
    info = output / "buildinfo"
    firmware.mkdir()
    info.mkdir()
    for path in sorted(target.iterdir()):
        if not regular(path):
            continue
        if path.name.endswith((".manifest", ".buildinfo")):
            shutil.copyfile(path, info / path.name)
        elif SAFE_FIRMWARE.fullmatch(path.name):
            shutil.copyfile(path, firmware / path.name)
    require(any(firmware.iterdir()), "No ImmortalWrt firmware images")
    require(any(info.iterdir()), "No build information")
    require((target / "sha256sums").is_file(), "Missing firmware checksums")
    shutil.copyfile(target / "sha256sums", firmware / "sha256sums")
    verify_firmware(firmware)


def stage_pages(source, output, libc, site_url, commit, run_url):
    check_config(source, libc)
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Invalid source commit")
    require(site_url.startswith("https://"), "Missing HTTPS Pages URL")
    public_key = source / "public-key.pem"
    require(regular(public_key), "Missing signing public key")
    pem = public_key.read_bytes()
    require(b"-----BEGIN PUBLIC KEY-----" in pem and b"PRIVATE KEY" not in pem,
            "Expected only a public signing key")
    apk = source / "staging_dir/host/bin/apk"
    require(apk.is_file(), "Missing build host APK tool")
    package_root = source / "bin" / ARCH_PACKAGES
    target_root = target_output_dir(source, libc) / "packages"
    require(package_root.is_dir(), f"Missing {libc} feed directory: {package_root}")
    require(target_root.is_dir(), f"Missing {libc} target APK directory: {target_root}")
    candidates = [(TARGET_PACKAGES, target_root)]
    for feed in sorted(package_root.iterdir()):
        if feed.is_dir():
            require(SAFE_FEED.fullmatch(feed.name) and not feed.is_symlink(),
                    f"Unsafe feed directory: {feed.name}")
            candidates.append((ARCH_PACKAGES / feed.name, feed))

    empty_dir(output)
    entries = []
    with tempfile.TemporaryDirectory(prefix="apk-keys-") as tmp:
        key_dir = Path(tmp)
        (key_dir / "public-key.pem").write_bytes(pem)
        for relative, folder in candidates:
            require(not folder.is_symlink(), f"Unexpected symlink: {folder}")
            packages = sorted(folder.glob("*.apk"))
            if not packages:
                require(relative != TARGET_PACKAGES, "Missing target APKs")
                continue
            index = folder / "packages.adb"
            require(regular(index) and index.stat().st_size > 0,
                    f"Missing signed index: {folder}")
            for package in packages:
                require(regular(package) and package.stat().st_size > 0
                        and SAFE_APK.fullmatch(package.name), f"Invalid APK: {package}")
            # Use only the configured public key; never bypass signature checks.
            for batch in [[index]] + [packages[i:i + 100] for i in range(0, len(packages), 100)]:
                subprocess.run([str(apk), "--keys-dir", str(key_dir), "--quiet",
                                "verify", *map(str, batch)], check=True)
            dest = output / relative
            dest.mkdir(parents=True)
            for path in [index, *packages]:
                shutil.copyfile(path, dest / path.name)
            for name in ("index.json", "Packages.manifest", "Packages.bom.cdx.json"):
                if regular(folder / name):
                    shutil.copyfile(folder / name, dest / name)
            entries.append({"index": str(relative / "packages.adb"),
                            "packages": len(packages),
                            "system": relative == TARGET_PACKAGES or relative.name == "base"})
    require(any(not entry["system"] for entry in entries), "Missing non-system feeds")
    (output / "keys").mkdir()
    (output / "keys/public-key.pem").write_bytes(pem)
    # Only the selected variant appears in any recommended source list.
    prefix = f"{site_url.rstrip('/')}/{libc}"
    lines = [f"# {libc} x86_64 only; NEVER mix musl and glibc packages."]
    for entry in entries:
        url = f"{prefix}/{entry['index']}"
        lines.append(f"# {url}" if entry["system"] else url)
    (output / "repositories.list").write_text("\n".join(lines) + "\n")
    metadata = {"libc": libc, "architecture": "x86_64", "source_commit": commit,
                "config_sha256": digest(source / ".config"),
                "feeds_sha256": digest(source / "feeds.conf"),
                "run_url": run_url, "feeds": entries}
    (output / "build.json").write_text(json.dumps(metadata, indent=2) + "\n")
    links = "".join(f'<li><a href="{html.escape(e["index"])}">{html.escape(e["index"])}</a>'
                    f' ({e["packages"]} APKs)</li>' for e in entries)
    (output / "index.html").write_text(
        f'<!doctype html><meta charset="utf-8"><title>ImmortalWrt {libc} APK feed</title>'
        f'<h1>ImmortalWrt x86_64 {libc}</h1>'
        '<p><strong>Use only on matching firmware. musl and glibc packages are incompatible.</strong> '
        'Base and target feeds are commented out by default; do not bulk-upgrade system or kernel packages.</p>'
        f'<p>Source: <code>{commit}</code> · <a href="{html.escape(run_url, quote=True)}">Build</a></p>'
        '<p><a href="repositories.list">Repositories list</a> · '
        '<a href="keys/public-key.pem">Signing public key</a> · <a href="build.json">Build info</a></p>'
        f'<ul>{links}</ul>\n')
    print(f"{libc}: {sum(entry['packages'] for entry in entries)} verified APKs")


def combine_pages(artifacts, output):
    empty_dir(output)
    metadata = {}
    for libc in VARIANTS:
        folder = artifacts / f"apk-repository-{libc}"
        data = json.loads((folder / "build.json").read_text())
        require(data["libc"] == libc and data["architecture"] == "x86_64",
                f"Artifact libc mismatch: {folder}")
        require(all(not path.is_symlink() for path in folder.rglob("*")),
                "Unexpected symlink in Pages artifact")
        for entry in data["feeds"]:
            require(regular(folder / entry["index"]), "Missing APK index in Pages artifact")
        require(regular(folder / "repositories.list"), "Missing repositories list")
        require(regular(folder / "keys/public-key.pem"), "Missing public key")
        require(not any(b"PRIVATE KEY" in p.read_bytes()
                        for p in folder.rglob("*.pem")), "Private key in artifact")
        metadata[libc] = data
    for field in ("source_commit", "feeds_sha256", "run_url"):
        require(metadata["musl"][field] == metadata["glibc"][field],
                f"Build variants do not share {field}")
    require((artifacts / "apk-repository-musl/keys/public-key.pem").read_bytes() ==
            (artifacts / "apk-repository-glibc/keys/public-key.pem").read_bytes(),
            "Variants use different signing keys")
    for libc in VARIANTS:
        shutil.copytree(artifacts / f"apk-repository-{libc}", output / libc)
    # Preserve the previously published musl URLs for existing clients.
    # Explicit variant-specific URLs are canonical; the root never serves glibc.
    for name in ("targets", "packages", "keys"):
        shutil.copytree(output / "musl" / name, output / name)
    shutil.copyfile(output / "musl/repositories.list", output / "repositories.list")
    shutil.copyfile(output / "musl/build.json", output / "build.json")
    (output / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><title>ImmortalWrt APK repositories</title>'
        '<h1>ImmortalWrt x86_64 APK repositories</h1>'
        '<p><strong>Choose the C library matching your firmware. Never mix musl and glibc.</strong></p>'
        '<ul><li><a href="musl/">musl</a> · <a href="musl/repositories.list">repositories.list</a></li>'
        '<li><a href="glibc/">glibc</a> · <a href="glibc/repositories.list">repositories.list</a></li></ul>'
        '<p>Existing root package URLs continue to serve musl only.</p>\n')
    total = sum(p.stat().st_size for p in output.rglob("*") if p.is_file())
    require(total < MAX_SITE_BYTES, f"Combined Pages site exceeds 1 GB: {total} bytes")
    print(f"Combined Pages site: {total} bytes")


def verify_firmware(folder):
    """Require each selected image to match the original build manifest."""
    sums = {}
    for line in (folder / "sha256sums").read_text().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if match:
            checksum, name = match.groups()
            sums[name.removeprefix("./")] = checksum
    files = sorted(p for p in folder.iterdir() if SAFE_FIRMWARE.fullmatch(p.name))
    require(files, f"No firmware files: {folder}")
    for file in files:
        require(regular(file) and file.stat().st_size > 0, f"Invalid firmware: {file}")
        require(digest(file) == sums.get(file.name), f"Firmware checksum mismatch: {file.name}")
    return files


def combine_release(artifacts, output):
    empty_dir(output)
    for libc in VARIANTS:
        folder = artifacts / f"openwrt-firmware-{libc}"
        require(folder.is_dir(), f"Missing firmware artifact: {folder}")
        files = verify_firmware(folder)
        checksums = []
        for file in files:
            # GitHub Release assets share a flat namespace.
            name = f"{libc}-{file.name}"
            shutil.copyfile(file, output / name)
            checksums.append(f"{digest(output / name)}  {name}")
        (output / f"sha256sums-{libc}").write_text("\n".join(checksums) + "\n")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    config = sub.add_parser("check-config")
    config.add_argument("source", type=Path)
    config.add_argument("libc", choices=VARIANTS)
    lock = sub.add_parser("freeze-feeds")
    lock.add_argument("source", type=Path)
    lock.add_argument("output", type=Path)
    stage = sub.add_parser("stage")
    stage.add_argument("source", type=Path)
    stage.add_argument("firmware", type=Path)
    stage.add_argument("pages", type=Path)
    stage.add_argument("libc", choices=VARIANTS)
    stage.add_argument("site_url")
    stage.add_argument("source_commit")
    stage.add_argument("run_url")
    for command in ("combine-pages", "combine-release"):
        parser = sub.add_parser(command)
        parser.add_argument("artifacts", type=Path)
        parser.add_argument("output", type=Path)
    args = cli.parse_args()
    try:
        if args.command == "check-config":
            check_config(args.source, args.libc)
        elif args.command == "freeze-feeds":
            freeze_feeds(args.source, args.output)
        elif args.command == "stage":
            source = args.source.resolve()
            stage_pages(source, args.pages, args.libc, args.site_url, args.source_commit, args.run_url)
            stage_firmware(source, args.firmware, args.libc)
        elif args.command == "combine-pages":
            combine_pages(args.artifacts, args.output)
        else:
            combine_release(args.artifacts, args.output)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        cli.exit(1, f"Publication refused: {exc}\n")


if __name__ == "__main__":
    main()
