"""Tests for the machine-local cwd visibility filter in core/sessions.py."""
import json
import os
import unittest
from unittest import mock

from core import codex, search, sessions
from tests.helpers import codex_rollout, queue_op, scratch_dir, user_row, write_jsonl


def _load_filters(include: str = "", exclude: str = "") -> None:
    """Load the cwd filter from exactly these two values, nothing ambient.

    Both vars are always patched, and the default is "" — no filtering. Setting
    only the one a test is about (with `clear=False`) is not enough: run.sh
    exports CLAUDE_FLEET_CWD_INCLUDE out of .env.local, and the Claude sessions
    the board spawns inherit it — which is where these tests get run. A test that
    set only EXCLUDE then ran against the board's own allowlist and failed on the
    machine the board was running on.
    """
    with mock.patch.dict("os.environ",
                         {"CLAUDE_FLEET_CWD_INCLUDE": include,
                          "CLAUDE_FLEET_CWD_EXCLUDE": exclude},
                         clear=False):
        sessions._reload_cwd_filters()


class CwdFilterTests(unittest.TestCase):
    def tearDown(self):
        _load_filters()  # no filtering, so other tests are unaffected

    def test_no_env_shows_everything(self):
        _load_filters()
        self.assertTrue(sessions._cwd_visible("/home/u/workspace/x"))
        self.assertTrue(sessions._cwd_visible("/anything"))

    def test_include_allowlist(self):
        _load_filters(include="/shared/ws/proj/")
        self.assertTrue(sessions._cwd_visible("/shared/ws/proj/board"))
        self.assertTrue(sessions._cwd_visible("/shared/ws/proj"))
        self.assertFalse(sessions._cwd_visible("/home/u/workspace/x"))

    def test_include_respects_path_boundary(self):
        _load_filters(include="/shared/ws/proj")
        # A sibling dir that merely shares the prefix string must not match.
        self.assertFalse(sessions._cwd_visible("/shared/ws/proj-evil"))

    def test_exclude_denylist(self):
        _load_filters(exclude="/home/u/workspace")
        self.assertFalse(sessions._cwd_visible("/home/u/workspace/x"))
        self.assertTrue(sessions._cwd_visible("/shared/ws/proj/board"))

    def test_exclude_wins_over_include(self):
        _load_filters(include="/shared", exclude="/shared/ws/secret")
        self.assertTrue(sessions._cwd_visible("/shared/ws/proj"))
        self.assertFalse(sessions._cwd_visible("/shared/ws/secret/x"))

    def test_multiple_prefixes(self):
        _load_filters(include="/a/b:/c/d,/e/f")
        for p in ("/a/b/x", "/c/d/y", "/e/f/z"):
            self.assertTrue(sessions._cwd_visible(p))
        self.assertFalse(sessions._cwd_visible("/g/h"))

    def test_root_prefix_covers_everything(self):
        # normpath("/") is "/", and "/" + os.sep matched nothing at all.
        _load_filters(include="/")
        self.assertTrue(sessions._cwd_visible("/home/u/workspace/x"))
        self.assertTrue(sessions.slug_visible("-home-u-workspace-x"))
        _load_filters(exclude="/")
        self.assertFalse(sessions._cwd_visible("/home/u/workspace/x"))
        self.assertFalse(sessions.slug_visible("-home-u-workspace-x"))


class SlugFilterTests(unittest.TestCase):
    def tearDown(self):
        _load_filters()

    def test_slug_matches_cwd_filter(self):
        _load_filters(include="/shared/ws/proj")
        # slug form of an allowed cwd is visible...
        self.assertTrue(sessions.slug_visible("-shared-ws-proj-board"))
        # ...a sibling sharing the string prefix is not (boundary on "-")...
        self.assertFalse(sessions.slug_visible("-shared-ws-proj2-x"))
        # ...and an unrelated project is hidden.
        self.assertFalse(sessions.slug_visible("-home-u-other-lingbot-va"))


class TranscriptFilterTests(unittest.TestCase):
    """transcript_visible: the filter for a transcript, on the cwd it records."""

    def setUp(self):
        self.root = scratch_dir()

    def tearDown(self):
        _load_filters()

    def _transcript(self, slug, cwd):
        """A transcript in projects/<slug>/ whose rows record `cwd` — none
        when it is "" — behind a first row that names no cwd at all."""
        rows = [queue_op("enqueue")] + ([user_row("hi", cwd=cwd)] if cwd else [])
        return write_jsonl(rows, self.root / slug / "s.jsonl")

    def test_a_sibling_that_extends_the_name_is_not_inside(self):
        # The same boundary test_include_respects_path_boundary holds for a cwd.
        # Its slug "-shared-ws-proj-evil" reads as under "-shared-ws-proj".
        _load_filters(include="/shared/ws/proj")
        evil = self._transcript("-shared-ws-proj-evil", "/shared/ws/proj-evil")
        inside = self._transcript("-shared-ws-proj-evil2", "/shared/ws/proj/evil2")
        self.assertTrue(sessions.slug_visible("-shared-ws-proj-evil"))  # the lossy one
        self.assertFalse(sessions.transcript_visible(evil))
        self.assertTrue(sessions.transcript_visible(inside))

    def test_no_cwd_row_falls_back_to_the_slug(self):
        _load_filters(exclude="/home/u/workspace")
        p = self._transcript("-home-u-workspace-x", "")
        self.assertFalse(sessions.transcript_visible(p))

    def test_no_filter_reads_nothing(self):
        _load_filters()
        self.assertTrue(sessions.transcript_visible(self.root / "missing" / "s.jsonl"))

    def test_a_codex_rollout_is_judged_on_the_cwd_its_session_meta_records(self):
        # Its rows carry no top-level cwd, and its dir is a date: read as a
        # slug, an allowlist hid every rollout and an exclude list none.
        inside = codex_rollout(self.root, "019a0001", "/shared/ws/proj/x")
        evil = codex_rollout(self.root, "019a0002", "/shared/ws/proj-evil")
        _load_filters(include="/shared/ws/proj")
        self.assertTrue(sessions.transcript_visible(inside))
        self.assertFalse(sessions.transcript_visible(evil))
        _load_filters(exclude="/shared/ws/proj")
        self.assertFalse(sessions.transcript_visible(inside))
        self.assertTrue(sessions.transcript_visible(evil))


@unittest.skipUnless(os.path.isdir("/proc"), "Codex discovery reads /proc")
class CodexCardFilterTests(unittest.TestCase):
    """Live Codex cards obey the cwd filter, as Claude's and hmz's do — on the
    cwd the card shows and on the one its rollout records."""

    def setUp(self):
        self.root = scratch_dir()

    def tearDown(self):
        _load_filters()

    def _cards(self, cwd, rollout=None):
        """The Codex cards for one `codex` TUI on pts/4 running in `cwd` and
        writing `rollout` (None: no turn yet)."""
        table = {700: sessions.Proc(1, "Sl+", "pts/4", "codex", "codex --yolo")}
        with mock.patch.object(codex, "proc_table", return_value=table), \
             mock.patch.object(codex, "_pid_alive", return_value=True), \
             mock.patch.object(codex, "_proc_start_ms", return_value=0), \
             mock.patch.object(codex, "_rollout_fd",
                               return_value=str(rollout) if rollout else None), \
             mock.patch.object(codex.os, "readlink", return_value=cwd):
            return codex.list_codex_windows()

    def test_a_card_outside_the_allowlist_is_hidden(self):
        _load_filters(include="/shared/ws/proj")
        self.assertEqual([w.cwd for w in self._cards("/shared/ws/proj/x")],
                         ["/shared/ws/proj/x"])
        self.assertEqual(self._cards("/shared/ws/proj-evil"), [])

    def test_a_card_whose_rollout_records_a_hidden_cwd_is_hidden(self):
        # `codex resume --all` run in a shown dir, on a hidden dir's session:
        # the card would serve that rollout's timeline.
        _load_filters(exclude="/shared/ws/secret")
        secret = codex_rollout(self.root, "019a0003", "/shared/ws/secret")
        shown = codex_rollout(self.root, "019a0004", "/shared/ws/proj")
        self.assertEqual(self._cards("/shared/ws/proj", secret), [])
        (w,) = self._cards("/shared/ws/proj", shown)
        self.assertEqual(w.session_id, "019a0004")


class CodexSearchFilterTests(unittest.TestCase):
    """Search hits from a Codex rollout obey the cwd filter on the cwd it records."""

    def tearDown(self):
        _load_filters()

    def test_hits_from_a_hidden_rollout_are_dropped(self):
        root = scratch_dir()
        row = {"type": "event_msg", "payload": {"type": "user_message", "message": "the plans"}}
        secret = codex_rollout(root, "019a0005", "/shared/ws/secret", [row])
        shown = codex_rollout(root, "019a0006", "/shared/ws/proj", [row])
        lines = {2: json.dumps(row)}
        _load_filters(exclude="/shared/ws/secret")
        # Search drops hidden files when it lists the files rg matched (`rg -l`),
        # before it reads any hits out of them; stand in for that listing.
        listed = mock.Mock(stdout=f"{secret}\0{shown}\0".encode())
        with mock.patch.object(search, "CODEX_SESSIONS_DIR", root), \
             mock.patch.object(search, "ripgrep", return_value="rg"), \
             mock.patch.object(search.subprocess, "run", return_value=listed):
            newest = search._newest_files("plans", 10, float("inf"))
            (hit,) = search._file_hits(shown, lines, [2], "plans")
        self.assertEqual(list(newest), [str(shown)])
        self.assertEqual((hit["platform"], hit["excerpt"]), ("codex", "the plans"))


class HistoryFilterTests(unittest.TestCase):
    """history.list_sessions must drop sessions whose project is hidden."""

    def tearDown(self):
        _load_filters()

    def test_list_sessions_drops_hidden_projects(self):
        from core import history

        def mk(sid, project):
            return history.HistorySession(
                session_id=sid, project=project, project_name=project.rsplit("/", 1)[-1],
                first_input="", first_ts="", last_ts="",
                transcript_path=None, transcript_size=0, transcript_mtime=0,
                is_alive=False,
            )

        fake = [
            mk("a", "/shared/ws/proj/board"),
            mk("b", "/home/u/other/lingbot-va"),
        ]
        _load_filters(include="/shared/ws/proj")
        with mock.patch.object(history, "_build_index", return_value=fake), \
             mock.patch.object(history, "_cache", []), \
             mock.patch.object(history, "_cache_ts", 0):
            out = history.list_sessions(limit=9999)
        sids = {s["session_id"] for s in out["sessions"]}
        self.assertEqual(sids, {"a"})
        self.assertEqual(out["total"], 1)


class UninterruptibleWrappersTests(unittest.TestCase):
    """uninterruptible_wrappers finds exactly the wedged Bash-tool wrappers a
    force-kill should target: a direct SHELL child of the claude pid whose
    subtree holds a D-state process."""

    CLAUDE = 100

    def _run(self, rows):
        table = {pid: sessions.Proc(ppid, stat, "?", comm, comm)
                 for pid, ppid, stat, comm in rows}
        with mock.patch.object(sessions, "proc_table", return_value=table):
            return sessions.uninterruptible_wrappers(self.CLAUDE)

    def test_bash_wrapper_with_d_grandchild_is_found(self):
        # claude(100) -> bash(200,S) -> nvidia-smi(300,D)
        rows = [
            (self.CLAUDE, 1, "Ssl+", "claude"),
            (200, self.CLAUDE, "Ss", "bash"),
            (300, 200, "Dl", "nvidia-smi"),
        ]
        self.assertEqual(self._run(rows), [200])

    def test_bash_wrapper_without_d_descendant_is_left_alone(self):
        # A normal, interruptible command — Esc can handle it, don't force-kill.
        rows = [
            (self.CLAUDE, 1, "Ssl+", "claude"),
            (200, self.CLAUDE, "Ss", "bash"),
            (300, 200, "S", "grep"),
        ]
        self.assertEqual(self._run(rows), [])

    def test_non_shell_child_with_d_descendant_is_not_targeted(self):
        # e.g. the codex mcp-server (node) — never force-kill it.
        rows = [
            (self.CLAUDE, 1, "Ssl+", "claude"),
            (400, self.CLAUDE, "Sl+", "node"),
            (401, 400, "D", "something"),
        ]
        self.assertEqual(self._run(rows), [])

    def test_d_process_nested_below_an_intermediate_shell(self):
        # claude(100) -> bash(200) -> sh(250) -> proc(300,D): the DIRECT child
        # 200 is the reap target Claude awaits.
        rows = [
            (self.CLAUDE, 1, "Ssl+", "claude"),
            (200, self.CLAUDE, "Ss", "bash"),
            (250, 200, "S", "sh"),
            (300, 250, "D", "nvidia-smi"),
        ]
        self.assertEqual(self._run(rows), [200])

    def test_multiple_wrappers_only_the_wedged_ones(self):
        rows = [
            (self.CLAUDE, 1, "Ssl+", "claude"),
            (200, self.CLAUDE, "Ss", "bash"),      # wedged
            (300, 200, "Dl", "nvidia-smi"),
            (210, self.CLAUDE, "Ss", "bash"),      # healthy
            (310, 210, "S", "tail"),
        ]
        self.assertEqual(self._run(rows), [200])

    def test_empty_snapshot_returns_empty(self):
        self.assertEqual(self._run([]), [])

    def test_no_children_returns_empty(self):
        self.assertEqual(self._run([(self.CLAUDE, 1, "Ssl+", "claude")]), [])


class MountHungTests(unittest.TestCase):
    """mount_hung names the processes under a card that have waited on a network
    mount (NFS or FUSE) without running for MOUNT_HUNG_AFTER: /proc/<pid>/wchan
    says what a D-state process — or the card's own, in any state — sleeps on,
    se.exec_start in /proc/<pid>/sched when it last ran."""

    CLAUDE = 100
    NOW = 1_000_000.0
    UPTIME = 10_000.0   # so boot was at NOW - UPTIME

    def _run(self, rows, procs=None):
        """`rows` is (pid, ppid, stat, args); `procs` maps a pid to
        (wchan, seconds since it last ran), or to an OSError it raises."""
        table = {pid: sessions.Proc(ppid, stat, "?", args.split()[0], args)
                 for pid, ppid, stat, args in rows}
        files = {"/proc/uptime": f"{self.UPTIME:.2f} 1.00\n",
                 # The card's own process is always read; unless a test says
                 # otherwise it is a healthy event loop.
                 f"/proc/{self.CLAUDE}/wchan": "ep_poll"}
        for pid, spec in (procs or {}).items():
            if isinstance(spec, OSError):
                files[f"/proc/{pid}/wchan"] = spec
                continue
            wchan, ago = spec
            files[f"/proc/{pid}/wchan"] = wchan
            files[f"/proc/{pid}/sched"] = (
                f"bash ({pid}, #threads: 1)\n"
                f"se.exec_start                                :    {(self.UPTIME - ago) * 1000:.6f}\n"
                f"se.vruntime                                  :    12.5\n")

        def read_text(path):
            got = files[str(path)]   # a KeyError: a file mount_hung should not have read
            if isinstance(got, OSError):
                raise got
            return got

        with mock.patch.object(sessions, "proc_table", return_value=table), \
             mock.patch.object(sessions.Path, "read_text", autospec=True, side_effect=read_text), \
             mock.patch.object(sessions.time, "time", return_value=self.NOW):
            return sessions.mount_hung([self.CLAUDE])

    def test_a_hook_asleep_on_nfs_hangs_its_card(self):
        # claude(100) -> sh(200) -> log_event.sh(300, D on NFS for 10 minutes)
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (200, self.CLAUDE, "S", "sh -c log_event.sh"),
                (300, 200, "D", "bash /shared/x/log_event.sh")]
        self.assertEqual(self._run(rows, {300: ("nfs_wait_bit_killable", 600)}),
                         {self.CLAUDE: [(self.NOW - 600, "bash /shared/x/log_event.sh", "NFS")]})

    def test_the_claude_process_itself_counts_and_the_longest_stuck_leads(self):
        rows = [(self.CLAUDE, 1, "Dsl+", "claude"),
                (300, self.CLAUDE, "D", "bash log_event.sh")]
        got = self._run(rows, {self.CLAUDE: ("nfs_wait_bit_killable", 4200),
                               300: ("rpc_wait_bit_killable", 4600)})
        self.assertEqual([args for _, args, _ in got[self.CLAUDE]], ["bash log_event.sh", "claude"])

    def test_a_short_nfs_wait_is_ordinary_io(self):
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (300, self.CLAUDE, "D", "python train.py")]
        self.assertEqual(self._run(rows, {300: ("nfs_wait_bit_killable",
                                                sessions.MOUNT_HUNG_AFTER - 1)}), {})

    def test_a_wait_on_anything_but_nfs_is_not_this(self):
        # e.g. nvidia-smi on a wedged GPU driver: stuck, but not on a mount.
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (300, self.CLAUDE, "D", "nvidia-smi")]
        self.assertEqual(self._run(rows, {300: ("os_acquire_mutex", 3600)}), {})

    def test_the_claude_process_asleep_on_fuse_hangs_its_card_while_still_s(self):
        # A dead sshfs: the CLI's main thread waits on the request
        # interruptibly, so the card's process reads S, not D.
        rows = [(self.CLAUDE, 1, "Ssl+", "claude")]
        self.assertEqual(self._run(rows, {self.CLAUDE: ("request_wait_answer", 7200)}),
                         {self.CLAUDE: [(self.NOW - 7200, "claude", "FUSE")]})

    def test_a_child_in_d_on_fuse_hangs_its_card(self):
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (300, self.CLAUDE, "D", "cat /shared/x/a")]
        self.assertEqual(self._run(rows, {300: ("request_wait_answer", 600)}),
                         {self.CLAUDE: [(self.NOW - 600, "cat /shared/x/a", "FUSE")]})

    def test_a_fuse_daemon_waiting_for_work_is_not_this(self):
        # sshfs's own side of /dev/fuse: idle by design.
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (300, self.CLAUDE, "D", "sshfs host:/x /x")]
        self.assertEqual(self._run(rows, {300: ("fuse_dev_do_read", 3600)}), {})

    def test_only_d_state_processes_and_the_card_s_own_are_read(self):
        # Nothing in `procs` for the sleeping ones: reading them would KeyError.
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (200, self.CLAUDE, "S", "bash"),
                (300, 200, "R", "python")]
        self.assertEqual(self._run(rows), {})

    def test_a_process_gone_before_it_is_read_is_skipped(self):
        rows = [(self.CLAUDE, 1, "Ssl+", "claude"),
                (300, self.CLAUDE, "D", "bash log_event.sh")]
        self.assertEqual(self._run(rows, {300: FileNotFoundError()}), {})
