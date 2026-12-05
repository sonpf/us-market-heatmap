"""Ephemeral Codex exec adapter. No I/O or model invocation on import.

Production callers use the existing ChatGPT login via CODEX_HOME. Tests pass a
fake executable. Prompts go through stdin, raw events remain in a private temp
directory, and only validated final text/JSON plus numeric usage leave it.
"""
from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import selectors
import signal
import stat
import subprocess
import tempfile
import time

MODEL = 'gpt-6-astra'
NATIVE = Path.home() / '.codex/packages/standalone/current/bin/codex'
MAX_PROMPT = 8 * 1024 * 1024
MAX_EVENTS = 4 * 1024 * 1024
MAX_FINAL = 1024 * 1024


def toml_value(value):
    if isinstance(value, dict):
        return '{' + ','.join(key + '=' + toml_value(item) for key, item in value.items()) + '}'
    if isinstance(value, list):
        return '[' + ','.join(toml_value(item) for item in value) + ']'
    return json.dumps(value, ensure_ascii=False)


def local_skill_denials():
    paths = set()
    for base in (Path.home() / '.codex/skills', Path.home() / '.agents/skills'):
        if not base.is_dir():
            continue
        # rglob does not descend through directory symlinks on Python 3.9.
        candidates = list(base.rglob('SKILL.md'))
        candidates += [entry / 'SKILL.md' for entry in base.iterdir()]
        paths.update(str(path.resolve()) for path in candidates if path.is_file())
    if len(paths) > 256:
        raise ValueError('skill_count')
    return [{'path': path, 'enabled': False} for path in sorted(paths)]


def isolated_settings(root, effort, shell, search, images):
    return {
        'model_reasoning_effort': effort, 'features.hooks': False,
        'features.apps': False, 'features.multi_agent': False, 'features.multi_agent_v2': False,
        'features.plugins': False, 'features.remote_plugin': False,
        'features.computer_use': False, 'features.browser_use': False,
        'features.browser_use_external': False, 'features.browser_use_full_cdp_access': False,
        'features.in_app_browser': False, 'features.in_app_local_automation': False,
        # These feature flags also exist as requirements-only gates. Explicit
        # user access policies below independently deny GUI/origin access.
        'computer_use.default_app_access': 'deny',
        'browser_use.default_origin_policy.access': 'deny',
        'features.skill_search': False, 'features.skill_mcp_dependency_install': False,
        # Astra's installed model metadata is code_mode_only. Keep its tool
        # transport for quiz calculation/report search, not for plain summary.
        'features.code_mode_host': bool(shell or search), 'features.image_generation': False,
        'features.memories': False, 'features.shell_snapshot': False,
        'features.code_mode.enabled': bool(shell or search), 'features.shell_tool': bool(shell),
        'features.view_image': bool(images), 'web_search': 'live' if search else 'disabled',
        'features.standalone_web_search': bool(search),
        'project_doc_max_bytes': 0, 'skills.include_instructions': False,
        'skills.bundled.enabled': False, 'skills.config': local_skill_denials(),
        'history.persistence': 'none', 'log_dir': str(root / 'logs'),
        'shell_environment_policy.inherit': 'none',
        'developer_instructions': (
            'Run only this single unattended task. Do not spawn, resume, message, or manage agents; '
            'do not create goals or call MCP resource, app, browser, or computer tools. '
            + ('Use only read-only Python calculations and the attached images; no web search. '
               if shell else ('Use only web search; no shell or file editing. '
                              if search else 'Do not use any tools. '))
            + 'Do not edit files; return only the requested final response.'),
    }


@dataclass
class Result:
    ok: bool = False
    text: str = ''
    value: object = None
    error: str = ''  # A fixed category, never a command/exception/prompt.
    seconds: float = 0
    usage: dict = field(default_factory=dict)

    def metadata(self):
        return {'ok': self.ok, 'error': self.error, 'seconds': round(self.seconds, 2),
                'usage': self.usage}


def object_schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


def quiz_schema():
    strings = {'type': 'array', 'items': {'type': 'string'}}
    return object_schema({
        'answers': {'type': 'array', 'items': object_schema({
            'name': {'type': 'string'}, 'value': {'type': 'string'}})},
        'answered': strings, 'notes': strings, 'blockers': strings})


def report_schema(symbols=()):
    return object_schema({'date': {'type': 'string'}, 'title': {'type': 'string'},
                          'body': {'type': 'string'}, 'reasons': object_schema({
                              symbol: {'type': 'string'} for symbol in sorted(set(symbols))})})


def valid_quiz(value):
    if not isinstance(value, dict) or set(value) != {'answers', 'answered', 'notes', 'blockers'}:
        return False
    if not all(isinstance(value.get(k), list) for k in value):
        return False
    if not all(isinstance(s, str) for key in ['answered', 'notes', 'blockers'] for s in value[key]):
        return False
    if not all(isinstance(a, dict) and set(a) == {'name', 'value'}
               and isinstance(a['name'], str) and a['name'].strip()
               and isinstance(a['value'], str) for a in value['answers']):
        return False
    # Allow an all-unchecked checkbox quiz with explicit answered coverage.
    return bool(value['answers'] or value['answered'] or value['blockers'])


def valid_report(value, session, symbols=()):
    return (isinstance(value, dict) and set(value) == {'date', 'title', 'body', 'reasons'}
            and value.get('date') == session
            and isinstance(value.get('title'), str) and bool(value['title'].strip())
            and isinstance(value.get('body'), str) and bool(value['body'].strip())
            and isinstance(value.get('reasons'), dict)
            and set(value['reasons']) == set(symbols)
            and all(isinstance(v, str) and v.strip() for v in value['reasons'].values()))


def atomic_json(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.codex-report-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def read_private(path, limit):
    fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('output_size_or_type')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('output_size')
    return raw.decode('utf-8')


def read_events(path):
    usage = {}
    try:
        for line in read_private(path, MAX_EVENTS).splitlines():
            event = json.loads(line)
            if not isinstance(event, dict):
                return {}, 'event_shape'
            if event.get('type') in ('error', 'turn.failed'):
                return usage, 'event_failure'
            if isinstance(event, dict) and event.get('type') == 'turn.completed':
                values = event.get('usage')
                if isinstance(values, dict):
                    usage = {k: v for k, v in values.items()
                             if k in ('input_tokens', 'cached_input_tokens', 'output_tokens')
                             and type(v) is int and v >= 0}
    except (OSError, ValueError, UnicodeError):
        return {}, 'event_json'
    return usage, ''


def stop_owned(process):
    # The process group was created by this invocation. Never signal another
    # user's terminal, existing Codex thread, or background server.
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS can reject killpg while the short-lived group is disappearing.
        # Reap first; if the exact owned child still lives, target only it.
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    process.wait(timeout=2)


def communicate_bounded(process, prompt, events, final, timeout):
    deadline = time.monotonic() + timeout
    offset, reason = 0, ''
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        while process.poll() is None:
            if time.monotonic() >= deadline:
                reason = 'timeout'
                break
            if events.stat().st_size > MAX_EVENTS or (final.exists() and final.stat().st_size > MAX_FINAL):
                reason = 'output_limit'
                break
            for key, _ in selector.select(min(.05, max(0, deadline-time.monotonic()))):
                try:
                    offset += os.write(key.fd, prompt[offset:offset + 65536])
                except (BlockingIOError, InterruptedError):
                    continue
                except BrokenPipeError:
                    offset = len(prompt)
                if offset >= len(prompt):
                    selector.unregister(key.fileobj)
                    process.stdin.close()
    if reason:
        stop_owned(process)
    elif process.poll() is None:
        process.wait(timeout=2)
    if not process.stdin.closed:
        process.stdin.close()
    if not reason and (events.stat().st_size > MAX_EVENTS
                       or (final.exists() and final.stat().st_size > MAX_FINAL)):
        reason = 'output_limit'
    return reason


def run_codex(prompt, *, effort, timeout, schema=None, images=(), shell=False,
              search=False, executable=None, temp_parent=None, model=MODEL):
    """A new ephemeral automation inference, never a saved conversation/resume.

    Search is only enabled for market reports. Quiz shell access is read-only
    and requested only for Python calculation; no browser/MCP/app access.
    """
    started = time.monotonic()
    result = Result()
    if effort not in ('high', 'medium') or not isinstance(prompt, str) or not prompt.strip():
        result.error = 'invalid_request'
        return result
    encoded = prompt.encode('utf-8')
    if len(encoded) > MAX_PROMPT or not 0 < timeout <= 900:
        result.error = 'request_limit'
        return result
    binary = Path(executable) if executable is not None else NATIVE.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        result.error = 'missing_executable'
        return result
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('CMUX_', 'ANTHROPIC_', 'OPENAI_API_KEY', 'AZURE_OPENAI_', 'CODEX_API_KEY'))
           and k not in ('CODEX_STATUSLINE_CHILD', 'RUST_LOG', 'RUST_BACKTRACE')}
    # Pin the real existing login store; no key copies, new API key or payment.
    env['CODEX_HOME'] = str(Path.home() / '.codex')
    try:
        with tempfile.TemporaryDirectory(prefix='codex-automation-', dir=temp_parent) as temporary:
            root = Path(temporary).resolve()
            root.chmod(0o700)
            final, events = root / 'final.txt', root / 'events.jsonl'
            settings = isolated_settings(root, effort, shell, search, images)
            args = [str(binary), '--no-daemon', '-a', 'never', 'exec', '--ignore-user-config',
                    '--ignore-rules', '--ephemeral', '--skip-git-repo-check',
                    '-m', model, '-s', 'read-only', '-C', str(root), '--json',
                    '--color', 'never', '-o', str(final)]
            for key, value in settings.items():
                args += ['-c', key + '=' + toml_value(value)]
            if schema is not None:
                path = root / 'response.schema.json'
                path.write_text(json.dumps(schema, ensure_ascii=False), encoding='utf-8')
                args += ['--output-schema', str(path)]
            if len(images) > 64:
                raise ValueError('image_count')
            image_bytes = 0
            for index, image in enumerate(images):
                source = Path(image)
                # Supply only explicit fixture images, never a writable source directory.
                destination = root / ('image-%03d' % index + source.suffix.lower())
                if not source.is_file() or source.stat().st_size > 20 * 1024 * 1024:
                    raise ValueError('image_limit')
                image_bytes += source.stat().st_size
                if image_bytes > 64 * 1024 * 1024:
                    raise ValueError('image_total')
                destination.write_bytes(source.read_bytes())
                args += ['--image', str(destination)]
            args += ['--', '-']  # End image nargs; task/user data goes through stdin.
            with events.open('wb') as output:
                process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=output,
                                           stderr=subprocess.DEVNULL, env=env, cwd=root,
                                           start_new_session=True, close_fds=True, bufsize=0)
                try:
                    reason = communicate_bounded(process, encoded, events, final, timeout)
                except BaseException:
                    if process.poll() is None:
                        stop_owned(process)
                    raise
            result.usage, event_error = read_events(events)
            if reason:
                result.error = reason
            elif process.returncode != 0:
                result.error = 'exec_nonzero'
            elif event_error:
                result.error = event_error
            elif not final.exists():
                result.error = 'missing_final'
            else:
                result.text = read_private(final, MAX_FINAL).strip()
                if not result.text:
                    result.error = 'empty_final'
                elif schema is not None:
                    try:
                        result.value = json.loads(result.text)
                        result.ok = isinstance(result.value, dict)
                        if not result.ok:
                            result.error = 'final_shape'
                    except ValueError:
                        result.error = 'invalid_final_json'
                else:
                    result.ok = True
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        result.ok, result.text, result.value, result.error = False, '', None, 'adapter_error'
    result.seconds = time.monotonic() - started
    if not result.ok:
        # Do not let raw model/error output reach caller logging paths.
        result.text, result.value = '', None
    return result
