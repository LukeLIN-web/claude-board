"""Read receipts identify replies, not file writes or session process ids."""
from unittest import mock

import pytest

import app
from core import codex, patrol, sentlog, transcripts
from tests.helpers import assistant_row, make_window, user_row, write_jsonl


def test_cursor_ignores_tools_but_changes_for_a_new_reply():
    prompt = transcripts.event("earlier", "user_text", "Do this", role="user")
    answer = transcripts.event("2026-12-15T12:00:00Z", "assistant_text", "Done", role="assistant")
    cursor = transcripts.reply_cursor([prompt, answer])
    assert cursor
    tool = transcripts.event("later", "tool_result", "log", role="user")
    notice = transcripts.event("later", "user_text", "notice", role="user", extra={"meta": True})
    assert transcripts.reply_cursor([prompt, answer, tool, notice]) == cursor
    assert transcripts.reply_cursor([prompt, answer, {**answer, "ts": "2026-12-15T13:00:00Z"}]) != cursor
    assert transcripts.reply_cursor([prompt, {**answer, "text": "Changed"}]) != cursor
    prompt = transcripts.event("later", "user_text", "Next task", role="user")
    assert transcripts.reply_cursor([answer, prompt]) == ""
    assert transcripts.reply_cursor([]) == ""
    assert transcripts.reply_cursor([answer]) == ""


@pytest.mark.parametrize("trigger", [
    user_row("todo dispatch", isMeta=True, promptSource="system"),
    user_row("<task-notification><status>completed</status></task-notification>"),
    {"type": "attachment", "attachment": {"type": "queued_command",
     "prompt": "<task-notification><status>completed</status></task-notification>"}},
])
def test_automatic_report_does_not_inherit_an_old_user_prompt(trigger):
    rows = [user_row("Start dispatching"), assistant_row("Started"), trigger,
            assistant_row("这一轮做完了，没有在问你。")]
    path = write_jsonl(rows)
    assert transcripts.reply_cursor(transcripts.timeline(path)) == ""
    rows.append(assistant_row("【等 user 定】继续吗？"))
    assert transcripts.reply_cursor(transcripts.timeline(write_jsonl(rows)))
    rows.extend([user_row("继续"), assistant_row("已继续")])
    assert transcripts.reply_cursor(transcripts.timeline(write_jsonl(rows)))


def test_skill_context_does_not_hide_a_reply_to_the_user():
    path = write_jsonl([user_row("Review this"),
                       user_row("Skill instructions", isMeta=True), assistant_row("Done")])
    assert transcripts.reply_cursor(transcripts.timeline(path))


@pytest.mark.parametrize("by,unread", [("", True), ("web", True), ("api", False),
                                      ("agent-harness-lead", False)])
def test_reply_depends_on_who_sent_the_prompt(by, unread):
    prompt = transcripts.event("earlier", "user_text", "Do this", role="user", extra={"by": by})
    answer = transcripts.event("later", "assistant_text", "Done", role="assistant")
    assert bool(transcripts.reply_cursor([prompt, answer])) is unread
    question = {**answer, "text": "【等 user 定】要继续吗？"}
    assert transcripts.reply_cursor([prompt, question])
    assert transcripts.reply_cursor([prompt, question, {**prompt, "ts": "latest"}]) == ""


def test_claude_timeline_returns_the_cursor_for_the_reply_it_loaded():
    path = write_jsonl([user_row("Do this"), assistant_row("Done")])
    w = make_window(session_id="claude-sid", transcript_path=str(path))
    with mock.patch.object(app.actions, "get_pane_menu", return_value=None), \
         mock.patch.object(app, "_claude_panels", return_value={}):
        result = app._timeline(w, w.pid, 2000)
    assert result["reply_cursor"] == transcripts.reply_cursor(transcripts.timeline(path, limit=2000))
    assert result["reply_cursor"]


@pytest.mark.parametrize("by,unread", [("web", True), ("agent-harness-lead", False)])
def test_codex_card_and_timeline_agree_and_clear_retires_reply(by, unread, tmp_path, monkeypatch):
    monkeypatch.setattr(sentlog, "_DIR", tmp_path)
    raw = [
        {"type": "event_msg", "timestamp": "2026-12-15T12:00:00Z",
         "payload": {"type": "user_message", "message": "Do this"}},
        {"type": "response_item", "timestamp": "2026-12-15T12:00:01Z",
         "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done"}]}},
    ]
    path = write_jsonl(raw)
    w = make_window(platform="codex", session_id="codex-sid", transcript_path=str(path))
    sentlog.record(w.session_id, "Do this", by, ts=transcripts._parse_ts(raw[0]["timestamp"]))
    with mock.patch.object(codex, "list_codex_windows", return_value=[w]), \
         mock.patch.object(codex, "cleared_at_ms", return_value=0), \
         mock.patch.object(codex, "session_goal", return_value=None):
        card = codex.codex_window_dicts()[0]
        timeline = app._timeline(w, w.pid, 2000)
        assert card["reply_cursor"] == timeline["reply_cursor"]
        assert bool(card["reply_cursor"]) is unread
    with mock.patch.object(codex, "list_codex_windows", return_value=[w]), \
         mock.patch.object(codex, "cleared_at_ms", return_value=2_000_000_000_000):
        assert codex.codex_window_dicts()[0]["reply_cursor"] == ""


def test_explicit_decision_remains_a_request_even_after_it_is_read():
    row = assistant_row("Finished.\n【等 user 定】继续吗？")
    row["message"]["stop_reason"] = "end_turn"
    path = write_jsonl([row])
    result = patrol.classify({"status": "idle", "idle_seconds": 8000, "transcript_path": str(path)})
    assert result["triage"] == "completed"
    assert result["awaiting_reply"] is True
    assert patrol.classify_idle("idle", 10, "【等 user 定】继续吗？")["awaiting_reply"] is True
    assert not patrol.classify_idle("busy", 10, "【等 user 定】继续吗？").get("awaiting_reply")


def _said(text):
    row = assistant_row(text)
    row["message"]["stop_reason"] = "end_turn"
    return row


@pytest.mark.parametrize("trigger", [
    user_row("todo dispatch（做完：#12 dataset report）"),
    user_row("todo dispatch"),
    user_row("todo lead"),
    user_row("todo dispatch", isMeta=True, promptSource="system"),
    user_row("<task-notification><status>completed</status></task-notification>"),
])
def test_an_automatic_round_does_not_retire_an_open_question(trigger):
    rows = [user_row("Start dispatching"), _said("【等 user 定】1. 要不要合并？"), trigger, _said("无变化")]
    path = write_jsonl(rows)
    card = patrol.classify({"status": "idle", "idle_seconds": 8000, "transcript_path": str(path)})
    assert card["awaiting_reply"] and "1. 要不要合并？" in card["triage_reason"]
    # Read once is read: later rounds keep the receipt of the reply that asked.
    asked = transcripts.reply_cursor(transcripts.timeline(write_jsonl(rows[:2])))
    assert asked and transcripts.reply_cursor(transcripts.timeline(path)) == asked


@pytest.mark.parametrize("answer", ["1a", "我是 fleet-lead，主派单员。user 说 1a", "todo dispatch 先停一下"])
def test_anything_else_typed_retires_an_open_question(answer):
    path = write_jsonl([user_row("Start dispatching"), _said("【等 user 定】1. 要不要合并？"),
                        user_row(answer), _said("照办了")])
    card = patrol.classify({"status": "idle", "idle_seconds": 10, "transcript_path": str(path)})
    assert not card.get("awaiting_reply")
    assert transcripts.open_question(transcripts.timeline(path)) is None


def test_a_codex_card_keeps_its_question_through_the_rounds_its_timer_types():
    def user(text, ts):
        return {"type": "event_msg", "timestamp": ts, "payload": {"type": "user_message", "message": text}}

    def said(text, ts):
        return {"type": "response_item", "timestamp": ts, "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}}
    path = write_jsonl([user("Start", "2026-12-15T12:00:00Z"), said("【等 user 定】合并吗？", "2026-12-15T12:00:01Z"),
                        user("todo dispatch", "2026-12-15T12:30:00Z"), said("无变化", "2026-12-15T12:30:01Z")])
    w = make_window(platform="codex", session_id="codex-sid", transcript_path=str(path), status="idle")
    with mock.patch.object(codex, "list_codex_windows", return_value=[w]), \
         mock.patch.object(codex, "cleared_at_ms", return_value=0), \
         mock.patch.object(codex, "session_goal", return_value=None):
        card = codex.codex_window_dicts()[0]
    assert card["awaiting_reply"] and "合并吗？" in card["triage_reason"] and card["reply_cursor"]
