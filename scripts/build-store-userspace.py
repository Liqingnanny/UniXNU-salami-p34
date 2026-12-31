#!/usr/bin/env python3
"""Stage Phase 3+4 userspace stack into the Data addon (all --pagesize 4096 for salami 4K kernel):
  - AppleAuthStore:
      * auth-lib/libunixnu_apple_auth_store.dylib  (union-mounted onto /usr/lib)
      * wifi-bin/unixnu-anisetted + daemons/org.unixnu.anisetted.plist
      * wifi-bin/unixnu-sapd + wifi-bin/unixnu-fp-engines/ + daemons/org.unixnu.sapd.plist
      * wifi-bin/unixnu-nacd + daemons/org.unixnu.nacd.plist
  - QcomSdx70Baseband:
      * wifi-bin/salami-cellular + bbfw/apticket.der + daemons/org.unixnu.salami.cellular.plist
  - SalamiKeyboardFix (existing one-shot job)
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('output', type=Path)
parser.add_argument('target', choices=('arm64e-apple-ios27.0',))
args = parser.parse_args()
out = args.output.resolve()
wifi_bin = out / 'wifi-bin'
auth_lib = out / 'auth-lib'
bbfw_dir = out / 'bbfw'
daemons = out / 'daemons'
for d in (wifi_bin, auth_lib, bbfw_dir, daemons):
    d.mkdir(parents=True, exist_ok=True)
(out / 'report.json').unlink(missing_ok=True)

PAGESIZE = 4096
sdk = subprocess.run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'],
                     check=True, capture_output=True, text=True).stdout.strip()
entitlements = out / 'store-entitlements.plist'
entitlements.write_bytes(plistlib.dumps({'com.apple.private.security.no-container': True}))


def stage_c(name, source, job, *flags):
    binary = wifi_bin / name
    subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang', '-target', args.target, '-isysroot', sdk,
                    '-std=c11', '-D_DARWIN_C_SOURCE', '-Wall', '-Wextra', '-Werror', '-O2',
                    str(root / 'package' / source), '-o', str(binary), *flags], check=True)
    label = 'org.unixnu.' + name.replace('-', '.', 1)
    subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGESIZE), '--identifier', label,
                    '--entitlements', str(entitlements), str(binary)], check=True)
    subprocess.run(['codesign', '--verify', '--strict', str(binary)], check=True)
    job = {'Label': label, 'ProgramArguments': ['/usr/libexec/' + name], 'RunAtLoad': True, **job}
    (daemons / (label + '.plist')).write_bytes(plistlib.dumps(job, fmt=plistlib.FMT_XML, sort_keys=False))
    return binary, job


def _der_wrap(tag: bytes, body: bytes) -> bytes:
    size = len(body)
    if size < 0x80:
        length = bytes([size])
    else:
        n = (size.bit_length() + 7) // 8
        length = bytes([0x80 | n]) + size.to_bytes(n, 'big')
    return tag + length + body


def _der_private_tag(name: str) -> bytes:
    num = int.from_bytes(name.encode('ascii'), 'big')
    digits = []
    while True:
        digits.insert(0, num & 0x7F)
        num >>= 7
        if not num:
            break
    return bytes([0xFF] + [d | 0x80 for d in digits[:-1]] + digits[-1:])


def _der_int(val: int) -> bytes:
    return _der_wrap(b'\x02', val.to_bytes(val.bit_length() // 8 + 1, 'big'))


def _der_named(name: str, val_der: bytes) -> bytes:
    return _der_wrap(_der_private_tag(name), _der_wrap(b'\x30', _der_wrap(b'\x16', name.encode('ascii')) + val_der))


def build_unsigned_im4m(board_id: int = 0x08, chip_id: int = 0x8150, ecid: int = 1) -> bytes:
    props = b''.join(
        _der_named(k, _der_int(v))
        for k, v in (('BORD', board_id), ('CEPO', 0), ('CHIP', chip_id), ('ECID', ecid), ('SDOM', 1))
    )
    manifest = _der_named('MANB', _der_wrap(b'\x31', _der_named('MANP', _der_wrap(b'\x31', props))))
    return _der_wrap(
        b'\x30',
        _der_wrap(b'\x16', b'IM4M') + _der_int(0) + _der_wrap(b'\x31', manifest)
        + _der_wrap(b'\x04', b'') + _der_wrap(b'\x30', b''),
    )


# 1. Existing keyboard loop fix
kb_bin, kb_job = stage_c('salami-keyboard-fix', 'SalamiKeyboardFix.c',
                         {'UserName': 'mobile', 'EnablePressuredExit': False},
                         '-framework', 'CoreFoundation')

# 2. AppleAuthStore (4K pagesize: compat dylib + anisetted + sapd/fp-engines + nacd)
unixnu_root = Path(os.environ.get('UNIXNU_ROOT') or (root.parent / 'UniXNU')).resolve()
deps_cache = unixnu_root / '.cache/apple-auth-deps'
deps_cache.mkdir(parents=True, exist_ok=True)
auth_dir = root / 'drivers/AppleAuthStore'
if not (auth_dir / 'scripts/build-compat.py').is_file():
    raise SystemExit(f'Missing drivers/AppleAuthStore at {auth_dir}')

compat_stage = out / 'compat-stage'
subprocess.run([sys.executable, str(auth_dir / 'scripts/build-compat.py'),
                '--output', str(compat_stage),
                '--target', args.target,
                '--pagesize', str(PAGESIZE)], check=True)
shutil.copy2(compat_stage / 'lib/libunixnu_apple_auth_store.dylib',
             auth_lib / 'libunixnu_apple_auth_store.dylib')

subprocess.run([sys.executable, str(auth_dir / 'scripts/build-anisetted.py'),
                '--cache-dir', str(deps_cache),
                '--output', str(wifi_bin / 'unixnu-anisetted'),
                '--target', args.target,
                '--pagesize', str(PAGESIZE),
                '--sign'], check=True)
shutil.copy2(auth_dir / 'anisetted/org.unixnu.anisetted.plist',
             daemons / 'org.unixnu.anisetted.plist')

auth_bins = ['unixnu-anisetted']
if os.environ.get('UNIXNU_ENABLE_SAPD', '1') == '1':
    fp_engines = wifi_bin / 'unixnu-fp-engines'
    fp_engines.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, str(auth_dir / 'sapd/scripts/build-sapd.py'),
                    '--cache-dir', str(deps_cache / 'unicorn-ios'),
                    '--output', str(wifi_bin / 'unixnu-sapd'),
                    '--pagesize', str(PAGESIZE),
                    '--sign'], check=True)
    subprocess.run([sys.executable, str(auth_dir / 'sapd/scripts/fetch-fp-engines.py'),
                    '--cache-dir', str(deps_cache / 'fp-engines'),
                    '--output', str(fp_engines)], check=True)
    subprocess.run([sys.executable, str(auth_dir / 'sapd/scripts/fetch-aoskit.py'),
                    '--cache-dir', str(deps_cache / 'aoskit'),
                    '--output', str(fp_engines)], check=True)
    shutil.copy2(auth_dir / 'sapd/org.unixnu.sapd.plist',
                 daemons / 'org.unixnu.sapd.plist')
    auth_bins.append('unixnu-sapd')

if os.environ.get('UNIXNU_ENABLE_NACD', '1') == '1':
    subprocess.run([sys.executable, str(auth_dir / 'nacd/scripts/build-nacd.py'),
                    '--cache-dir', str(deps_cache / 'nacd'),
                    '--unicorn-cache-dir', str(deps_cache / 'unicorn-ios'),
                    '--output', str(wifi_bin / 'unixnu-nacd'),
                    '--pagesize', str(PAGESIZE),
                    '--sign'], check=True)
    shutil.copy2(auth_dir / 'nacd/org.unixnu.nacd.plist',
                 daemons / 'org.unixnu.nacd.plist')
    auth_bins.append('unixnu-nacd')

# 3. QcomCellularAgent (salami-cellular + offline apticket.der IM4M fallback)
bb_dir = root / 'drivers/QcomSdx70Baseband'
cell_src = bb_dir / 'userspace/QcomCellularAgent.mm'
if not cell_src.is_file():
    raise SystemExit(f'Missing {cell_src}')
cell_bin = wifi_bin / 'salami-cellular'
subprocess.run([
    'xcrun', '--sdk', 'iphoneos', 'clang++',
    '-target', args.target,
    '-isysroot', sdk,
    '-std=c++17', '-O2', '-g0', '-fobjc-arc',
    '-Wall', '-Wextra', '-Wno-unused-parameter', '-Wno-deprecated-declarations',
    '-DQCOM_CELLULAR_AGENT_LABEL="org.unixnu.salami.cellular"',
    '-DQCOM_CELLULAR_AGENT_PATH="/usr/libexec/salami-cellular"',
    '-DQCOM_BBFW_MANIFEST_PATH="/private/var/ngpu/bbfw/manifest.hex"',
    '-DQCOM_BBFW_APTICKET_PATH="/private/var/ngpu/bbfw/apticket.der"',
    '-DQCOM_CELLULAR_LINK_IOKIT=1',
    f'-I{bb_dir / "commcenter"}',
    f'-I{bb_dir / "userspace"}',
    str(cell_src),
    '-lz',
    '-framework', 'Foundation',
    '-framework', 'IOKit',
    '-framework', 'CoreTelephony',
    '-framework', 'SystemConfiguration',
    '-o', str(cell_bin),
], check=True)
cell_bin.chmod(0o755)
cell_ent = out / 'cellular-entitlements.plist'
cell_ent.write_bytes(plistlib.dumps({
    'com.apple.private.security.no-container': True,
    'platform-application': True,
    'com.apple.SystemConfiguration.SCDynamicStore-write-access': True,
    'com.apple.coretelephony.Identity.get': True,
    'com.apple.CommCenter.fine-grained': ['spi'],
}))
subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGESIZE),
                '--digest-algorithm', 'sha256', '--identifier', 'org.unixnu.salami.cellular',
                '--entitlements', str(cell_ent), str(cell_bin)], check=True)
subprocess.run(['codesign', '--verify', '--strict', str(cell_bin)], check=True)
(bbfw_dir / 'apticket.der').write_bytes(build_unsigned_im4m(board_id=0x08, chip_id=0x8150, ecid=1))
(daemons / 'org.unixnu.salami.cellular.plist').write_bytes(plistlib.dumps({
    'Label': 'org.unixnu.salami.cellular',
    'ProgramArguments': ['/usr/libexec/salami-cellular'],
    'RunAtLoad': True,
    'KeepAlive': True,
    'ThrottleInterval': 3,
    'UserName': 'root',
    'ProcessType': 'Interactive',
}, fmt=plistlib.FMT_XML, sort_keys=False))

report = {
    'pagesize': PAGESIZE,
    'directories': {
        'wifi-bin': 'wifi-bin',
        'auth-lib': 'auth-lib',
        'bbfw': 'bbfw',
    },
    'daemons_prefix': 'daemons',
    'auth_binaries': auth_bins,
    'cellular_sha256': hashlib.sha256(cell_bin.read_bytes()).hexdigest(),
    'keyboard_fix_sha256': hashlib.sha256(kb_bin.read_bytes()).hexdigest(),
}
(out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
print('Staged Phase 3+4 store/auth/cellular runtime:', out)
