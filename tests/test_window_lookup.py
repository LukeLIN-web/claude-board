"""Resolving a filed card must not scan unrelated processes or bypass visibility."""
import json
from unittest import mock

import pytest

from core import sessions


@pytest.fixture
def filed(tmp_path):
    record = tmp_path / '42.json'
    record.write_text(json.dumps({'pid': 42, 'sessionId': 'first', 'cwd': '/project'}))
    with mock.patch.object(sessions, 'SESSIONS_DIR', tmp_path), \
         mock.patch.object(sessions, 'PROJECTS_DIR', tmp_path), \
         mock.patch.object(sessions, '_cwd_visible', return_value=True), \
         mock.patch.object(sessions, '_pid_alive', return_value=True), \
         mock.patch.object(sessions, '_proc_start_ms', return_value=123), \
         mock.patch.object(sessions, '_all_windows', side_effect=AssertionError('full scan')):
        yield record


def test_lookup_reads_current_record_without_scanning_argv(filed):
    with mock.patch.object(sessions.subprocess, 'check_output', return_value=b'pts/3\n') as ps:
        w = sessions.find_window(42)
        assert (w.session_id, w.tty, w.started_at) == ('first', '/dev/pts/3', 123)
        ps.assert_called_once_with(['ps', '-p', '42', '-o', 'tty='],
                                   stderr=sessions.subprocess.DEVNULL, timeout=5)
        data = json.loads(filed.read_text())
        data['sessionId'] = 'after-clear'
        filed.write_text(json.dumps(data))
        assert sessions.find_window(42).session_id == 'after-clear'


@pytest.mark.parametrize('guard', ['_cwd_visible', '_pid_alive'])
def test_hidden_or_dead_record_is_not_resolved(filed, guard):
    with mock.patch.object(sessions, guard, return_value=False), \
         mock.patch.object(sessions.subprocess, 'check_output') as ps:
        assert sessions.find_window(42) is None
        ps.assert_not_called()


def test_unfiled_card_still_uses_discovery(tmp_path):
    window = mock.Mock(pid=42)
    with mock.patch.object(sessions, 'SESSIONS_DIR', tmp_path), \
         mock.patch.object(sessions, '_all_windows', return_value=iter([window])):
        assert sessions.find_window(42) is window
