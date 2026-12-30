#!/usr/bin/env python3
"""Validate built OwnGoal CLI packages. This does not replace device tests."""
import argparse
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile

VROOT_PACKAGES = {'wiki.qaq.fish', 'wiki.qaq.uutils'}
# Pure POSIX-sh utility stand-ins explicitly allowed in usr/bin on RootHide;
# CLI launchers in usr/bin on RootHide must be Mach-O executables so non-vroot
# callers do not hit kernel ENOENT on an unprefixed #!/bin/sh shebang.
ROOTHIDE_USR_BIN_SCRIPTS = {
    ('wiki.qaq.uutils', 'usr/bin/getent'),
}
MAINTAINER_SCRIPTS = ('preinst', 'postinst', 'prerm', 'postrm')
ENTITLEMENTS = [
    'platform-application',
    'com.apple.private.security.no-sandbox',
    'com.apple.private.security.storage.AppBundles',
    'com.apple.private.security.storage.AppDataContainers',
]


def private_build_paths():
    paths = {
        str(Path.home()).encode(),
        b'/Users/runner/work',
        b'/home/runner/work',
    }
    for name in ('GITHUB_WORKSPACE', 'RUNNER_TEMP'):
        if value := os.environ.get(name):
            paths.add(os.path.normpath(value).encode())
            paths.add(os.path.realpath(value).encode())
    return sorted(path for path in paths if path not in {b'', b'/'})


def embeds_path(contents, path):
    """Match a directory itself or descendants without prefix collisions."""
    return re.search(re.escape(path) + rb'(?=/|\x00|$)', contents) is not None


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def audit_script(path, label, expected_shebang):
    text = path.read_text()
    lines = text.splitlines()
    require(bool(lines) and lines[0] == expected_shebang,
            f'{label}: wrong script interpreter (expected {expected_shebang})')
    require('@PREFIX@' not in text, f'{label}: unresolved prefix')


def audit(deb):
    package = run('dpkg-deb', '-f', str(deb), 'Package')
    architecture = run('dpkg-deb', '-f', str(deb), 'Architecture')
    require(architecture in {'iphoneos-arm64', 'iphoneos-arm64e'}, 'unknown layout')
    roothide = architecture == 'iphoneos-arm64e'
    expected_shell = '#!' + ('' if roothide else '/var/jb') + '/bin/sh'
    with tempfile.TemporaryDirectory(prefix='binpack-audit-') as scratch:
        scratch_path = Path(scratch)
        tree = scratch_path / 'data'
        control_dir = scratch_path / 'control'
        tree.mkdir()
        subprocess.run(['dpkg-deb', '-x', str(deb), str(tree)], check=True)
        subprocess.run(['dpkg-deb', '-e', str(deb), str(control_dir)], check=True)

        maintainer_scripts = 0
        for script_name in MAINTAINER_SCRIPTS:
            script_path = control_dir / script_name
            if not script_path.exists():
                continue
            require(script_path.is_file() and not script_path.is_symlink(),
                    f'DEBIAN/{script_name}: must be a regular file')
            require(os.access(script_path, os.X_OK),
                    f'DEBIAN/{script_name}: lacks execute mode')
            audit_script(script_path, f'DEBIAN/{script_name}', expected_shell)
            maintainer_scripts += 1

        root = tree if roothide else tree / 'var/jb'
        require((root / 'usr/bin').is_dir(), 'missing usr/bin in expected layout')
        if roothide:
            require(not (root / 'var/jb').exists(), 'RootHide package contains rootless tree')
        else:
            require(not (tree / 'usr').exists(), 'rootless package contains unprefixed usr')
        executables = libraries = scripts = 0
        for item in tree.rglob('*'):
            if item.is_symlink() or not item.is_file():
                continue
            with item.open('rb') as stream:
                header = stream.read(32)
            require(item.is_relative_to(root),
                    f'{item.relative_to(tree)}: file outside expected layout root')
            relative = str(item.relative_to(root))
            if header.startswith(b'#!') and os.access(item, os.X_OK):
                if (
                    roothide
                    and relative.startswith('usr/bin/')
                    and (package, relative) not in ROOTHIDE_USR_BIN_SCRIPTS
                ):
                    require(
                        False,
                        f'{relative}: RootHide usr/bin executable must be a Mach-O launcher, '
                        'not a shebang script',
                    )
                audit_script(item, relative, expected_shell)
                scripts += 1
            if not header.startswith(b'\xcf\xfa\xed\xfe'):
                continue
            contents = item.read_bytes()
            for private_path in private_build_paths():
                require(not embeds_path(contents, private_path),
                        f'{relative}: embeds private build path')
            require(os.access(item, os.X_OK), f'{relative}: Mach-O lacks execute mode')
            require(run('lipo', '-archs', str(item)) == 'arm64', f'{relative}: wrong CPU')
            build = run('vtool', '-show-build', str(item))
            require(re.search(r'^\s*platform (IOS|2)$', build, re.M), f'{relative}: not iOS')
            dependencies = run('otool', '-L', str(item)).splitlines()[1:]
            dependencies = [line.strip().split(' (compatibility')[0] for line in dependencies]
            vroot = any('libvroot' in dep for dep in dependencies)
            if not roothide:
                require(not vroot, f'{relative}: rootless loads vroot')
            else:
                require(not any(dep.startswith('/var/jb/') for dep in dependencies),
                        f'{relative}: RootHide dependency uses /var/jb')
                require(not any('libroot.dylib' in dep for dep in dependencies),
                        f'{relative}: RootHide Mach-O must not hard-link libroot.dylib')
            filetype = int.from_bytes(header[12:16], 'little')
            if filetype == 2:  # MH_EXECUTE
                executables += 1
                signed = subprocess.check_output(['ldid', '-e', str(item)])
                entitlements = plistlib.loads(signed)
                for key in ENTITLEMENTS:
                    require(entitlements.get(key) is True, f'{relative}: missing {key}')
                require(entitlements.get('com.apple.private.security.container-required') is False,
                        f'{relative}: container-required must be false')
                if package == 'wiki.qaq.codex':
                    require(entitlements.get('com.apple.developer.kernel.extended-virtual-addressing') is True,
                            f'{relative}: missing V8 address-space entitlement')
                if package in VROOT_PACKAGES:
                    require(vroot == roothide, f'{relative}: wrong vroot flavor')
                    if roothide:
                        require('@loader_path/.jbroot/usr/lib/libvrootapi.dylib' in dependencies,
                                f'{relative}: wrong vroot loader path')
            else:
                libraries += 1
        require(executables > 0, 'no executable payload')
        if package == 'wiki.qaq.fish':
            for alias in ['fish_indent', 'fish_key_reader']:
                require(os.path.samefile(root / 'usr/bin/fish', root / 'usr/bin' / alias),
                        f'{alias}: not a hard link to final fish')
        if package == 'wiki.qaq.claude':
            require((root / 'usr/libexec/claude/s.dylib').is_file(), 'Claude shim missing')
        if package == 'wiki.qaq.kk':
            require((root / 'usr/libexec/kk/kwwk_KWWKAI.bundle').is_dir(), 'kk catalog missing')
        print(
            f'PASS {deb.name}: {executables} executable(s), {libraries} library/libraries, '
            f'{scripts} script(s), {maintainer_scripts} maintainer script(s)'
        )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('packages', nargs='+', type=Path)
    args = parser.parse_args()
    failures = 0
    for package_file in args.packages:
        try:
            audit(package_file)
        except (ValueError, OSError, subprocess.CalledProcessError, plistlib.InvalidFileException) as error:
            failures += 1
            print(f'FAIL {package_file.name}: {error}')
    raise SystemExit(bool(failures))
