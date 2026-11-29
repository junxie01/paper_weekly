import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests
import update_papers as m


NOW = datetime(2026, 11, 29, 7, 30, tzinfo=timezone.utc)
TOPIC = {'name_zh': 'test', 'keywords': ['test'], 'file': 'test.json'}
OLD_CROSSREF = {'id': 'old-doi', 'source': 'Journal', 'published': '2026'}
OLD_ARXIV = {'id': 'old-arxiv', 'source': 'arXiv', 'published': '2026-11-20'}
PREVIOUS = {'papers': [OLD_CROSSREF, OLD_ARXIV], 'last_update': '2026-11-22 14:00',
            'source_status': {'arxiv': {'last_success_at': '2026-11-22T06:00:00+00:00'}}}
EMPTY_FEED = b'''<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
<opensearch:totalResults>0</opensearch:totalResults></feed>'''


class WeeklyUpdate(unittest.TestCase):
    def test_translation_error_preserves_full_original(self):
        original = "An example abstract of considerable length. " * 100
        with patch.object(m, 'GoogleTranslator', side_effect=requests.Timeout):
            r = m.abstract_fields(f'<jats:title>Abstract</jats:title><jats:p>{original}</jats:p>', 'example')
        self.assertEqual(r, {'abs_zh': '', 'abs_original': original.strip(),
                             'abstract_status': 'translation_failed'})

    def test_translation_rate_limit_skips_further_requests(self):
        with patch.object(m, 'translation_rate_limited', False), patch.object(m, 'GoogleTranslator', side_effect=m.TooManyRequests) as fake:
            first = m.abstract_fields('First English abstract.', 'p1')
            second = m.abstract_fields('Second English abstract.', 'p2')
        fake.assert_called_once()
        self.assertEqual(first['abstract_status'], 'translation_failed')
        self.assertEqual(second['abstract_status'], 'translation_skipped_rate_limit')
        self.assertEqual(second['abs_original'], 'Second English abstract.')

    def test_translation_missing_does_not_call_translator(self):
        with patch.object(m, 'GoogleTranslator') as fake:
            self.assertEqual(m.abstract_fields('', 'p')['abstract_status'], 'missing')
        fake.assert_not_called()

    def test_translation_success_keeps_both(self):
        with patch.object(m, 'GoogleTranslator') as fake:
            fake.return_value.translate.return_value = '一段摘要'
            r = m.abstract_fields('An abstract example.', 'p')
        self.assertEqual(r['abs_zh'], '一段摘要')
        self.assertEqual(r['abs_original'], 'An abstract example.')

    def test_arxiv_failure_keeps_only_arxiv_rows(self):
        error = requests.HTTPError(response=Mock(status_code=429))
        new = {'id': 'new-doi', 'source': 'Journal', 'published': '2026'}
        with patch.object(m, 'search_arxiv', side_effect=error), patch.object(m, 'search_crossref', return_value=[new]):
            result = m.refresh_topic(TOPIC, PREVIOUS, NOW)
        self.assertEqual(result['papers'], [OLD_ARXIV, new])
        self.assertEqual(result['source_status']['arxiv'], {
            'state': 'stale', 'last_success_at': '2026-11-22T06:00:00+00:00',
            'error': 'HTTP 429', 'count': 1})
        self.assertEqual(result['source_status']['crossref']['state'], 'fresh')

    def test_empty_success_replaces_cached_rows(self):
        with patch.object(m, 'search_arxiv', return_value=[]), patch.object(m, 'search_crossref', return_value=[]):
            result = m.refresh_topic(TOPIC, PREVIOUS, NOW)
        self.assertEqual(result['papers'], [])
        self.assertEqual(result['source_status']['arxiv']['state'], 'fresh')

    def test_both_failed_preserve_window_legacy_entries(self):
        old = {'papers': [OLD_CROSSREF, OLD_ARXIV], 'last_update': 'existing'}
        with patch.object(m, 'search_arxiv', side_effect=requests.Timeout), patch.object(m, 'search_crossref', side_effect=requests.Timeout):
            result = m.refresh_topic(TOPIC, old, NOW)
            first_run = m.refresh_topic(TOPIC, {}, NOW)
        self.assertEqual(result['last_update'], 'existing')
        self.assertCountEqual(result['papers'], old['papers'])
        self.assertEqual(first_run['source_status']['arxiv']['state'], 'unavailable')

    def test_arxiv_real_atom_zero_but_not_error_documents(self):
        broken = EMPTY_FEED.replace(b'>0<', b'>5<')
        with patch.object(m, 'last_arxiv_request_end', None), patch.object(m.time, 'sleep'), patch.object(m.arxiv_session, 'get') as get:
            get.return_value.content = EMPTY_FEED
            self.assertEqual(m.search_arxiv(TOPIC), [])
            get.return_value.content = broken
            with self.assertRaises(ValueError):
                m.search_arxiv(TOPIC)
            get.return_value.content = b'<html>Access denied</html>'
            with self.assertRaises(ValueError):
                m.search_arxiv(TOPIC)

    def test_crossref_non_result_is_not_empty(self):
        with patch.object(m.session, 'get') as get:
            get.return_value.json.return_value = {'status': 'failed', 'message': {}}
            with self.assertRaises(ValueError):
                m.search_crossref(TOPIC)
            get.return_value.json.return_value = {'status': 'ok', 'message': {'items': []}}
            self.assertEqual(m.search_crossref(TOPIC), [])

    def test_main_writes_status_and_preserves_previous_source(self):
        with TemporaryDirectory() as d:
            path = Path(d) / 'test.json'
            path.write_text(json.dumps(PREVIOUS), encoding='utf-8')
            with patch.object(m, 'TOPICS', {'test': TOPIC}), patch.object(m, 'search_crossref', return_value=[]), patch.object(m, 'search_arxiv', side_effect=requests.Timeout):
                m.main(d, NOW)
            result = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(result['papers'], [OLD_ARXIV])
            self.assertEqual(result['source_status']['arxiv']['state'], 'stale')
            self.assertFalse(path.with_suffix('.json.tmp').exists())
