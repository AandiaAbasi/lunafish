"""Opt-in error reporting for Django. No credentials in source control."""
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
# Temporary live-container activation, without recreating the production container.
# Future normal deployments use SENTRY_DSN from the Compose env_file.
_RUNTIME_DSN = Path('/run/lunafish-sentry-dsn')


def _dsn():
    value = os.environ.get('SENTRY_DSN', '').strip()
    if value:
        return value
    try:
        return _RUNTIME_DSN.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def scrub_event(event, hint):
    """Keep exception types, stack frames and route names, not submitted data."""
    event.pop('user', None)
    event.pop('extra', None)
    event.pop('breadcrumbs', None)
    request = event.get('request')
    if isinstance(request, dict):
        event['request'] = {'method': request['method']} if 'method' in request else {}
    for value in (event.get('exception') or {}).get('values', []):
        # Exception messages can contain SQL values, OTPs, URLs or identifiers.
        value.pop('value', None)
        for frame in (value.get('stacktrace') or {}).get('frames', []):
            for key in ('vars', 'pre_context', 'context_line', 'post_context'):
                frame.pop(key, None)
    return event


def init_sentry():
    dsn = _dsn()
    if not dsn:
        return False
    try:
        parsed = urlsplit(dsn)
        if parsed.scheme != 'https' or parsed.hostname != 'sentry.smartinhub.com':
            logger.warning('Sentry DSN must target the configured self-hosted HTTPS server.')
            return False

        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration

        sentry_sdk.init(
            dsn=dsn,
            environment=os.environ.get('SENTRY_ENVIRONMENT', 'production'),
            integrations=[DjangoIntegration(), LoggingIntegration(level=None, event_level=None)],
            send_default_pii=False,
            include_local_variables=False,
            include_source_context=False,
            max_request_body_size='never',
            max_breadcrumbs=0,
            traces_sample_rate=0.0,
            before_send=scrub_event,
        )
        return True
    except Exception as exc:
        # A monitoring setup failure must not block Django startup; do not log DSN.
        logger.warning('Sentry initialization failed (%s)', type(exc).__name__)
        return False
