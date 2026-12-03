"""Carry Python's extra shared libraries and their real Debian package records."""
import shutil
import subprocess
from pathlib import Path

root = Path('/runtime-extra')
# The distroless base supplies libc, libgcc and libstdc++. Carry patched SSL.
# SQLite, curses/tinfo, UUID and zlib come from the pinned native source stage.
packages = ('libbz2-1.0', 'libdb5.3', 'libffi8', 'libgdbm6',
            'libgdbm-compat4', 'libgomp1', 'liblzma5', 'libreadline8',
            'libssl3', 'libzstd1', 'ca-certificates', 'tzdata')
for package in packages:
    paths = subprocess.check_output(['dpkg-query', '-L', package], text=True).splitlines()
    for item in paths:
        source = Path(item)
        if source.is_file() and ('.so' in source.name or source.name == 'copyright'
                                 or source.is_relative_to('/usr/share/zoneinfo')):
            destination = root / source.relative_to('/')
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination, follow_symlinks=False)
    record = subprocess.check_output(['dpkg-query', '-s', package], text=True)
    destination = root / 'var/lib/dpkg/status.d' / package
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(record)
    if package in ('ca-certificates', 'tzdata'):
        shutil.copyfile(f'/var/lib/dpkg/info/{package}.md5sums', destination.with_suffix('.md5sums'))

# The Debian post-install hook generates the CA bundle used by distroless.
bundle = Path('/etc/ssl/certs/ca-certificates.crt')
target = root / bundle.relative_to('/')
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(bundle, target)
