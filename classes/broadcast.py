import logging

import requests

from . import conf


logger = logging.getLogger(__name__)


def _command(method: str, params: dict) -> bool:
    if not conf.CENTRIFUGO_API_URL or not conf.CENTRIFUGO_API_KEY:
        logger.warning('[Centrifugo] %s skipped: API not configured', method)
        return False

    try:
        response = requests.post(
            conf.CENTRIFUGO_API_URL,
            json={'method': method, 'params': params},
            headers={'Authorization': f'apikey {conf.CENTRIFUGO_API_KEY}', 'Content-Type': 'application/json'},
            timeout=3,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get('error') or 'result' not in payload:
            logger.warning('[Centrifugo] %s failed: %s', method, str(payload)[:200])
            return False
        return True
    except (requests.RequestException, ValueError) as exc:
        logger.warning('[Centrifugo] %s failed: %s', method, exc)
        return False


def _publish(channel: str, data: dict) -> bool:
    return _command('publish', {'channel': channel, 'data': data})


def clear_class_whiteboard(class_id: str) -> bool:
    # Only the normal classroom's board, never the guest namespace.
    channel = f'whiteboard:class:{class_id}'
    if not _command('history_remove', {'channel': channel}):
        return False
    # Broadcast the clear on the same ordered stream as drawing operations.
    return _publish(channel, {'type': 'clear'})


def publish_to_class(class_id: str, event: str, data: dict) -> bool:
    return _publish(f'class:{class_id}', {'event': event, 'data': data})


def publish_to_user(user_id: str, event: str, data: dict) -> bool:
    return _publish(f'user:{user_id}', {'event': event, 'data': data})


def publish_to_class_control(class_id: str, event: str, data: dict) -> bool:
    return _publish(f'class:{class_id}:control', {'event': event, 'data': data})

