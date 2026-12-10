from contextlib import redirect_stderr
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request


DEPLOY = Path(__file__).resolve().parents[1] / 'runtime_owner/deployment'
SPEC = importlib.util.spec_from_file_location('download_native_sources', DEPLOY / 'download_native_sources.py')
downloader = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(downloader)
PRIMARY = 'https://zlib.net/zlib-1.4.tar.gz'
FALLBACK = 'https://github.com/madler/zlib/releases/download/v1.4/zlib-1.4.tar.gz'
PAYLOAD = b'validated offline archive fixture'
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()


class Response(io.BytesIO):
    def __init__(self, payload, *, url=PRIMARY, status=200, length=None):
        super().__init__(payload)
        self.url = url
        self.status = status
        self.headers = {'Content-Length': str(length)} if length is not None else {}

    def geturl(self):
        return self.url


class NativeSourceDownloadTests(unittest.TestCase):
    def test_ncurses_mirror_after_primary_outage(self):
        name, version, url, _ = next(s for s in downloader.SOURCES if s[0] == 'ncurses')
        mirror = 'https://mirrors.kernel.org/gnu/ncurses/ncurses-6.6.tar.gz'
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(io.StringIO()):
            root = Path(tmp)
            with (patch.object(downloader, 'SOURCES', ((name, version, url, DIGEST),)),
                  patch.object(downloader, 'sleep'),
                  patch.object(downloader, 'open_source', side_effect=[
                      *[URLError('timeout')] * downloader.MAX_ATTEMPTS,
                      Response(PAYLOAD, url=mirror),
                  ]) as requests):
                downloader.materialize(root, root / 'manifest.json')
            self.assertEqual(requests.call_args.args[0].full_url, mirror)
            self.assertEqual((root / 'ncurses-6.6.tar.gz').read_bytes(), PAYLOAD)

    def test_corrupt_primary_reports_observed_bytes_and_uses_the_pinned_fallback(self):
        corrupt = b'upstream error page'
        primary = Response(corrupt, url=PRIMARY + '?temporary-signature=do-not-log')
        fallback = Response(PAYLOAD, url=FALLBACK)
        trace = io.StringIO()
        with (patch.object(downloader, 'open_source', side_effect=[primary, fallback]) as opener,
              redirect_stderr(trace)):
            received, receipt = downloader.download_checked('zlib', (PRIMARY, FALLBACK), DIGEST)
        self.assertEqual(received, PAYLOAD)
        self.assertEqual(receipt['final_url'], FALLBACK)
        self.assertEqual([call.args[0].full_url for call in opener.call_args_list], [PRIMARY, FALLBACK])
        event = json.loads(trace.getvalue())
        self.assertEqual(event['sha256'], hashlib.sha256(corrupt).hexdigest())
        self.assertEqual(event['bytes'], len(corrupt))
        self.assertEqual(event['http_status'], 200)
        self.assertEqual(event['final_url'], PRIMARY)
        self.assertEqual(event['expected_sha256'], DIGEST)
        self.assertNotIn('do-not-log', trace.getvalue())

    def test_retries_http_and_short_response_before_accepting_the_matching_archive(self):
        trace = io.StringIO()
        outage = HTTPError(PRIMARY, 503, 'Unavailable', {}, Response(b'busy'))
        partial = Response(PAYLOAD[:4], length=len(PAYLOAD))
        with (patch.object(downloader, 'open_source', side_effect=[outage, partial, Response(PAYLOAD)]),
              patch.object(downloader, 'sleep') as backoff, redirect_stderr(trace)):
            received, _ = downloader.download_checked('zlib', (PRIMARY,), DIGEST)
        self.assertEqual(received, PAYLOAD)
        first, second = [json.loads(line) for line in trace.getvalue().splitlines()]
        self.assertEqual((first['http_status'], first['bytes']), (503, 4))
        self.assertEqual(first['sha256'], hashlib.sha256(b'busy').hexdigest())
        self.assertEqual((second['http_status'], second['bytes']), (200, 4))
        self.assertEqual(second['sha256'], hashlib.sha256(PAYLOAD[:4]).hexdigest())
        self.assertEqual([call.args for call in backoff.call_args_list], [(1,), (2,)])

    def test_transport_attempts_are_bounded_and_log_when_no_response_arrived(self):
        trace = io.StringIO()
        with (patch.object(downloader, 'open_source', side_effect=URLError(TimeoutError())) as opener,
              patch.object(downloader, 'sleep') as backoff, redirect_stderr(trace)):
            with self.assertRaises(RuntimeError):
                downloader.download_checked('zlib', (PRIMARY, FALLBACK), DIGEST)
        self.assertEqual(opener.call_count, 6)
        self.assertEqual(backoff.call_count, 4)
        events = [json.loads(line) for line in trace.getvalue().splitlines()]
        self.assertEqual(len(events), 6)
        self.assertTrue(all(e['http_status'] is None and e['sha256'] is None and e['bytes'] == 0 for e in events))
        self.assertTrue(all(e['final_url'] is None for e in events))
        self.assertEqual([e['requested_url'] for e in events], [PRIMARY] * 3 + [FALLBACK] * 3)

    def test_invalid_fallback_and_oversized_response_are_never_accepted(self):
        with (patch.object(downloader, 'open_source', side_effect=[Response(b'bad'), Response(b'also bad')]),
              redirect_stderr(io.StringIO())):
            with self.assertRaises(RuntimeError):
                downloader.download_checked('zlib', (PRIMARY, FALLBACK), DIGEST)
        with (patch.object(downloader, 'MAX_BYTES', len(PAYLOAD) - 1),
              patch.object(downloader, 'open_source', return_value=Response(PAYLOAD)),
              redirect_stderr(io.StringIO())):
            with self.assertRaises(RuntimeError):
                downloader.download_checked('zlib', (PRIMARY,), DIGEST)

    def test_download_rejects_unsafe_redirect_locations(self):
        for location, reason in (
            ('http://zlib.net/test', 'HTTPS redirect required'),
            ('https://[broken', 'invalid HTTPS redirect URL'),
        ):
            with self.subTest(location=location):
                redirect = Response(b'', status=302)
                redirect.headers['Location'] = location
                trace = io.StringIO()
                with (patch.object(downloader, 'open_source', return_value=redirect) as opener,
                      redirect_stderr(trace)):
                    with self.assertRaises(RuntimeError):
                        downloader.download_checked('zlib', (PRIMARY,), DIGEST)
                self.assertEqual(opener.call_count, 1)
                event = json.loads(trace.getvalue())
                self.assertEqual(event['reason'], reason)
                self.assertEqual(event['http_status'], 302)
                self.assertEqual(event['final_url'], PRIMARY)

    def test_https_redirect_body_is_not_read_and_final_url_is_redacted(self):
        redirect = Response(b'unbounded intermediary response', status=302)
        redirect.headers['Location'] = FALLBACK + '?temporary-signature=do-not-log'
        final = Response(PAYLOAD, url=redirect.headers['Location'])
        with (patch.object(redirect, 'read1', side_effect=AssertionError('redirection body was read')),
              patch.object(downloader, 'open_source', side_effect=[redirect, final]) as opener):
            payload, receipt = downloader.download_checked('zlib', (PRIMARY,), DIGEST)
        self.assertEqual(payload, PAYLOAD)
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(receipt['requested_url'], PRIMARY)
        self.assertEqual(receipt['final_url'], FALLBACK)

    def test_stdlib_handler_leaves_redirect_headers_and_body_untouched(self):
        handler = downloader.ManualRedirects()
        for status in (301, 302, 303, 307, 308):
            for location in (FALLBACK, 'https://[broken'):
                with self.subTest(status=status, location=location):
                    with io.BytesIO(b'intermediary response') as body, patch.object(body, 'read') as read:
                        result = getattr(handler, f'http_error_{status}')(
                            Request(PRIMARY), body, status, 'Redirect', {'location': location},
                        )
                    self.assertIsNone(result)
                    read.assert_not_called()

    def test_redirect_chain_is_bounded_without_retrying_a_loop(self):
        def redirect_reply(request, **kwargs):
            response = Response(b'', status=302, url=request.full_url)
            response.headers['Location'] = request.full_url
            return response

        trace = io.StringIO()
        with (patch.object(downloader, 'open_source', side_effect=redirect_reply) as opener,
              redirect_stderr(trace)):
            with self.assertRaises(RuntimeError):
                downloader.download_checked('zlib', (PRIMARY,), DIGEST)
        self.assertEqual(opener.call_count, 6)
        self.assertEqual(json.loads(trace.getvalue())['reason'], 'HTTPS redirect limit reached')

    def test_materialized_provenance_records_the_verified_fallback(self):
        receipt = {'requested_url': FALLBACK, 'final_url': FALLBACK, 'http_status': 200,
                   'bytes': len(PAYLOAD), 'sha256': DIGEST}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'
            with (patch.object(downloader, 'SOURCES', (('zlib', '1.4', PRIMARY, DIGEST),)),
                  patch.object(downloader, 'download_checked', return_value=(PAYLOAD, receipt)),
                  patch.object(downloader, 'verify_zlib_signature')):
                downloader.materialize(root, manifest)
            record = json.loads(manifest.read_text(encoding='utf-8'))['sources'][0]
        self.assertEqual(record['url'], PRIMARY)
        self.assertEqual(record['download_url'], FALLBACK)
        self.assertEqual(record['final_url'], FALLBACK)

    def test_a_success_status_from_another_signer_is_rejected(self):
        forged = subprocess.CompletedProcess([], 0, '[GNUPG:] VALIDSIG ' + 'A' * 40 + '\n', '')
        with patch.object(downloader.subprocess, 'run', return_value=forged):
            with self.assertRaisesRegex(RuntimeError, 'signature'):
                downloader.verify_zlib_signature(PAYLOAD)

    def test_signature_failure_leaves_no_zlib_archive_or_manifest(self):
        receipt = {'final_url': PRIMARY, 'http_status': 200, 'bytes': len(PAYLOAD), 'sha256': DIGEST}
        trace = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'
            with (patch.object(downloader, 'SOURCES', (('zlib', '1.4', PRIMARY, DIGEST),)),
                  patch.object(downloader, 'download_checked', return_value=(PAYLOAD, receipt)),
                  patch.object(downloader, 'verify_zlib_signature', side_effect=RuntimeError('signature rejected')),
                  redirect_stderr(trace)):
                with self.assertRaisesRegex(RuntimeError, 'signature'):
                    downloader.materialize(root, manifest)
            self.assertFalse((root / 'zlib-1.4.tar.gz').exists())
            self.assertFalse(manifest.exists())
        self.assertEqual(json.loads(trace.getvalue())['sha256'], DIGEST)


if __name__ == '__main__':
    unittest.main()
