"""Fetch checked native build inputs. zlib also requires its release signature."""

import base64
import hashlib
from http.client import HTTPException, IncompleteRead
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


MAX_BYTES = 20_000_000
MAX_ATTEMPTS = 3
MAX_REDIRECTS = 5
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
IO_TIMEOUT = 25
READ_BUDGET = 60
ZLIB_URL = 'https://zlib.net/zlib-1.4.tar.gz'
ZLIB_FALLBACK = 'https://github.com/madler/zlib/releases/download/v1.4/zlib-1.4.tar.gz'
SOURCE_MIRRORS = {
    'zlib': ZLIB_FALLBACK,
    'ncurses': 'https://mirrors.kernel.org/gnu/ncurses/ncurses-6.6.tar.gz',
}
ZLIB_SHA256 = '02dd159783677a749c04adbdd02b55b8a2bcc7e054f51b76b549199a916ad584'
# The publisher's detached .asc and the matching public key for Mark Adler.
ZLIB_SIGNATURE_SHA256 = 'db39f00c5546358d34521f7c98bb082c3322af123db0ddb53910a57b6439301f'
ZLIB_SIGNER = '5ED46A6721D365587791E2AA783FCD8E58BCAFBA'
ZLIB_SIGNATURE = Path(__file__).with_name('zlib-1.4-signature.json')
SOURCES = (
    ('sqlite', '3.54.1', 'https://sqlite.org/2026/sqlite-autoconf-3540100.tar.gz',
     '926ef8d3eab93fbf6e06011901273eec076b25594a4e1cdadd50c987f4f6d64e'),
    ('ncurses', '6.6', 'https://ftp.gnu.org/gnu/ncurses/ncurses-6.6.tar.gz',
     '355b4cbbed880b0381a04c46617b7656e362585d52e9cf84a67e2009b749ff11'),
    ('util-linux', '2.42.4', 'https://www.kernel.org/pub/linux/utils/util-linux/v2.42/util-linux-2.42.4.tar.xz',
     'fbd62a100ab7bb8746ba0661255c3c48185b1e9021507c624da01fbc696330ec'),
    ('zlib', '1.4', ZLIB_URL, ZLIB_SHA256),
)


class ManualRedirects(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # Return the original response as HTTPError before urllib parses Location or reads the body.
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


open_source = build_opener(ManualRedirects()).open


def _public_url(url):
    url = urlsplit(url)
    # Release-asset redirects may carry short-lived credentials in the query.
    return urlunsplit((url.scheme, url.hostname or '', url.path, '', ''))


def _retryable_status(status):
    return status in (408, 429) or status is not None and 500 <= status < 600


def _download_once(url):
    received = bytearray()
    body_read = False
    request_url = url
    status = None
    final_url = None
    declared = None
    reason = None
    retryable = False
    deadline = monotonic() + READ_BUDGET
    try:
        for redirects in range(MAX_REDIRECTS + 1):
            status = final_url = None
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError()
            request = Request(request_url, headers={'User-Agent': 'BINANA-offline-build/1.0'})
            try:
                response = open_source(request, timeout=min(IO_TIMEOUT, remaining))
            except HTTPError as error:
                response = error
            with response:
                status = response.status
                final_url = response.geturl()
                if urlsplit(final_url).scheme != 'https':
                    reason = 'insecure final URL'
                    break
                if status in REDIRECT_STATUSES:
                    if redirects == MAX_REDIRECTS:
                        reason = 'HTTPS redirect limit reached'
                        break
                    location = response.headers.get('Location')
                    if not location:
                        reason = 'redirect response is missing Location'
                        break
                    try:
                        target = urlsplit(urljoin(final_url, location))
                    except ValueError:
                        reason = 'invalid HTTPS redirect URL'
                        break
                    if target.scheme != 'https' or not target.hostname or target.username is not None:
                        reason = 'HTTPS redirect required'
                        break
                    request_url = target.geturl()
                    continue

                declared = response.headers.get('Content-Length')
                while len(received) <= MAX_BYTES:
                    if monotonic() >= deadline:
                        raise TimeoutError()
                    chunk = response.read1(min(65536, MAX_BYTES + 1 - len(received)))
                    body_read = True
                    if not chunk:
                        break
                    received.extend(chunk)
                break
    except (OSError, HTTPException) as error:
        if isinstance(error, IncompleteRead):
            received.extend(error.partial[:MAX_BYTES + 1 - len(received)])
        detail = getattr(error, 'reason', error)
        reason = type(detail).__name__
        retryable = not isinstance(detail, ssl.SSLError) and (
            status in (None, 200) or _retryable_status(status)
        )
    if reason is None:
        if len(received) > MAX_BYTES:
            reason = 'response exceeds byte limit'
        elif status != 200:
            reason = 'unsuccessful HTTP response'
            retryable = _retryable_status(status)
        elif declared is not None and (declared.strip().lstrip('0') or '0') != str(len(received)):
            reason = 'incomplete HTTP response'
            retryable = True
    receipt = {
        'requested_url': _public_url(url),
        'attempted_url': _public_url(request_url),
        'final_url': _public_url(final_url) if final_url is not None else None,
        'http_status': status,
        'bytes': len(received),
        'sha256': hashlib.sha256(received).hexdigest() if received or body_read else None,
    }
    return bytes(received), receipt, reason, retryable


def _report_failure(name, expected_sha256, receipt, reason, attempt=None):
    event = dict(receipt, event='native source download failed', source=name,
                 expected_sha256=expected_sha256, reason=reason)
    if attempt is not None:
        event['attempt'] = attempt
    print(json.dumps(event, sort_keys=True), file=sys.stderr, flush=True)


def download_checked(name, urls, expected_sha256):
    for url in urls:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            payload, receipt, reason, retryable = _download_once(url)
            if reason is None:
                if receipt['sha256'] == expected_sha256:
                    return payload, receipt
                reason = 'SHA-256 mismatch'
            _report_failure(name, expected_sha256, receipt, reason, attempt)
            # A digest mismatch moves to a separately reviewed source. Only
            # transient transport failures retry the same URL.
            if not retryable or attempt == MAX_ATTEMPTS:
                break
            sleep(attempt)
    raise RuntimeError(f'No verified native source could be downloaded: {name}')


def verify_zlib_signature(payload):
    try:
        release = json.loads(ZLIB_SIGNATURE.read_text(encoding='utf-8'))
        keyring = base64.b64decode(release['keyring_base64'], validate=True)
        signature = base64.b64decode(release['signature_base64'], validate=True)
    except (OSError, KeyError, TypeError, ValueError):
        raise RuntimeError('zlib release signature inputs are invalid') from None
    if hashlib.sha256(signature).hexdigest() != ZLIB_SIGNATURE_SHA256:
        raise RuntimeError('zlib release signature SHA-256 mismatch')
    with tempfile.TemporaryDirectory(prefix='zlib-signature-') as temporary:
        workspace = Path(temporary)
        (workspace / 'publisher.gpg').write_bytes(keyring)
        (workspace / 'zlib.asc').write_bytes(signature)
        (workspace / 'zlib.tar.gz').write_bytes(payload)
        # An empty home and a single reviewed public key exclude ambient keys.
        result = subprocess.run(
            ['gpgv', '--homedir', '.', '--keyring', './publisher.gpg',
             '--status-fd', '1', 'zlib.asc', 'zlib.tar.gz'],
            cwd=workspace, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
    fingerprints = [line.split()[2] for line in result.stdout.splitlines()
                    if line.startswith('[GNUPG:] VALIDSIG ') and len(line.split()) >= 3]
    if result.returncode or fingerprints != [ZLIB_SIGNER]:
        raise RuntimeError('zlib release signature could not be verified with the pinned signer')


def materialize(destination, manifest_path):
    manifest = []
    for name, version, url, expected in SOURCES:
        urls = (url, SOURCE_MIRRORS[name]) if name in SOURCE_MIRRORS else (url,)
        payload, receipt = download_checked(name, urls, expected)
        record = dict(name=name, version=version, url=url, sha256=expected)
        if name == 'zlib':
            try:
                verify_zlib_signature(payload)
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                _report_failure(name, expected, receipt, 'release signature verification failed')
                raise RuntimeError('zlib release signature verification failed') from error
            record.update(
                signature_sha256=ZLIB_SIGNATURE_SHA256, signer_fingerprint=ZLIB_SIGNER,
                download_url=receipt['requested_url'], final_url=receipt['final_url'],
            )
        (destination / url.rsplit('/', 1)[1]).write_bytes(payload)
        manifest.append(record)
    manifest_path.write_text(json.dumps({'sources': manifest}, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    materialize(Path.cwd(), Path('/opt/native/share/binana-native-runtime.json'))
