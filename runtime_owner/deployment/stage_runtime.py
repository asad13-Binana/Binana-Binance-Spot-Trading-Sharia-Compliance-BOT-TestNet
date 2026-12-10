"""Carry Python's extra shared libraries and their real Debian package records."""
import shutil
import subprocess
from pathlib import Path

root = Path('/runtime-extra')
# The distroless base supplies libgcc and libstdc++. Stage the patched libc and loader together.
# SQLite, curses/tinfo, UUID and zlib come from the pinned native source stage.
packages = ('libc6', 'libbz2-1.0', 'libdb5.3', 'libffi8', 'libgdbm6',
            'libgdbm-compat4', 'libgomp1', 'liblzma5', 'libreadline8',
            'libssl3', 'libzstd1', 'ca-certificates', 'tzdata')
for package in packages:
    paths = subprocess.check_output(['dpkg-query', '-L', package], text=True).splitlines()
    for item in paths:
        source = Path(item)
        if source.is_file() and (package == 'libc6' or '.so' in source.name or source.name == 'copyright'
                                 or source.is_relative_to('/usr/share/zoneinfo')):
            destination = root / source.relative_to('/')
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination, follow_symlinks=False)
    record = subprocess.check_output(['dpkg-query', '-s', package], text=True)
    destination = root / 'var/lib/dpkg/status.d' / package
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(record)
    if package in ('libc6', 'ca-certificates', 'tzdata'):
        sums = subprocess.check_output(['dpkg-query', '--control-path', package, 'md5sums'], text=True).strip()
        shutil.copyfile(sums, destination.with_suffix('.md5sums'))

# The Debian post-install hook generates the CA bundle used by distroless.
bundle = Path('/etc/ssl/certs/ca-certificates.crt')
target = root / bundle.relative_to('/')
target.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(bundle, target)
