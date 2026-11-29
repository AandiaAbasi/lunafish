from unittest import TestCase
from unittest.mock import patch

from fofofish.sentry_config import init_sentry, scrub_event


class SentryConfigTests(TestCase):
    @patch('fofofish.sentry_config._dsn', return_value='')
    def test_disabled_without_dsn(self, _dsn):
        self.assertFalse(init_sentry())

    @patch('fofofish.sentry_config._dsn', return_value='https://public@sentry.io/123')
    def test_rejects_non_self_hosted_dsn(self, _dsn):
        self.assertFalse(init_sentry())

    def test_removes_sensitive_event_fields(self):
        event = {
            'transaction': '/api/example/',
            'user': {'email': 'private'},
            'extra': {'token': 'private'},
            'breadcrumbs': {'values': [{'message': 'private'}]},
            'request': {'method': 'POST', 'data': {'otp': 'private'}, 'headers': {'Authorization': 'private'}},
            'exception': {'values': [{'type': 'ValueError', 'value': 'private',
                'stacktrace': {'frames': [{'function': 'example', 'vars': {'password': 'private'},
                    'context_line': 'private'}]}}]},
        }
        result = scrub_event(event, {})
        self.assertNotIn('private', repr(result))
        self.assertEqual(result['request'], {'method': 'POST'})
        self.assertEqual(result['exception']['values'][0]['type'], 'ValueError')
        self.assertEqual(result['transaction'], '/api/example/')
