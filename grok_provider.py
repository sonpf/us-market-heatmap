"""Zero-dependency xAI Grok API adapter for generating validated market reports.

Uses Python standard library only (`urllib.request`) against xAI's OpenAI-compatible
Chat Completions endpoint (`https://api.x.ai/v1/chat/completions`).
"""
from dataclasses import dataclass, field
import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = 'https://api.x.ai/v1'
DEFAULT_MODEL = 'grok-4'
DEFAULT_TIMEOUT = 180


@dataclass
class GrokResult:
    ok: bool
    value: object = None
    error: str = ''
    seconds: float = 0.0
    usage: dict = field(default_factory=dict)


def _strip_code_fence(text):
    text = text.strip()
    if text.startswith('```'):
        lines = text.splitlines()
        if lines and lines[0].startswith('```'):
            lines = lines[1:]
        if lines and lines[-1].strip() == '```':
            lines = lines[:-1]
        text = '\n'.join(lines).strip()
    return text


def run_grok(prompt, *, api_key=None, model=None, base_url=None,
             timeout=DEFAULT_TIMEOUT, schema=None):
    """Send a report prompt to xAI's Grok API and return a parsed JSON payload."""
    started = time.monotonic()
    key = api_key if api_key is not None else os.environ.get('XAI_API_KEY', '').strip()
    if not key:
        return GrokResult(False, error='missing_xai_api_key', seconds=time.monotonic() - started)

    chosen_model = (model or os.environ.get('XAI_MODEL') or DEFAULT_MODEL).strip()
    endpoint = ((base_url or os.environ.get('XAI_BASE_URL') or DEFAULT_BASE_URL).rstrip('/')
                + '/chat/completions')

    response_format = (
        {
            'type': 'json_schema',
            'json_schema': {
                'name': 'market_report',
                'strict': True,
                'schema': schema,
            },
        }
        if schema is not None
        else {'type': 'json_object'}
    )

    body = {
        'model': chosen_model,
        'messages': [
            {
                'role': 'system',
                'content': 'You are a financial market briefing assistant. Return valid JSON matching the requested schema only.',
            },
            {'role': 'user', 'content': prompt},
        ],
        'response_format': response_format,
        'temperature': 0.2,
    }
    raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        endpoint,
        data=raw,
        method='POST',
        headers={
            'Authorization': 'Bearer ' + key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'us-market-heatmap/1.0',
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        return GrokResult(False, error='http_%d' % exc.code, seconds=time.monotonic() - started)
    except (urllib.error.URLError, TimeoutError, OSError):
        return GrokResult(False, error='network_or_timeout', seconds=time.monotonic() - started)
    except ValueError:
        return GrokResult(False, error='invalid_api_json', seconds=time.monotonic() - started)

    usage = payload.get('usage') if isinstance(payload, dict) else {}
    if not isinstance(usage, dict):
        usage = {}

    try:
        content = payload['choices'][0]['message']['content']
        if not isinstance(content, str) or not content.strip():
            return GrokResult(False, error='empty_content', seconds=time.monotonic() - started, usage=usage)
        parsed = json.loads(_strip_code_fence(content))
    except (KeyError, IndexError, TypeError, ValueError):
        return GrokResult(False, error='invalid_report_json', seconds=time.monotonic() - started, usage=usage)

    return GrokResult(True, value=parsed, seconds=time.monotonic() - started, usage=usage)
