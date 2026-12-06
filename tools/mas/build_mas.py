#!/usr/bin/env python3

import argparse
import configparser
import fnmatch
import io
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile


HELPER_SUFFIX_MAP = {
    "nwjs Helper.app": "helper",
    "nwjs Helper (Renderer).app": "helper.renderer",
    "nwjs Helper (GPU).app": "helper.gpu",
    "nwjs Helper (Plugin).app": "helper.plugin",
    "nwjs Helper (Alerts).app": "helper.alerts",
}

MACH_O_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
}


class BuildMasError(RuntimeError):
    pass


def read_plist(path):
    with open(path, "rb") as fp:
        return plistlib.load(fp)


def write_plist(data, path):
    with open(path, "wb") as fp:
        plistlib.dump(data, fp, fmt=plistlib.FMT_XML, sort_keys=True)


def resolve_from_config(config_file, target_path):
    if os.path.isabs(target_path):
        return target_path
    config_dir = os.path.dirname(os.path.abspath(config_file))
    candidate = os.path.join(config_dir, target_path)
    if os.path.exists(candidate):
        return candidate
    return target_path


def is_macho_binary(filepath):
    if os.path.islink(filepath) or not os.path.isfile(filepath):
        return False
    try:
        with open(filepath, "rb") as fp:
            header = fp.read(4)
        if header in MACH_O_MAGICS:
            return True
        mode = os.stat(filepath).st_mode
        ext = os.path.splitext(filepath)[1].lower()
        if ext in (".dylib", ".so", ".node"):
            return True
        if ext in (
            ".plist",
            ".strings",
            ".pak",
            ".dat",
            ".bin",
            ".json",
            ".js",
            ".mjs",
            ".cjs",
            ".css",
            ".html",
            ".icns",
            ".png",
            ".jpg",
            ".svg",
            ".txt",
            ".md",
            ".nib",
            ".car",
        ):
            return False
        return bool(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    except OSError:
        return False


def walk_files(root_dir, pattern):
    matches = []
    if not os.path.isdir(root_dir):
        return matches
    for root, dirnames, filenames in os.walk(root_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(root, d))]
        for dirname in fnmatch.filter(dirnames, pattern):
            matches.append(os.path.join(root, dirname))
        for filename in fnmatch.filter(filenames, pattern):
            matches.append(os.path.join(root, filename))
    return sorted(matches)


def derive_nested_bundle_id(main_bundle_id, plist_path):
    norm = plist_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 3 and parts[-1] == "Info.plist" and parts[-2] == "Contents":
        enclosing = parts[-3]
    elif len(parts) >= 2 and parts[-1] == "Info.plist":
        enclosing = parts[-2]
    else:
        enclosing = ""

    if enclosing in HELPER_SUFFIX_MAP:
        return "%s.%s" % (main_bundle_id, HELPER_SUFFIX_MAP[enclosing])

    helper_match = re.match(r"^nwjs Helper \(([^)]+)\)\.app$", enclosing)
    if helper_match:
        tag = re.sub(r"[^a-z0-9]+", ".", helper_match.group(1).lower()).strip(".")
        return "%s.helper.%s" % (main_bundle_id, tag)

    if enclosing.endswith("Helper EH.app"):
        return "%s.helper.eh" % main_bundle_id
    if enclosing.endswith("Helper NP.app"):
        return "%s.helper.np" % main_bundle_id
    if enclosing.endswith("Helper.app"):
        return "%s.helper" % main_bundle_id
    if enclosing == "app_mode_loader.app":
        return "%s.app_mode_loader" % main_bundle_id
    if enclosing.endswith(".xpc"):
        xpc_name = os.path.splitext(enclosing)[0]
        return "%s.%s" % (main_bundle_id, xpc_name)
    if "nwjs Framework.framework" in norm or enclosing == "Resources":
        return "%s.framework" % main_bundle_id
    return None


def generate_infoplist_strings_file(filepath, items):
    with io.open(filepath, "w", encoding="utf-16") as fd:
        for key, val in items:
            escaped = val.replace("\\", "\\\\").replace('"', '\\"')
            fd.write('%s = "%s";\n' % (key, escaped))


class MasBuilder:
    def __init__(self, args, runner=None):
        self.args = args
        self.verbose = bool(getattr(args, "verbose", False))
        self.dry_run = bool(getattr(args, "dry_run", False))
        self._runner = runner
        self._bundle_id = None
        self.commands_executed = []

    def info(self, msg):
        if self.verbose:
            print("[INFO] %s" % msg)

    def run_cmd(self, argv):
        self.info(" ".join(argv))
        self.commands_executed.append(list(argv))
        if self.dry_run:
            return
        if self._runner is not None:
            rc = self._runner(argv)
            if rc != 0:
                raise BuildMasError("Command failed with exit code %d: %s" % (rc, " ".join(argv)))
            return
        try:
            subprocess.run(argv, check=True)
        except subprocess.CalledProcessError as exc:
            raise BuildMasError(
                "Command failed with exit code %d: %s" % (exc.returncode, " ".join(argv))
            ) from exc

    def check_options(self, config, section, required_options):
        missing = [opt for opt in required_options if not config.has_option(section, opt)]
        if missing:
            raise BuildMasError(
                "Missed options in [%s]: %s" % (section, ", ".join(missing))
            )

    def read_config(self):
        if not os.path.isfile(self.args.config_file):
            raise BuildMasError("%s does not exist" % self.args.config_file)
        config = configparser.ConfigParser(interpolation=None)
        config.optionxform = str
        with io.open(self.args.config_file, "r", encoding="utf-8") as fp:
            config.read_file(fp)
        self.check_options(config, "Sign", ["ApplicationIdentity"])
        if self.args.pkg:
            self.check_options(config, "Package", ["InstallerIdentity"])
        return config

    def copy_to_output(self):
        if not os.path.isdir(self.args.input):
            raise BuildMasError("Input app bundle does not exist: %s" % self.args.input)
        if os.path.abspath(self.args.input) == os.path.abspath(self.args.output):
            raise BuildMasError("Input and output app paths must be distinct")
        if os.path.exists(self.args.output):
            shutil.rmtree(self.args.output)
        shutil.copytree(self.args.input, self.args.output, symlinks=True)

    def main_info_plist_path(self):
        return os.path.join(self.args.output, "Contents", "Info.plist")

    def get_bundle_id(self):
        if self._bundle_id is None:
            plist = read_plist(self.main_info_plist_path())
            if "CFBundleIdentifier" not in plist or not plist["CFBundleIdentifier"]:
                raise BuildMasError("CFBundleIdentifier missing in Contents/Info.plist")
            self._bundle_id = plist["CFBundleIdentifier"]
        return self._bundle_id

    def get_from_info_plist(self, key, default=None):
        plist = read_plist(self.main_info_plist_path())
        return plist.get(key, default)

    def patch_info_plist(self, config):
        replaces = []
        if config.has_section("Info.plist"):
            for key, val in config.items("Info.plist"):
                if key == "CFBundleExecutable":
                    continue
                replaces.append((key, val))

        main_plist_path = self.main_info_plist_path()
        main_plist = read_plist(main_plist_path)
        for key, val in replaces:
            main_plist[key] = val
        if "NWTeamID" in main_plist and "ElectronTeamID" not in main_plist:
            main_plist["ElectronTeamID"] = main_plist["NWTeamID"]
        write_plist(main_plist, main_plist_path)
        self._bundle_id = main_plist.get("CFBundleIdentifier")
        bundle_id = self.get_bundle_id()

        search_roots = [
            os.path.join(self.args.output, "Contents", "Frameworks"),
            os.path.join(self.args.output, "Contents", "Versions"),
        ]
        for search_root in search_roots:
            for plist_path in walk_files(search_root, "Info.plist"):
                if os.path.islink(plist_path):
                    continue
                nested_id = derive_nested_bundle_id(bundle_id, plist_path)
                if nested_id is None:
                    continue
                nested_plist = read_plist(plist_path)
                old_id = nested_plist.get("CFBundleIdentifier", "")
                nested_plist["CFBundleIdentifier"] = nested_id
                if "NWTeamID" in main_plist:
                    nested_plist["NWTeamID"] = main_plist["NWTeamID"]
                if isinstance(nested_plist.get("XPCService"), dict):
                    svc = nested_plist["XPCService"]
                    if isinstance(svc.get("MachServices"), dict) and old_id:
                        updated_mach = {}
                        for mach_key, mach_val in svc["MachServices"].items():
                            new_key = mach_key.replace(old_id, nested_id)
                            updated_mach[new_key] = mach_val
                        svc["MachServices"] = updated_mach
                write_plist(nested_plist, plist_path)

    def patch_locales(self, config):
        locales = [
            loc.strip()
            for loc in config.get("Resources", "Locales").split(",")
            if loc.strip()
        ]
        for strings_path in walk_files(
            os.path.join(self.args.output, "Contents", "Resources"), "InfoPlist.strings"
        ):
            locale_dir = os.path.dirname(strings_path)
            locale, _ = os.path.splitext(os.path.basename(locale_dir))
            if locale not in locales:
                shutil.rmtree(locale_dir)
            elif config.has_section("Locale %s" % locale):
                generate_infoplist_strings_file(
                    strings_path, config.items("Locale %s" % locale)
                )
            else:
                raise BuildMasError("Missing [Locale %s] section" % locale)

        pak_roots = [
            os.path.join(self.args.output, "Contents", "Frameworks"),
            os.path.join(self.args.output, "Contents", "Versions"),
        ]
        for pak_root in pak_roots:
            for pak_path in walk_files(pak_root, "locale.pak"):
                locale_dir = os.path.dirname(pak_path)
                locale, ext = os.path.splitext(os.path.basename(locale_dir))
                if ext == ".lproj" and locale != "en" and locale not in locales:
                    shutil.rmtree(locale_dir)

    def patch_icon(self, config):
        plist = read_plist(self.main_info_plist_path())
        icon_src = resolve_from_config(
            self.args.config_file, config.get("Resources", "Icon")
        )
        if not os.path.isfile(icon_src):
            raise BuildMasError("Icon file does not exist: %s" % icon_src)
        icon_name = plist.get("CFBundleIconFile", "app.icns")
        if not icon_name.endswith(".icns"):
            icon_name = "%s.icns" % icon_name
        dest_icon = os.path.join(self.args.output, "Contents", "Resources", icon_name)
        os.makedirs(os.path.dirname(dest_icon), exist_ok=True)
        shutil.copy2(icon_src, dest_icon)

    def embed_provisioning_profile(self, config):
        if not config.has_option("Sign", "ProvisionProfile"):
            return
        profile_path = resolve_from_config(
            self.args.config_file, config.get("Sign", "ProvisionProfile")
        )
        if not os.path.isfile(profile_path):
            raise BuildMasError("ProvisionProfile does not exist: %s" % profile_path)
        dest = os.path.join(self.args.output, "Contents", "embedded.provisionprofile")
        shutil.copy2(profile_path, dest)

    def collect_signing_targets(self):
        standalone_binaries = []
        nested_bundles = []
        frameworks = []

        search_roots = [
            os.path.join(self.args.output, "Contents", "Frameworks"),
            os.path.join(self.args.output, "Contents", "Versions"),
            os.path.join(self.args.output, "Contents", "Resources", "app.nw"),
        ]

        for root_dir in search_roots:
            if not os.path.isdir(root_dir):
                continue
            for current_root, dirnames, filenames in os.walk(root_dir, followlinks=False):
                dirnames[:] = [
                    d for d in dirnames if not os.path.islink(os.path.join(current_root, d))
                ]
                for dirname in dirnames:
                    full_dir = os.path.join(current_root, dirname)
                    if dirname.endswith(".framework"):
                        frameworks.append(full_dir)
                    elif dirname.endswith(".app") or dirname.endswith(".xpc"):
                        nested_bundles.append(full_dir)
                for filename in filenames:
                    full_file = os.path.join(current_root, filename)
                    if os.path.islink(full_file):
                        continue
                    norm_parent = os.path.basename(current_root)
                    if norm_parent == "MacOS":
                        continue
                    if is_macho_binary(full_file):
                        standalone_binaries.append(full_file)

        standalone_binaries.sort(key=lambda p: (-p.count(os.sep), p))
        nested_bundles.sort(key=lambda p: (-p.count(os.sep), p))
        frameworks.sort(key=lambda p: (-p.count(os.sep), p))
        return standalone_binaries, nested_bundles, frameworks

    def build_entitlements(self, config):
        bundle_id = self.get_bundle_id()
        sandbox = config.getboolean("Sign", "Sandbox", fallback=True)
        hardened_runtime = config.getboolean("Sign", "HardenedRuntime", fallback=not sandbox)
        team_id = self.get_from_info_plist("NWTeamID", default=None)
        if not team_id and config.has_section("Info.plist") and config.has_option("Info.plist", "NWTeamID"):
            team_id = config.get("Info.plist", "NWTeamID")
        group_id = "%s.%s" % (team_id, bundle_id) if team_id else bundle_id

        if config.has_option("Sign", "ChildEntitlements"):
            child_path = resolve_from_config(
                self.args.config_file, config.get("Sign", "ChildEntitlements")
            )
            child_entitlements = read_plist(child_path)
        else:
            child_entitlements = {}
            if sandbox:
                child_entitlements["com.apple.security.app-sandbox"] = True
                child_entitlements["com.apple.security.inherit"] = True
            elif hardened_runtime:
                child_entitlements["com.apple.security.cs.allow-jit"] = True
                child_entitlements["com.apple.security.cs.allow-unsigned-executable-memory"] = True
                child_entitlements["com.apple.security.cs.disable-library-validation"] = True

        if config.has_option("Sign", "ParentEntitlements"):
            parent_path = resolve_from_config(
                self.args.config_file, config.get("Sign", "ParentEntitlements")
            )
            parent_entitlements = read_plist(parent_path)
        else:
            parent_entitlements = {}

        if sandbox:
            parent_entitlements["com.apple.security.app-sandbox"] = True
            groups = parent_entitlements.get("com.apple.security.application-groups")
            if isinstance(groups, str):
                resolved = (
                    group_id
                    if groups in ("$GROUPID", "NWTeamID.your.app.bundle.id")
                    else groups.replace("$GROUPID", group_id)
                )
                parent_entitlements["com.apple.security.application-groups"] = [resolved]
            elif isinstance(groups, list):
                resolved_list = [
                    group_id
                    if item in ("$GROUPID", "NWTeamID.your.app.bundle.id")
                    else item.replace("$GROUPID", group_id)
                    for item in groups
                ]
                if group_id not in resolved_list:
                    resolved_list.append(group_id)
                parent_entitlements["com.apple.security.application-groups"] = resolved_list
            else:
                parent_entitlements["com.apple.security.application-groups"] = [group_id]
        elif hardened_runtime:
            parent_entitlements.setdefault("com.apple.security.cs.allow-jit", True)
            parent_entitlements.setdefault(
                "com.apple.security.cs.allow-unsigned-executable-memory", True
            )
            parent_entitlements.setdefault(
                "com.apple.security.cs.disable-library-validation", True
            )

        return parent_entitlements, child_entitlements, hardened_runtime

    def codesign_target(self, identity, target_path, entitlements_path=None, hardened_runtime=False):
        cmd = ["codesign", "--force", "--verbose", "--sign", identity]
        if hardened_runtime:
            cmd.extend(["--options", "runtime", "--timestamp"])
        if entitlements_path:
            cmd.extend(["--entitlements", entitlements_path])
        cmd.append(target_path)
        self.run_cmd(cmd)

    def codesign_app(self, config):
        identity = config.get("Sign", "ApplicationIdentity")
        self.embed_provisioning_profile(config)
        parent_entitlements, child_entitlements, hardened_runtime = self.build_entitlements(
            config
        )
        standalone_binaries, nested_bundles, frameworks = self.collect_signing_targets()

        fd_child, tmp_child = tempfile.mkstemp(suffix=".plist")
        os.close(fd_child)
        fd_parent, tmp_parent = tempfile.mkstemp(suffix=".plist")
        os.close(fd_parent)

        try:
            write_plist(child_entitlements, tmp_child)
            write_plist(parent_entitlements, tmp_parent)

            child_ent_arg = tmp_child if child_entitlements else None
            parent_ent_arg = tmp_parent if parent_entitlements else None

            for binary_path in standalone_binaries:
                self.codesign_target(
                    identity,
                    binary_path,
                    entitlements_path=child_ent_arg,
                    hardened_runtime=hardened_runtime,
                )

            for bundle_path in nested_bundles:
                self.codesign_target(
                    identity,
                    bundle_path,
                    entitlements_path=child_ent_arg,
                    hardened_runtime=hardened_runtime,
                )

            for framework_path in frameworks:
                self.codesign_target(
                    identity,
                    framework_path,
                    entitlements_path=None,
                    hardened_runtime=hardened_runtime,
                )

            self.codesign_target(
                identity,
                self.args.output,
                entitlements_path=parent_ent_arg,
                hardened_runtime=hardened_runtime,
            )
        finally:
            for tmp_path in (tmp_child, tmp_parent):
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)

    def productbuild(self, config):
        installer_identity = config.get("Package", "InstallerIdentity")
        install_path = config.get("Package", "InstallPath", fallback="/Applications")
        self.run_cmd(
            [
                "productbuild",
                "--component",
                self.args.output,
                install_path,
                "--sign",
                installer_identity,
                self.args.pkg,
            ]
        )

    def run(self):
        config = self.read_config()
        self.copy_to_output()

        if not self.args.skip_patching:
            self.patch_info_plist(config)
            if config.has_section("Resources"):
                if config.has_option("Resources", "Locales"):
                    self.patch_locales(config)
                if config.has_option("Resources", "Icon"):
                    self.patch_icon(config)

        self.codesign_app(config)
        if self.args.pkg:
            self.productbuild(config)


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Sign and package NW.js macOS applications for Mac App Store or Developer ID distribution."
    )
    parser.add_argument(
        "-C",
        "--config-file",
        default="build.cfg",
        help="path to configuration file (default: build.cfg)",
    )
    parser.add_argument(
        "-I",
        "--input",
        default="nwjs.app",
        help="path to unsigned input .app bundle (default: nwjs.app)",
    )
    parser.add_argument(
        "-O",
        "--output",
        default="nwjs_output.app",
        help="path to signed output .app bundle (default: nwjs_output.app)",
    )
    parser.add_argument(
        "-S",
        "--skip-patching",
        default=False,
        action="store_true",
        help="run codesign without modifying Info.plist, icon, or locales",
    )
    parser.add_argument(
        "-P",
        "--pkg",
        default=None,
        help="output .pkg path for Mac App Store submission via productbuild",
    )
    parser.add_argument(
        "-V",
        "--verbose",
        default=False,
        action="store_true",
        help="print detailed progress and executed commands",
    )
    parser.add_argument(
        "--dry-run",
        default=False,
        action="store_true",
        help="patch output bundle and validate signing order without invoking codesign/productbuild",
    )
    return parser


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        builder = MasBuilder(args)
        builder.run()
        print("Done.")
        return 0
    except BuildMasError as exc:
        print("[ERROR] %s\nFailed." % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
