#!/usr/bin/env python3
"""Render the device-specific KernelSU module offline. Never install or contact a device."""
import hashlib
import os
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    serial = os.environ.get('HERMES_DEVICE_SERIAL', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', serial):
        raise SystemExit('Set HERMES_DEVICE_SERIAL for the verified target device.')
    root = Path(__file__).resolve().parents[1]
    template = root / 'tools/ksu-hermes'
    output = root / 'build/m2'
    supervisor = output / 'supervisor'
    if not supervisor.is_file() or supervisor.is_symlink():
        raise SystemExit('Build and verify the supervisor first.')
    digest = hashlib.sha256(supervisor.read_bytes()).hexdigest()
    if digest not in (template / 'service.sh').read_text():
        raise SystemExit('Supervisor differs from the approved service.sh digest. Review the build before packaging.')
    contents = {}
    for name in ('customize.sh', 'service.sh', 'module.prop', 'skip_mount'):
        data = (template / name).read_bytes()
        if name.endswith('.sh') and data.count(b'@DEVICE_SERIAL@') != 1:
            raise SystemExit('Unexpected module template.')
        contents[name] = data.replace(b'@DEVICE_SERIAL@', serial.encode('ascii'))
    os.umask(0o077)
    path = output / 'ksu-hermes.zip'
    with ZipFile(path, 'x', compression=ZIP_DEFLATED) as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    print('Created private build/m2/ksu-hermes.zip for this device only.')


if __name__ == '__main__':
    main()
