"""
DevSync Interactive Python Terminal Engine
Provides session-based interactive Python execution (REPL and run-file modes)
with real-time streaming of stdout/stderr over SSE and live stdin input.
"""

import atexit
import codecs
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from backend.repository.collaboration import check_repo_permissions, get_repository_by_id_or_name

MAX_SESSIONS = 10
IDLE_TIMEOUT_SECONDS = 300
MAX_BUFFER_BYTES = 262144  # 256 KB per session
HEARTBEAT_SECONDS = 10.0


def _get_user_name(auth_user: Any) -> str:
    if not auth_user:
        return 'anonymous'
    if isinstance(auth_user, dict):
        return str(auth_user.get('username', 'anonymous')).strip().lower()
    return str(getattr(auth_user, 'username', auth_user)).strip().lower()


def is_loopback_client(client_address: Any) -> bool:
    """Allow interactive local terminal only for loopback clients unless explicitly overridden."""
    if os.environ.get('DEVSYNC_ALLOW_REMOTE_TERMINAL', '').strip().lower() in ('true', '1', 'yes'):
        return True
    try:
        host = str(client_address[0]).strip().lower()
    except Exception:
        return False
    return host in ('127.0.0.1', '::1', 'localhost') or host.startswith('::ffff:127.')


class TerminalSession:
    def __init__(
        self,
        session_id: str,
        repo_name: str,
        username: str,
        mode: str,
        proc: subprocess.Popen,
        temp_dir: Optional[str] = None,
        file_label: str = ''
    ):
        self.session_id = session_id
        self.repo_name = repo_name.lower().strip()
        self.username = username
        self.mode = mode
        self.file_label = file_label
        self.proc = proc
        self.temp_dir = temp_dir
        self.created_at = time.time()
        self.last_activity = self.created_at
        self.exited = False
        self.exit_code: Optional[int] = None
        self.truncated = False
        self._buffer_bytes = 0
        self._events: List[Dict[str, Any]] = []
        self._seq = 0
        self._cond = threading.Condition()
        self._cleaned = False

        self._stdout_thread = threading.Thread(
            target=self._read_stream, args=(proc.stdout, 'stdout'), daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stream, args=(proc.stderr, 'stderr'), daemon=True
        )
        self._wait_thread = threading.Thread(target=self._wait_exit, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._wait_thread.start()

    def _append_event(self, event_type: str, data: str = '', exit_code: Optional[int] = None) -> None:
        with self._cond:
            if event_type in ('stdout', 'stderr'):
                encoded_len = len(data.encode('utf-8', errors='replace'))
                if self._buffer_bytes >= MAX_BUFFER_BYTES:
                    if not self.truncated:
                        self.truncated = True
                        self._seq += 1
                        self._events.append({
                            'seq': self._seq,
                            'type': 'stderr',
                            'data': '\n[Output truncated: 256 KB buffer limit reached]\n'
                        })
                        self._cond.notify_all()
                    return
                self._buffer_bytes += encoded_len

            self._seq += 1
            ev: Dict[str, Any] = {'seq': self._seq, 'type': event_type}
            if data:
                ev['data'] = data
            if exit_code is not None:
                ev['exit_code'] = exit_code
            self._events.append(ev)
            self.last_activity = time.time()
            self._cond.notify_all()

    def _read_stream(self, stream: Any, stream_name: str) -> None:
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            fd = stream.fileno()
        except Exception:
            fd = None
        try:
            while True:
                if fd is not None:
                    chunk = os.read(fd, 4096)
                else:
                    chunk = stream.read(1)
                if not chunk:
                    tail = decoder.decode(b'', final=True)
                    if tail:
                        self._append_event(stream_name, tail)
                    break
                text = decoder.decode(chunk, final=False)
                if text:
                    self._append_event(stream_name, text)
        except Exception:
            pass

    def _wait_exit(self) -> None:
        try:
            rc = self.proc.wait()
        except Exception:
            rc = -1
        # Give reader threads a short moment to flush trailing output
        self._stdout_thread.join(timeout=0.5)
        self._stderr_thread.join(timeout=0.5)
        with self._cond:
            self.exited = True
            self.exit_code = rc
            self._seq += 1
            self._events.append({
                'seq': self._seq,
                'type': 'exit',
                'exit_code': rc
            })
            self.last_activity = time.time()
            self._cond.notify_all()
        self._cleanup_temp()

    def _cleanup_temp(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if self.temp_dir and os.path.isdir(self.temp_dir):
            try:
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            except Exception:
                pass

    def write_input(self, text: str, newline: bool = True) -> Tuple[bool, str]:
        if self.exited or self.proc.poll() is not None:
            return False, 'Terminal session has already exited.'
        if self.proc.stdin is None:
            return False, 'Terminal stdin is unavailable.'
        payload = text + ('\n' if newline else '')
        try:
            self.proc.stdin.write(payload.encode('utf-8'))
            self.proc.stdin.flush()
            self.last_activity = time.time()
            return True, ''
        except Exception as exc:
            return False, f'Failed to write to stdin: {exc}'

    def stop(self) -> None:
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=1.5)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=1.0)
                except Exception:
                    pass
        self._cleanup_temp()

    def get_events_since(self, since: int, wait_timeout: float = HEARTBEAT_SECONDS) -> Tuple[List[Dict[str, Any]], bool]:
        with self._cond:
            pending = [ev for ev in self._events if ev['seq'] > since]
            if not pending and not self.exited:
                self._cond.wait(timeout=wait_timeout)
                pending = [ev for ev in self._events if ev['seq'] > since]
            return pending, self.exited

    def is_idle_expired(self, now: float) -> bool:
        return (now - self.last_activity) > IDLE_TIMEOUT_SECONDS


_SESSIONS_LOCK = threading.Lock()
_SESSIONS: Dict[str, TerminalSession] = {}


def _reap_expired_sessions() -> None:
    now = time.time()
    to_stop: List[TerminalSession] = []
    with _SESSIONS_LOCK:
        expired_ids = [
            sid for sid, sess in _SESSIONS.items()
            if sess.is_idle_expired(now)
        ]
        for sid in expired_ids:
            to_stop.append(_SESSIONS.pop(sid))
    for sess in to_stop:
        sess.stop()


def _shutdown_all_sessions() -> None:
    with _SESSIONS_LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for sess in sessions:
        sess.stop()


atexit.register(_shutdown_all_sessions)


def _authorize_repo(repo_id_or_name: str, auth_user: Any) -> Tuple[bool, Optional[Dict[str, Any]], Optional[Dict[str, Any]], int]:
    repo = get_repository_by_id_or_name(repo_id_or_name)
    if not repo:
        return False, None, {'error': f"Repository '{repo_id_or_name}' not found"}, 404
    can_view, _role, _is_owner, _is_maint, _is_collab = check_repo_permissions(auth_user, repo)
    if not can_view:
        return False, None, {'error': 'Forbidden: You do not have permission to access this repository terminal.'}, 403
    return True, repo, None, 200


def _get_owned_session(repo_name: str, session_id: str, auth_user: Any) -> Tuple[Optional[TerminalSession], Optional[Dict[str, Any]], int]:
    if not session_id:
        return None, {'error': 'Missing session id.'}, 400
    username = _get_user_name(auth_user)
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(session_id)
    if not sess:
        return None, {'error': 'Terminal session not found or expired.'}, 404
    if sess.repo_name != repo_name.lower().strip() or sess.username != username:
        return None, {'error': 'Forbidden: Terminal session belongs to another user or repository.'}, 403
    return sess, None, 200


def start_terminal_session(
    repo_id_or_name: str,
    mode: str = 'repl',
    source_code: str = '',
    language: str = 'python',
    file_path: str = '',
    auth_user: Any = None,
) -> Tuple[bool, Dict[str, Any], int]:
    _reap_expired_sessions()

    ok, repo, err, status = _authorize_repo(repo_id_or_name, auth_user)
    if not ok or repo is None:
        return False, err or {'error': 'Unauthorized'}, status

    norm_mode = (mode or 'repl').strip().lower()
    if norm_mode not in ('repl', 'run'):
        return False, {'error': "Invalid terminal mode. Use 'repl' or 'run'."}, 400

    norm_lang = (language or 'python').strip().lower()
    if norm_lang not in ('python', 'py', 'python3'):
        return False, {
            'error': f"Interactive terminal currently supports Python 3 only (got '{language}'). Use the Run button for other languages."
        }, 400

    with _SESSIONS_LOCK:
        if len(_SESSIONS) >= MAX_SESSIONS:
            # Drop the oldest exited session if available
            oldest_exited = next((sid for sid, s in _SESSIONS.items() if s.exited), None)
            if oldest_exited:
                _SESSIONS.pop(oldest_exited).stop()
            else:
                return False, {'error': 'Maximum concurrent terminal sessions reached. Stop an existing session first.'}, 429

    env = os.environ.copy()
    env['PYTHONUNBUFFERED'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'

    temp_dir: Optional[str] = None
    file_label = os.path.basename(file_path) if file_path else 'main.py'

    try:
        temp_dir = tempfile.mkdtemp(prefix='devsync_term_')
        if norm_mode == 'run':
            safe_name = os.path.basename(file_label) or 'main.py'
            if not safe_name.endswith('.py'):
                safe_name = 'main.py'
            script_path = os.path.join(temp_dir, safe_name)
            with open(script_path, 'w', encoding='utf-8') as f:
                f.write(source_code or '')
            cmd = [sys.executable, '-u', script_path]
        else:
            cmd = [sys.executable, '-u', '-i', '-q']

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=temp_dir,
            env=env,
            bufsize=0,
        )
    except Exception as exc:
        if temp_dir and os.path.isdir(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        return False, {'error': f'Failed to start Python terminal: {exc}'}, 500

    session_id = secrets.token_urlsafe(16)
    username = _get_user_name(auth_user)
    sess = TerminalSession(
        session_id=session_id,
        repo_name=repo['name'],
        username=username,
        mode=norm_mode,
        proc=proc,
        temp_dir=temp_dir,
        file_label=file_label if norm_mode == 'run' else 'Python REPL',
    )

    with _SESSIONS_LOCK:
        _SESSIONS[session_id] = sess

    return True, {
        'sessionId': session_id,
        'mode': norm_mode,
        'label': sess.file_label,
        'pythonVersion': sys.version.split()[0],
        'status': 'running',
    }, 200


def write_terminal_input(
    repo_id_or_name: str,
    session_id: str,
    text: str = '',
    newline: bool = True,
    auth_user: Any = None,
) -> Tuple[bool, Dict[str, Any], int]:
    ok, repo, err, status = _authorize_repo(repo_id_or_name, auth_user)
    if not ok or repo is None:
        return False, err or {'error': 'Unauthorized'}, status

    sess, s_err, s_status = _get_owned_session(repo['name'], session_id, auth_user)
    if not sess:
        return False, s_err or {'error': 'Not found'}, s_status

    wrote, write_err = sess.write_input(text, newline=newline)
    if not wrote:
        return False, {'error': write_err}, 409
    return True, {'ok': True, 'sessionId': session_id}, 200


def stop_terminal_session(
    repo_id_or_name: str,
    session_id: str,
    auth_user: Any = None,
) -> Tuple[bool, Dict[str, Any], int]:
    ok, repo, err, status = _authorize_repo(repo_id_or_name, auth_user)
    if not ok or repo is None:
        return False, err or {'error': 'Unauthorized'}, status

    sess, s_err, s_status = _get_owned_session(repo['name'], session_id, auth_user)
    if not sess:
        return False, s_err or {'error': 'Not found'}, s_status

    with _SESSIONS_LOCK:
        _SESSIONS.pop(session_id, None)
    sess.stop()
    return True, {'ok': True, 'sessionId': session_id, 'status': 'stopped'}, 200


def open_terminal_stream(
    repo_id_or_name: str,
    session_id: str,
    since: int = 0,
    auth_user: Any = None,
) -> Tuple[bool, Optional[Iterator[bytes]], Optional[Dict[str, Any]], int]:
    ok, repo, err, status = _authorize_repo(repo_id_or_name, auth_user)
    if not ok or repo is None:
        return False, None, err or {'error': 'Unauthorized'}, status

    sess, s_err, s_status = _get_owned_session(repo['name'], session_id, auth_user)
    if not sess:
        return False, None, s_err or {'error': 'Not found'}, s_status

    def _gen() -> Iterator[bytes]:
        cursor = since
        # Initial handshake comment to flush headers immediately
        yield b': connected\n\n'
        while True:
            events, exited = sess.get_events_since(cursor, wait_timeout=HEARTBEAT_SECONDS)
            if events:
                for ev in events:
                    cursor = max(cursor, ev['seq'])
                    payload = json.dumps(ev)
                    yield f'data: {payload}\n\n'.encode('utf-8')
                    if ev['type'] == 'exit':
                        return
            elif exited:
                return
            else:
                yield b': ping\n\n'

    return True, _gen(), None, 200
