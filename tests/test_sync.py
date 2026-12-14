import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from rmaint import RepoMaintainer, detect_since_time
from wikidot import Wikidot, WikidotError


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.wd = Wikidot('http://spheresofpower.wikidot.com')
        self.wd.debug = False
        self.wd.delay = 0

    def sitemap(self, entries, since=0):
        xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        for loc, date in entries:
            xml += '<url><loc>{}</loc>{}</url>'.format(
                loc, '<lastmod>{}</lastmod>'.format(date) if date else '')
        xml += '</urlset>'
        with patch('wikidot.requests.get', return_value=Mock(status_code=200, text=xml)):
            return self.wd.get_pages_from_sitemap(since)

    def test_sitemap_normalizes_scheme_and_excludes_roots_and_foreign_hosts(self):
        base = 'spheresofpower.wikidot.com'
        entries = [(url, None) for url in [
            'http://' + base, 'https://' + base + '/',
            ' https://' + base + '/category:page?view=1#part ',
            'http://' + base + '/category:page',
            'https://' + base + '/nested/page/',
            'https://other.wikidot.com/foreign',
            'http://' + base + '.evil.test/foreign',
            'https://' + base + ':444/foreign',
            'ftp://' + base + '/foreign',
        ]]
        self.assertEqual(self.sitemap(entries), ['category:page', 'nested/page'])

    def test_sitemap_lastmod_and_deduplication(self):
        base = 'https://spheresofpower.wikidot.com/'
        self.assertEqual(self.sitemap([
            (base + 'old', '2020-01-01T00:00:00+00:00'),
            (base + 'new', '2026-10-08T00:00:00+00:00'),
            (base + 'new', None), (base + 'unknown', 'invalid'),
        ], 1700000000), ['new', 'unknown'])

    def test_unavailable_sitemap_falls_back(self):
        with patch('wikidot.requests.get', return_value=Mock(status_code=503)):
            self.assertIsNone(self.wd.get_pages_from_sitemap(1))

    def test_ajax_error_reports_module_id_and_response(self):
        response = Mock(status_code=200, text='{"status":"no_page","message":"Page missing"}')
        response.json.return_value = json.loads(response.text)
        with patch('wikidot.requests.request', return_value=response):
            with self.assertRaisesRegex(WikidotError, 'history/Test.*page_id=42.*no_page'):
                self.wd.query({'moduleName': 'history/Test', 'page_id': 42})

    def test_http_and_non_json_errors(self):
        for status, error in [(503, requests.HTTPError('unavailable')), (200, ValueError('bad JSON'))]:
            with self.subTest(status=status):
                response = Mock(status_code=status, text='upstream unavailable')
                if status == 503:
                    response.raise_for_status.side_effect = error
                else:
                    response.json.side_effect = error
                with patch('wikidot.requests.request', return_value=response):
                    with self.assertRaisesRegex(WikidotError, 'HTTP {}.*upstream unavailable'.format(status)):
                        self.wd.query({'moduleName': 'history/Test'})

    def test_ajax_success(self):
        response = Mock(status_code=200)
        response.json.return_value = {'status': 'ok', 'body': 'source', 'title': 'Title'}
        with patch('wikidot.requests.request', return_value=response):
            self.assertEqual(self.wd.queryex({}), ('source', 'Title'))

    def test_missing_id_never_requests_revisions(self):
        with patch('wikidot.requests.request') as request:
            with self.assertRaises(ValueError):
                self.wd.get_revisions(None, 10)
            request.assert_not_called()

    def test_page_lookup_404_and_http_failure(self):
        response = Mock(status_code=404)
        with patch('wikidot.requests.request', return_value=response):
            self.assertIsNone(self.wd.get_page_id('deleted'))
        response = Mock(status_code=503)
        response.raise_for_status.side_effect = requests.HTTPError('503')
        with patch('wikidot.requests.request', return_value=response):
            with self.assertRaises(requests.HTTPError):
                self.wd.get_page_id('unavailable')

    def test_missing_page_and_null_cache_do_not_block_valid_page(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'page_ids.json').write_text('{"missing": null}')
            wd = Mock()
            wd.get_page_id.side_effect = [None, 42]
            wd.get_revisions.return_value = [dict(id='7', date=100, user='user', comment='')]
            rm = RepoMaintainer(wd, directory)
            rm.buildRevisionList(['missing', 'valid'], since_time=1)
            wd.get_revisions.assert_called_once_with(42, 10000)
            self.assertEqual([r['page_name'] for r in rm.wrevs], ['valid'])
            self.assertEqual(json.loads(Path(directory, 'page_ids.json').read_text())['valid'], 42)

    def test_empty_sitemap_does_not_fetch_full_listing(self):
        with tempfile.TemporaryDirectory() as directory:
            wd = Mock()
            wd.get_pages_from_sitemap.return_value = []
            rm = RepoMaintainer(wd, directory)
            rm.buildRevisionList(since_time=1)
            wd.list_pages.assert_not_called()
            wd.get_revisions.assert_not_called()
            self.assertEqual(rm.wrevs, [])

    def test_upstream_revision_error_is_not_silently_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            wd = Mock()
            wd.get_page_id.return_value = 42
            wd.get_revisions.side_effect = WikidotError('permission denied')
            rm = RepoMaintainer(wd, directory)
            with self.assertRaisesRegex(WikidotError, "Page 'private'.*permission denied"):
                rm.buildRevisionList(['private'], since_time=1)
            self.assertFalse(Path(directory, '.wrevs').exists())

    def test_backfill_missing_fetches_older_missing_pages_and_skips_colon_and_existing(self):
        with tempfile.TemporaryDirectory() as directory:
            pages_dir = Path(directory, 'pages')
            pages_dir.mkdir()
            (pages_dir / 'existing-old.txt').write_text('title:Existing\nbody\n')

            wd = Mock()
            wd.get_sitemap_entries.return_value = [
                ('admin:manage', 1000.0),
                ('changed-page', 2000.0),
                ('existing-old', 1000.0),
                ('missing-old-a', 900.0),
                ('missing-old-b', 800.0),
                ('nested/subpage', 900.0),
            ]
            wd.get_page_id.side_effect = lambda name: {'changed-page': 10, 'missing-old-a': 20}[name]
            wd.get_revisions.side_effect = lambda pid, depth: (
                [dict(id='101', date=2000, user='alice', comment='edit')]
                if pid == 10
                else [dict(id='201', date=900, user='bob', comment='old')]
            )

            rm = RepoMaintainer(wd, directory)
            rm.buildRevisionList(
                depth=100,
                since_time=1500,
                backfill_missing=True,
                backfill_depth=1,
                max_backfill=1,
            )

            wd.get_revisions.assert_any_call(10, 100)
            wd.get_revisions.assert_any_call(20, 1)
            self.assertEqual(wd.get_revisions.call_count, 2)
            self.assertEqual(
                [(r['page_name'], r['rev_id']) for r in rm.wrevs],
                [('missing-old-a', '201'), ('changed-page', '101')],
            )

    def test_detect_since_time_uses_max_non_ignored_author_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args, env_extra=None):
                env = os.environ.copy()
                if env_extra:
                    env.update(env_extra)
                subprocess.run(['git', *args], cwd=directory, check=True, capture_output=True, env=env)

            git('init')
            git('config', 'user.email', 'test@example.com')
            git('config', 'user.name', 'Test')
            # Newer wikidot author commit first
            Path(directory, 'a.txt').write_text('a')
            git('add', 'a.txt')
            git('commit', '-m', 'newer edit', '--author', 'Rednal <Rednal@wikidot.invalid>', env_extra={'GIT_AUTHOR_DATE': '@1800000000', 'GIT_COMMITTER_DATE': '@1800000000'})
            # Historical backfill commit landed on top (older author timestamp)
            Path(directory, 'b.txt').write_text('b')
            git('add', 'b.txt')
            git('commit', '-m', 'historical backfill', '--author', 'OldAuthor <OldAuthor@wikidot.invalid>', env_extra={'GIT_AUTHOR_DATE': '@1600000000', 'GIT_COMMITTER_DATE': '@1600000000'})
            # Maintenance commit by ignored author with newest timestamp
            Path(directory, 'c.txt').write_text('c')
            git('add', 'c.txt')
            git('commit', '-m', 'maintenance', '--author', 'TaylorTurnerIT <t@example.com>', env_extra={'GIT_AUTHOR_DATE': '@1900000000', 'GIT_COMMITTER_DATE': '@1900000000'})

            self.assertEqual(detect_since_time(directory, ignore_authors='TaylorTurnerIT|copilot'), 1800000000)
            self.assertEqual(detect_since_time(directory), 1900000000)


if __name__ == '__main__':
    unittest.main()
