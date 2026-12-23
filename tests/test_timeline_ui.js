// Run with: node --test tests/test_timeline_ui.js
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function setup(storage = new Map()) {
  const requests = [];
  const document = { hidden: false };
  const fetch = (url, options = {}) => new Promise((resolve, reject) => {
    requests.push({ reject, url, body: options.body, signal: options.signal, reply: (data, ok = true) => resolve({
      ok, status: ok ? 200 : 503, text: async () => JSON.stringify(data), json: async () => data,
    }) });
  });
  const context = vm.createContext({ window: { fetch, innerHeight: 800 }, document, fetch, AbortController,
    localStorage: { getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k, v) }, setTimeout, clearTimeout });
  const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
  vm.runInContext(html.split('<script>')[1].split('</script>')[0], context);
  const board = vm.runInContext('fleet()', context);
  board.$refs = {};
  board.$nextTick = f => f();
  board.toast = () => {};
  board.windows = ['a', 'b'].map(key => ({key, project_name: key, session_id: key}));
  return { board, requests, storage, document, context };
}

test('switch shows target immediately and ignores late responses, including A-B-A', async () => {
  const { board, requests } = setup();
  const first = board.toggleExpand('a');
  assert.equal(board.timelineOpen, true);
  assert.equal(board.timelineData.session_id, 'a');
  assert.equal(board.timelineStatus, '加载中…');
  const second = board.toggleExpand('b');
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(board.timelineData.session_id, 'b');
  const third = board.toggleExpand('a');
  requests[2].reply({ session_id: 'a', events: ['new'] });
  await third;
  requests[0].reply({ session_id: 'a', events: ['old'] });
  requests[1].reply({ session_id: 'b', events: ['wrong'] });
  await Promise.all([first, second]);
  assert.equal(board.timelineData.events[0], 'new');
  assert.equal(board.timelineStatus, '');
});

test('late archive response cannot replace a live card', async () => {
  const { board, requests } = setup();
  const archive = board.openHistoryTimeline('archive');
  const live = board.toggleExpand('b');
  requests[1].reply({ session_id: 'b', events: [] });
  await live;
  requests[0].reply({ session_id: 'archive', events: [] });
  await archive;
  assert.equal(board.timelineData.session_id, 'b');
});

test('closing cancels the pending request without reopening the panel', async () => {
  const { board, requests } = setup();
  const pending = board.toggleExpand('a');
  board.closeTimeline();
  assert.equal(requests[0].signal.aborted, true);
  requests[0].reply({ session_id: 'a', events: ['late'] });
  await pending;
  assert.equal(board.timelineOpen, false);
  assert.equal(board.timelineData.events.length, 0);
});

const completed = (over = {}) => ({ key: 'a', host: 'one', platform: 'codex', session_id: 'sid',
  project_name: 'repo', triage: 'completed', reply_cursor: 'reply-1', ...over });

function visibleTimeline(board, w) {
  board.windows = [w];
  board.expandedKey = w.key;
  board.timelineData = { session_id: w.session_id, reply_cursor: w.reply_cursor, events: [] };
  board.$refs.timelineEnd = { getClientRects: () => [1], getBoundingClientRect: () => ({top: 500, bottom: 501}) };
  board.$refs.eventsList = { getBoundingClientRect: () => ({top: 100, bottom: 600}) };
  board.$refs.timelinePanel = { getBoundingClientRect: () => ({top: 50, bottom: 750}) };
}

test('read cursor persists, survives pid changes and expires only for a new reply', () => {
  const { board, storage } = setup();
  const w = completed();
  assert.equal(board.isUnread(w), true);
  board.markRead(w);
  assert.equal(board.isUnread({...w, key: 'new-pid', updated_at: 999, triage: 'closeable'}), false);
  const reloaded = setup(storage).board;
  assert.equal(reloaded.isUnread(w), false);
  for (const changed of [{reply_cursor: 'reply-2'}, {host: 'two'}, {platform: 'claude'}, {session_id: 'new'}]) {
    assert.equal(reloaded.isUnread({...w, ...changed}), true);
  }
  for (const changed of [{triage: 'working'}, {reply_cursor: ''}, {session_id: ''}]) {
    assert.equal(reloaded.isUnread({...w, ...changed}), false);
  }
});

test('a notification says how long the card has been idle', () => {
  const { board, context } = setup();
  const shown = [];
  context.Notification = class { constructor(title, { body }) { shown.push(`${title}: ${body}`); } };
  board.notifyOn = true;
  board.now = board._snapAt = Date.now();
  const card = completed({ idle_seconds: 300, triage_reason: '已完成，空闲 {idle}。' });
  board.notifyChanges([{ ...card, triage: 'working' }]);
  board.notifyChanges([card]);
  assert.deepEqual(shown, ['repo 做完了: 已完成，空闲 5m。']);
});

test('inbox groups urgent, stalled and unread once, respects host and excludes hidden cards', () => {
  const { board } = setup();
  board.windows = [completed(), completed({key:'ask', triage:'asking'}),
    completed({key:'stall', triage:'stalled'}),
    completed({key:'decision', session_id:'asker', reply_cursor:'question-1', awaiting_reply:true}),
    completed({key:'error', last_error:'failed'}), completed({key:'busy', triage:'working'}),
    completed({key:'hidden', hidden:true}), completed({key:'remote', host:'two'})];
  board.setBoardView('inbox');
  board.hostFilter = 'one';
  board.statusFilter = 'working'; // All-view filter must not hide urgent cards in the inbox.
  assert.equal(board.inboxCount, 5);
  assert.deepEqual(Array.from(board.cardGroups, g => [g.name, g.windows.length]),
    [['需要回应', 2], ['需要检查', 2], ['完成未读', 1]]);
  board.markRead(board.windows[0]);
  assert.equal(board.inboxCount, 4); // Reading does not dismiss a dialog or an error.
  board.markRead(board.windows[3]);
  assert.equal(board.inboxCount, 3); // A reply marked 【等 user 定】 leaves once read.
  board.setBoardView('all');
  assert.equal(board.cardGroups[0].windows[0].key, 'busy');
});

test('automatic read requires current reply, foreground and visible end of loaded timeline', () => {
  const { board, document } = setup();
  const w = completed();
  visibleTimeline(board, w);
  board.timelineStatus = '加载中…';
  board.markTimelineRead();
  assert.equal(board.isUnread(w), true);
  board.timelineStatus = '';
  document.hidden = true;
  board.markTimelineRead();
  assert.equal(board.isUnread(w), true);
  document.hidden = false;
  board.timelineData.reply_cursor = 'older';
  board.markTimelineRead();
  assert.equal(board.isUnread(w), true);
  board.timelineData.reply_cursor = w.reply_cursor;
  board.$refs.timelineEnd.getBoundingClientRect = () => ({top: 1000, bottom: 1001});
  board.markTimelineRead();
  assert.equal(board.isUnread(w), true);
  board.$refs.timelineEnd.getBoundingClientRect = () => ({top: 500, bottom: 501});
  board.markTimelineRead();
  assert.equal(board.isUnread(w), false);
});

test('failed timeline fetch leaves the reply unread', async () => {
  const { board, requests } = setup();
  const w = completed();
  board.windows = [w];
  const pending = board.toggleExpand(w.key);
  requests[0].reply({}, false);
  await pending;
  assert.equal(board.isUnread(w), true);
  assert.match(board.timelineStatus, /加载失败/);
});

test('send clears the successful Codex draft, retains failures and does not affect another session', async () => {
  const { board, requests } = setup();
  board.promptDrafts.a = '  review this  ';
  board.promptDrafts.b = 'other draft';
  const first = board.sendPrompt('a');
  assert.equal(board.promptSending.a, true);
  assert.equal(JSON.parse(requests[0].body).text, 'review this');
  await board.sendPrompt('a');
  assert.equal(requests.length, 1);
  requests[0].reply({ok:true});
  await first;
  assert.equal(board.promptDrafts.a, '');
  assert.equal(board.promptDrafts.b, 'other draft');
  assert.equal(board.promptSending.a, false);
  board.promptDrafts.a = 'keep me';
  const second = board.sendPrompt('a');
  requests[1].reply({ok:false, error:'not sent'});
  await second;
  assert.equal(board.promptDrafts.a, 'keep me');
});

test('lost send response never replays POST and keeps the draft for review', async () => {
  const { board, requests } = setup();
  const toasts = [];
  board.toast = text => toasts.push(text);
  board.promptDrafts.a = 'do this once';
  const sending = board.sendPrompt('a');
  await board.sendPrompt('a'); // double click while in flight
  assert.equal(requests.length, 1);
  requests[0].reject(new TypeError('Failed to fetch'));
  await sending;
  assert.equal(requests.length, 1);
  assert.equal(board.promptDrafts.a, 'do this once');
  assert.equal(board.promptSending.a, false);
  assert.match(toasts[0], /may have completed.*check the session/);
});
