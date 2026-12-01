"""Backing up through a hidden (-nogui) DaVinci Resolve, and the continuous / off-hours schedule.

Everything that would touch the real machine (starting processes, ps, lsappinfo, signals) is faked.
"""
import datetime as dt
import itertools
import json
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import menubar  # noqa: E402
import resolve_cloud_backup as rcb  # noqa: E402
from test_backup import Clock, FakePM, FakeResolve, stamp  # noqa: E402

# Never start or quit a real DaVinci Resolve from the tests; tests that need it pass fakes.
rcb.HiddenResolve.available = staticmethod(lambda cfg: False)
_fake_prefs = __import__("tempfile").mkdtemp()  # and never edit Resolve's real preferences
rcb.resolve_prefs_dir = lambda: rcb.Path(_fake_prefs)
rcb.start_watchdog = lambda cmd: None  # nor start a real watchdog process

EXE = rcb.RESOLVE_EXE
GUI = EXE
NOGUI = EXE + " -nogui"


class FakeOS:
    """Stands in for the machine: running processes, the front app, signals and commands run."""

    def __init__(self):
        self.procs: dict[int, str] = {}
        self.front = None
        self.commands = []
        self.signals = []
        self.pids = itertools.count(500)
        self.quit_ignored = False

    def popen(self, cmd, **kw):
        pid = next(self.pids)
        self.commands.append(cmd)
        self.procs[pid] = " ".join(cmd)
        fs = self

        class Proc:
            def __init__(self):
                self.pid = pid

            def poll(self):
                return None if pid in fs.procs else 0
        return Proc()

    def run(self, cmd, **kw):
        self.commands.append(cmd)
        out = ""
        if cmd[0] == "ps":
            out = "".join(f"{p:>6} {a}\n" for p, a in self.procs.items())
        elif cmd[0] == "lsappinfo":
            out = f'"pid"={self.front}\n' if self.front else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    def kill(self, pid, sig):
        if pid not in self.procs:
            raise ProcessLookupError(pid)
        if sig:
            self.signals.append(sig)
            del self.procs[pid]


class QuittableResolve(FakeResolve):
    def __init__(self, pm, fs, pid):
        super().__init__(pm)
        self.fs, self.pid = fs, pid

    def Quit(self):
        if not self.fs.quit_ignored:
            self.fs.procs.pop(self.pid, None)


def mono():
    c = itertools.count()
    return lambda: next(c) * 2.0  # every look at the clock is 2 s later


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fs = FakeOS()
        self.pm = FakePM()
        self.cfg = json.loads(json.dumps(rcb.DEFAULTS))
        self.cfg.update(backup_dir=str(self.tmp / "out"), pause_between_exports_seconds=0, min_free_gb=0)
        self.connects = 0
        self.ready_after = 0  # connection attempts before the hidden Resolve answers

    def connect(self, cfg):
        self.connects += 1
        live = [p for p, a in self.fs.procs.items() if "-nogui" in a]
        if not live or self.connects <= self.ready_after:
            return None
        return QuittableResolve(self.pm, self.fs, live[0])

    def hidden(self, cfg=None):
        return rcb.HiddenResolve(cfg or self.cfg, connect=self.connect, popen=self.fs.popen, run=self.fs.run,
                                 sleep=lambda s: None, clock=mono(), kill=self.fs.kill)


class ProcessListTests(Base):
    def test_finds_resolve_but_not_its_crash_reporter_or_this_app(self):
        self.fs.procs = {10: GUI, 11: NOGUI, 12: EXE + " -reportCrash /tmp/x -versionUpdate",
                         13: "/Applications/Resolve Backup.app/Contents/MacOS/Resolve Backup",
                         14: "/usr/bin/grep Resolve"}
        self.assertEqual(rcb.resolve_processes(self.fs.run), [(10, GUI), (11, NOGUI)])

    def test_front_app(self):
        self.fs.front = 42
        self.assertEqual(rcb.front_app_pid(self.fs.run), 42)
        self.fs.front = None
        self.assertIsNone(rcb.front_app_pid(self.fs.run))


class HiddenResolveTests(Base):
    def test_launch_connect_and_quit(self):
        h = self.hidden()
        self.ready_after = 3
        self.assertTrue(h.launch())
        self.assertEqual(self.fs.commands[0], [EXE, "-nogui"])
        self.assertIsNotNone(h.connect(self.cfg))
        self.assertEqual(self.connects, 4)                # waited for it to start answering
        h.quit()
        self.assertEqual(self.fs.procs, {})
        self.assertEqual(self.fs.signals, [])             # quit politely, no signals
        self.assertNotIn("open", [c[0] for c in self.fs.commands])

    def test_gives_up_if_it_exits_while_starting(self):
        h = self.hidden()
        h.launch()
        self.fs.procs.clear()
        self.assertIsNone(h.connect(self.cfg))

    def test_bringing_it_to_the_front_hands_resolve_over(self):
        h = self.hidden()
        h.launch()
        h.connect(self.cfg)
        self.assertFalse(h.wanted())
        self.fs.front = h.pid
        self.assertTrue(h.wanted())
        h.quit()
        self.assertEqual(self.fs.procs, {})
        self.assertIn(["open", "-a", "/Applications/DaVinci Resolve/DaVinci Resolve.app"], self.fs.commands)

    def test_quit_while_still_starting_waits_to_quit_properly(self):
        h = self.hidden()
        self.ready_after = 5
        h.launch()
        h.quit()                                          # never connected yet
        self.assertEqual(self.fs.procs, {})
        self.assertEqual(self.fs.signals, [])             # killing it would bring up Resolve's crash reporter

    def test_stuck_resolve_is_stopped(self):
        h = self.hidden()
        h.launch()
        h.connect(self.cfg)
        self.fs.quit_ignored = True
        h.quit()
        self.assertEqual(self.fs.signals, [signal.SIGKILL])  # SIGTERM makes Resolve crash and leave helpers
        self.assertEqual(self.fs.procs, {})


class ServiceRig(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(rcb.HiddenResolve, "available", staticmethod(lambda cfg: True))
        p.start()
        self.addCleanup(p.stop)
        orig_dirs = rcb.resolve_log_dirs
        rcb.resolve_log_dirs = lambda: []
        self.addCleanup(setattr, rcb, "resolve_log_dirs", orig_dirs)
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps({"backup_dir": str(self.tmp / "out"), "min_free_gb": 0,
                                             "pause_between_exports_seconds": 0, "dashboard": {"port": 0}}))
        self.clock = Clock(dt.datetime(2026, 10, 13, 12, 0, 0))
        self.status = rcb.LiveStatus()
        self.gui_connects = 0

        def gui_connect(cfg):
            self.gui_connects += 1
            return FakeResolve(self.pm)
        self.watched = []
        self.svc = rcb.Service(self.cfg_path, status=self.status, connect=gui_connect, clock=self.clock,
                               state_dir=self.tmp, hidden_factory=lambda cfg: self.hidden(cfg),
                               processes=lambda: rcb.resolve_processes(self.fs.run), watchdog=self.watched.append)

class ServiceHiddenTests(ServiceRig):
    def test_backs_up_through_a_hidden_resolve_when_none_is_open(self):
        self.pm.add([], "Promo", stamp(self.clock.t, minutes=5))
        seen = {}
        orig = self.pm.ExportProject

        def spy(name, path, stills=True):
            seen["resolve"] = self.status.snapshot()["resolve"]
            seen["procs"] = dict(self.fs.procs)
            return orig(name, path, stills)
        self.pm.ExportProject = spy
        self.svc.tick()
        self.assertEqual(self.pm.exports, ["Promo"])
        self.assertTrue(seen["resolve"]["hidden"])
        self.assertEqual(list(seen["procs"].values()), [NOGUI])
        self.assertEqual(self.fs.procs, {})               # quit afterwards
        self.assertEqual(self.watched, [500])             # with a watchdog on it while it ran
        self.assertEqual(self.gui_connects, 0)
        self.assertFalse(self.status.snapshot()["resolve"]["connected"])

    def test_uses_the_open_resolve_when_the_user_has_it_open(self):
        self.fs.procs = {77: GUI}
        self.pm.add([], "Promo", stamp(self.clock.t, minutes=5))
        self.svc.tick()
        self.assertEqual(self.pm.exports, ["Promo"])
        self.assertEqual(self.gui_connects, 1)
        self.assertEqual([c for c in self.fs.commands if c[0] != "ps"], [])   # nothing started
        self.assertEqual(self.fs.procs, {77: GUI})        # and the user's Resolve left alone

    def test_takes_over_a_hidden_resolve_left_running(self):
        self.fs.procs = {88: NOGUI}
        self.pm.add([], "Promo", stamp(self.clock.t, minutes=5))
        self.svc.tick()
        self.assertEqual(self.pm.exports, ["Promo"])
        self.assertEqual(self.fs.procs, {})
        self.assertNotIn([EXE, "-nogui"], self.fs.commands)
        self.assertEqual(self.watched, [88])

    def test_turned_off_uses_the_normal_connection(self):
        with mock.patch.object(rcb.HiddenResolve, "available", staticmethod(lambda cfg: False)):
            self.svc.tick()
        self.assertEqual(self.gui_connects, 1)
        self.assertEqual(self.fs.commands, [])

    def test_opening_resolve_mid_check_stops_and_hands_over(self):
        for i in range(5):
            self.pm.add([], f"P{i}", stamp(self.clock.t, minutes=5))
        orig = self.pm.ExportProject

        def spy(name, path, stills=True):
            self.fs.front = next(p for p, a in self.fs.procs.items() if "-nogui" in a)  # user opens Resolve
            return orig(name, path, stills)
        self.pm.ExportProject = spy
        self.svc.tick()
        self.assertEqual(len(self.pm.exports), 1)
        self.assertEqual(self.status.snapshot()["last_cycle"]["status"], "interrupted")
        self.assertEqual(self.fs.procs, {})
        self.assertEqual(self.fs.commands[-1][:2], ["open", "-a"])
        # the next check (through the Resolve the user now has open) carries on where it stopped
        self.fs.procs = {99: GUI}
        self.pm.ExportProject = orig
        self.svc.request_run_now()
        self.svc.tick()
        self.assertEqual(len(self.pm.exports), 5)



A = "c31fb696-ac7b-4ad7-90cf-73708407fb40"
B = "0af96a7b-28e8-4037-9211-489e97dd6489"
C = "9089d4db-5a9c-48cc-abe5-ed5ce2eb0899"
NAMES = {A: "WashOrgSrvrDB_1", B: "WashOrgBackup_1", C: "WashOrgSrvrDyson_1"}
ORIGINAL = f"cloud*:{A}\ndisk:Local Database\nnetwork:washdb2023_110.0.0.53\n"


def dbname(uuid):
    return "db_" + uuid.replace("-", "")


class HiddenStuckTests(ServiceRig):
    """A hidden Resolve that never answers must not be started and force-stopped every few minutes for days
    (it was, about 108 times a day for 10 days in Nov 2026, before the Mac froze)."""

    def setUp(self):
        super().setUp()
        self.ready_after = 10 ** 9   # never answers
        self.alerts = []
        self.svc.backup.alert = lambda *a: self.alerts.append(a)
        self.now = 1_000_000.0
        self.svc.wall = lambda: self.now

    def run_once(self) -> float:
        self.svc._run_cycle()
        return (self.svc.next_run - self.now) / 60

    def test_waits_longer_after_each_failed_start_and_reports_it(self):
        waits = [self.run_once() for _ in range(7)]
        for got, want in zip(waits, [5, 10, 20, 40, 80, 120, 120]):
            self.assertAlmostEqual(got, want, delta=want * 0.06)
        stuck = self.status.get("hidden_stuck")
        self.assertEqual(stuck["fails"], 7)
        self.assertIn("restart this Mac", stuck["message"])
        self.assertEqual(len(self.alerts), 1)              # once, at the third
        self.assertEqual(self.fs.procs, {})                # each one was stopped

    def test_not_reported_before_three(self):
        self.run_once()
        self.run_once()
        self.assertIsNone(self.status.get("hidden_stuck"))
        self.assertEqual(self.alerts, [])

    def test_an_answer_clears_it(self):
        for _ in range(4):
            self.run_once()
        self.ready_after = 0
        self.connects = 0
        normal = self.svc._wait_after_cycle() / 60
        self.assertAlmostEqual(self.run_once(), normal, delta=normal * 0.06)   # back to the normal schedule
        self.assertIsNone(self.status.get("hidden_stuck"))
        self.assertEqual(self.svc._hidden_fails, 0)

    def test_one_that_cannot_be_killed_is_reported_at_once(self):
        def kill(pid, sig):
            if pid not in self.fs.procs:
                raise ProcessLookupError(pid)
            self.fs.signals.append(sig)               # but it stays
        self.fs.kill = kill
        self.run_once()
        self.assertEqual(self.fs.signals[-1], signal.SIGKILL)
        stuck = self.status.get("hidden_stuck")
        self.assertTrue(stuck["unkillable"])
        self.assertEqual(len(self.alerts), 1)

    def test_menu_bar_shows_it_as_a_problem(self):
        s = menubar.summarize({"state": "waiting_for_resolve", "next_run_at": "2026-11-30T15:00:00",
                               "hidden_stuck": {"fails": 3, "since": "2026-11-30T14:00:00",
                                                "message": "Backups have stopped."}})
        self.assertEqual((s["key"], s["colour"]), ("bad", "bad"))
        self.assertIn("15:00", s["detail"])
        alerts = menubar.Alerts()
        self.assertIsNotNone(alerts.check(s))
        self.assertIsNone(alerts.check(s))


class LibraryRig(Base):
    """Three cloud libraries, Resolve's activedb.conf and a hidden Resolve that opens whichever it names."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(rcb.HiddenResolve, "available", staticmethod(lambda cfg: True))
        p.start()
        self.addCleanup(p.stop)
        logs = self.tmp / "logs"
        logs.mkdir()
        (logs / "ResolveDebug.txt").write_text("".join(f"BlackmagicID: PL({u}:'{n}':D)\n" for u, n in NAMES.items()))
        orig_dirs = rcb.resolve_log_dirs
        rcb.resolve_log_dirs = lambda: [logs]
        self.addCleanup(setattr, rcb, "resolve_log_dirs", orig_dirs)
        self.conf = self.tmp / "prefs" / "activedb.conf"
        self.conf.parent.mkdir()
        self.conf.write_text(ORIGINAL)
        self.cfg_path = self.tmp / "config.json"
        self.write_cfg()
        self.clock = Clock(dt.datetime(2026, 10, 13, 12, 0, 0))
        self.status = rcb.LiveStatus()
        self.opened = []          # library each hidden Resolve opened
        self.conf_when_opened_for_user = None
        self.fallback = None      # set to make Resolve ignore the file and open this instead
        real_run = self.fs.run

        def run(cmd, **kw):
            if cmd[0] == "open":
                self.conf_when_opened_for_user = self.conf.read_text()
            return real_run(cmd, **kw)
        self.fs.run = run

    def write_cfg(self, **over):
        self.cfg_path.write_text(json.dumps({"backup_dir": str(self.tmp / "out"), "min_free_gb": 0,
                                             "pause_between_exports_seconds": 0, "dashboard": {"port": 0}, **over}))

    def service(self, connect=lambda c: None):
        return rcb.Service(self.cfg_path, status=self.status, connect=connect, clock=self.clock,
                           state_dir=self.tmp, hidden_factory=lambda cfg: self.hidden(cfg),
                           processes=lambda: rcb.resolve_processes(self.fs.run), watchdog=lambda pid: None,
                           active_library=rcb.ActiveLibrary(self.conf, self.tmp / "activedb.conf.saved"))

    def connect(self, cfg):
        r = super().connect(cfg)
        if r:
            m = rcb.re.search(r"^cloud\*:(\S+)$", self.conf.read_text(), rcb.re.M)
            db = self.fallback or {"DbType": "PostgreSQL", "DbName": dbname(m.group(1)), "IpAddress": "aws"}
            self.pm.db = db
            self.opened.append((db["DbName"], self.connects))
        return r


class RotationTests(LibraryRig):
    """Each hidden check opens the next cloud library by editing Resolve's activedb.conf, then puts it back."""

    def check(self, svc):
        self.connects = 0
        svc.request_run_now()
        svc.tick()
        self.assertEqual(self.fs.procs, {})
        return self.status.snapshot()["last_cycle"]["status"]

    def test_takes_each_library_in_turn_and_puts_the_choice_back(self):
        svc = self.service()
        for _ in range(4):
            self.assertEqual(self.check(svc), "ok")
            self.assertEqual(self.conf.read_text(), ORIGINAL)       # back as the user left it
            self.clock.advance(minutes=2)
        # never-checked libraries first, alphabetically: Backup, SrvrDB, SrvrDyson; then the oldest again
        self.assertEqual([o[0] for o in self.opened], [dbname(B), dbname(A), dbname(C), dbname(B)])
        self.assertFalse((self.tmp / "activedb.conf.saved").exists())
        st = svc.backup.load_state()
        self.assertEqual({r["folder"] for r in st["databases"].values()}, set(NAMES.values()))

    def test_skip_libraries(self):
        self.write_cfg(skip_libraries=["WashOrgBackup_1"])
        svc = self.service()
        self.check(svc)
        self.clock.advance(minutes=2)
        self.check(svc)
        self.assertEqual([o[0] for o in self.opened], [dbname(A), dbname(C)])

    def test_turned_off_leaves_the_file_alone(self):
        self.write_cfg(rotate_libraries=False)
        svc = self.service()
        self.check(svc)
        self.assertEqual([o[0] for o in self.opened], [dbname(A)])
        self.assertEqual(self.conf.read_text(), ORIGINAL)

    def test_library_that_does_not_open_is_reported_and_skipped_next_time(self):
        svc = self.service()
        self.fallback = {"DbType": "Disk", "DbName": "Local Database"}
        self.assertEqual(self.check(svc), "library_not_opened")
        self.assertEqual(self.conf.read_text(), ORIGINAL)
        self.fallback = None
        self.clock.advance(minutes=2)
        self.assertEqual(self.check(svc), "ok")
        self.assertEqual(self.opened[-1][0], dbname(A))                # moved on from Backup
        self.assertNotIn("Local Database", json.dumps(svc.backup.load_state().get("databases", {})))

    def test_only_swaps_a_cloud_library_for_another(self):
        self.conf.write_text("disk*:Local Database\n")
        svc = self.service()
        self.fallback = {"DbType": "Disk", "DbName": "Local Database"}
        self.assertEqual(self.check(svc), "ok")
        self.assertEqual(self.conf.read_text(), "disk*:Local Database\n")

    def test_choice_put_back_before_resolve_is_reopened_for_the_user(self):
        svc = self.service()
        self.pm.add([], "P", stamp(self.clock.t, minutes=5))
        orig = self.pm.ExportProject

        def spy(name, path, stills=True):
            self.fs.front = next(p for p, a in self.fs.procs.items() if "-nogui" in a)
            return orig(name, path, stills)
        self.pm.ExportProject = spy
        self.check(svc)
        self.assertEqual(self.conf_when_opened_for_user, ORIGINAL)

    def test_left_changed_by_a_crash_is_put_back_at_start_up(self):
        (self.tmp / "activedb.conf.saved").write_text(ORIGINAL)
        self.conf.write_text(f"cloud*:{C}\ndisk:Local Database\n")
        self.service()
        self.assertEqual(self.conf.read_text(), ORIGINAL)
        self.assertFalse((self.tmp / "activedb.conf.saved").exists())

    def test_library_uuid(self):
        self.assertEqual(rcb.library_uuid(dbname(A)), A)
        self.assertIsNone(rcb.library_uuid("Local Database"))

class CreatingPM(FakePM):
    """FakePM that can also make folders and import projects."""

    def __init__(self):
        super().__init__()
        self.imports = []
        self.import_fails = False

    def CreateFolder(self, name):
        n = self._node()
        if name in n["folders"]:
            return False
        n["folders"][name] = {"projects": {}, "folders": {}}
        return True

    def DeleteFolder(self, name):
        return self._node()["folders"].pop(name, None) is not None

    def ImportProject(self, path, name=None):
        if self.import_fails or name in self._node()["projects"] or not Path(path).exists():
            return False
        self.imports.append((Path(path).read_bytes(), name, list(self.path)))
        self._node()["projects"][name] = {"mod": "2026-10-01 10:00:00", "collab": False}
        return True


JOB = {"library": "WashOrgSrvrDB_1", "template_path": ["Project_Template"], "template": "ProjectTemplate",
       "folder": ["WSMLondon", "WC105_WSM_Varley"], "project": "WC105_WSM_Varley_CV1"}


class MakeResolveProjectTests(unittest.TestCase):
    def setUp(self):
        self.pm = CreatingPM()
        self.pm.add(["Project_Template"], "ProjectTemplate", "2026-10-01 10:00:00")
        self.pm.add(["WSMLondon", "WC051_WSM_Old"], "WC051_WSM_Old_CV1", "2026-10-01 10:00:00")
        self.pm.path = ["WSMLondon"]  # where the user was looking
        self.tmp = Path(tempfile.mkdtemp())

    def node(self, *path):
        n = self.pm.tree
        for p in path:
            n = n["folders"][p]
        return n

    def test_copies_the_template_into_the_job_folder(self):
        r = rcb.make_resolve_project(self.pm, JOB, self.tmp)
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(self.pm.imports, [(b"DRP:ProjectTemplate", "WC105_WSM_Varley_CV1", ["WSMLondon", "WC105_WSM_Varley"])])
        self.assertEqual(self.pm.loads, [])               # nothing is ever opened
        self.assertEqual(self.pm.path, ["WSMLondon"])     # put back where the user was
        self.assertEqual(list(self.tmp.iterdir()), [])    # no temporary .drp left
        self.assertEqual(rcb.make_resolve_project(self.pm, JOB, self.tmp)["state"], "exists")
        self.assertEqual(len(self.pm.imports), 1)

    def test_missing_template(self):
        r = rcb.make_resolve_project(self.pm, {**JOB, "template": "Nope"}, self.tmp)
        self.assertEqual(r["state"], "failed")
        self.assertIn("Project_Template/Nope", r["message"])
        self.assertNotIn("WC105_WSM_Varley", self.node("WSMLondon")["folders"])

    def test_failed_import_removes_only_the_folders_it_made(self):
        self.pm.import_fails = True
        r = rcb.make_resolve_project(self.pm, {**JOB, "folder": ["NewClient", "WC105_New_Job"]}, self.tmp)
        self.assertEqual(r["state"], "failed")
        self.assertNotIn("NewClient", self.pm.tree["folders"])
        r = rcb.make_resolve_project(self.pm, JOB, self.tmp)
        self.assertNotIn("WC105_WSM_Varley", self.node("WSMLondon")["folders"])
        self.assertIn("WC051_WSM_Old", self.node("WSMLondon")["folders"])  # existing client folder kept


class FindJobTests(unittest.TestCase):
    def test_finds_a_job_under_any_folder_or_name(self):
        pm = CreatingPM()
        pm.add(["WSMLondon", "WC144_WSM_Zara_Deportivo"], "WC144_WSM_Zara_Deportivo_CV1", "2026-10-01 10:00:00")
        pm.add(["Misc"], "wc144 grade test", "2026-10-01 10:00:00")       # not named for it: no
        pm.add(["Misc", "WC144_Bits"], "Grade", "2026-10-01 10:00:00")    # in a folder named for it: yes
        pm.add(["WSM", "WC1440_Other"], "WC1440_Other_CV1", "2026-10-01 10:00:00")  # another job number
        pm.path = ["Misc"]
        self.assertEqual(sorted(rcb.find_job_projects(pm, "WC144")),
                         ["Misc/WC144_Bits/Grade", "WSMLondon/WC144_WSM_Zara_Deportivo/WC144_WSM_Zara_Deportivo_CV1"])
        self.assertEqual(pm.path, ["Misc"])

    def test_job_number(self):
        self.assertEqual(rcb.job_number("WC146_SaatchiSaatchi_PlusNet"), "WC146")
        self.assertEqual(rcb.job_number("WC146"), "WC146")
        self.assertIsNone(rcb.job_number("Project_Template"))


class NewProjectServiceTests(LibraryRig):
    """The service makes a new job's Resolve project before carrying on with backups."""

    FIELDS = {"job": "WC105_WSM_Varley", "client_folder": "WSMLondon"}

    def setUp(self):
        super().setUp()
        self.pm = CreatingPM()
        self.pm.add(["Project_Template"], "ProjectTemplate", "2026-10-01 10:00:00")
        self.write_cfg(project_setup={"resolve": {"enabled": True, "library": "WashOrgSrvrDB_1",
                                                  "template": "Project_Template/ProjectTemplate"}})

    def made(self):
        return self.pm.tree["folders"].get("WSMLondon", {}).get("folders", {}).get("WC105_WSM_Varley", {}).get("projects", {})

    def test_in_a_hidden_resolve_on_the_right_library(self):
        self.write_cfg(rotate_libraries=False, project_setup={"resolve": {
            "enabled": True, "library": "WashOrgSrvrDB_1", "template": "Project_Template/ProjectTemplate"}})
        self.conf.write_text(ORIGINAL.replace(f"cloud*:{A}", f"cloud*:{B}"))  # the user last used another library
        svc = self.service()
        svc.paused = True  # backups paused doesn't stop it
        plan = svc.setup.plan(self.FIELDS)
        self.assertEqual([r["kind"] for r in plan["locations"]], ["resolve"])
        self.assertEqual(plan["locations"][0]["path"], "WashOrgSrvrDB_1 / WSMLondon/WC105_WSM_Varley / WC105_WSM_Varley_CV1")
        r = svc.setup.create(self.FIELDS)
        self.assertEqual(r["resolve"]["state"], "queued")
        self.assertTrue(svc.setup.has_pending())
        svc.tick()
        self.assertIn("WC105_WSM_Varley_CV1", self.made())
        self.assertEqual(self.opened[0][0], dbname(A))
        self.assertEqual(self.fs.procs, {})                                        # hidden Resolve quit
        self.assertEqual(self.conf.read_text(), ORIGINAL.replace(f"cloud*:{A}", f"cloud*:{B}"))  # choice put back
        rec = svc.setup.recent(1)[0]
        self.assertEqual((rec["resolve"]["state"], rec["resolve"]["detail"]), ("done", None))
        self.assertFalse(svc.setup.has_pending())

    def test_not_made_again_when_made_by_hand_in_another_folder(self):
        self.write_cfg(rotate_libraries=False, project_setup={"resolve": {
            "enabled": True, "library": "WashOrgSrvrDB_1", "template": "Project_Template/ProjectTemplate"}})
        svc = self.service()
        svc.setup.create(self.FIELDS)
        self.pm.add(["WSM", "WC105_WSM_Varley"], "WC105_WSM_Varley_CV1", "2026-10-01 10:00:00")  # someone made it
        svc.tick()
        rec = svc.setup.recent(1)[0]["resolve"]
        self.assertEqual(rec["state"], "exists")
        self.assertIn("WashOrgSrvrDB_1 / WSM/WC105_WSM_Varley/WC105_WSM_Varley_CV1", rec["message"])
        self.assertEqual(self.made(), {})
        self.assertEqual(self.pm.imports, [])
        self.assertEqual(self.fs.procs, {})

    def test_not_made_when_in_another_library(self):
        self.write_cfg(rotate_libraries=False, project_setup={"resolve": {
            "enabled": True, "library": "WashOrgSrvrDB_1", "template": "Project_Template/ProjectTemplate"}})
        svc = self.service()
        svc.setup.create(self.FIELDS)
        st = svc.backup.load_state()
        st["projects"][f"{dbname(B)}::WSM/WC105_WSM_Varley/WC105_WSM_Varley_CV1"] = {"backed_up": True}
        svc.backup.save_state(st)
        svc.tick()
        rec = svc.setup.recent(1)[0]["resolve"]
        self.assertEqual(rec["state"], "exists")
        self.assertIn("WashOrgBackup_1 / WSM/WC105_WSM_Varley/WC105_WSM_Varley_CV1", rec["message"])
        self.assertEqual(self.pm.imports, [])

    def test_in_the_users_resolve_only_on_the_right_library(self):
        self.fs.procs[42] = GUI
        self.pm.db = {"DbType": "PostgreSQL", "DbName": dbname(B)}
        svc = self.service(connect=lambda c: FakeResolve(self.pm))
        rid = svc.setup.create(self.FIELDS)["id"]
        svc.tick()
        rec = svc.setup.recent(1)[0]["resolve"]
        self.assertEqual(rec["state"], "failed")
        self.assertIn("WashOrgBackup_1 open, not WashOrgSrvrDB_1", rec["message"])
        self.assertEqual(self.made(), {})
        self.pm.db = {"DbType": "PostgreSQL", "DbName": dbname(A)}  # they switch library, then press Retry
        self.assertTrue(svc.setup.retry(rid)["ok"])
        svc.tick()
        self.assertEqual(svc.setup.recent(1)[0]["resolve"]["state"], "done")
        self.assertIn("WC105_WSM_Varley_CV1", self.made())
        self.assertEqual(self.fs.procs, {42: GUI})  # their Resolve left alone
        self.assertFalse(svc.setup.retry(rid)["ok"])

    def test_in_another_database_from_the_template_backup(self):
        svc = self.service()
        plan = svc.setup.plan(self.FIELDS, None, "WashOrgBackup_1")
        row = plan["locations"][0]
        self.assertEqual((row["status"], row["library"]), ("template_missing", "WashOrgBackup_1"))  # no backup of it yet
        self.assertFalse(plan["can_create"])
        drp = self.tmp / "out" / "ProjectTemplate__20261001.drp"
        drp.parent.mkdir(parents=True, exist_ok=True)
        drp.write_bytes(b"template backup")
        st = svc.backup.load_state()
        st["projects"][f"{dbname(A)}::Project_Template/ProjectTemplate"] = {"last_file": str(drp), "backed_up": True}
        svc.backup.save_state(st)
        self.pm.tree["folders"].pop("Project_Template")  # the other database hasn't got the template
        plan = svc.setup.plan(self.FIELDS, None, "WashOrgBackup_1")
        self.assertEqual(plan["locations"][0]["path"], "WashOrgBackup_1 / WSMLondon/WC105_WSM_Varley / WC105_WSM_Varley_CV1")
        self.assertTrue(plan["can_create"])
        self.assertEqual(svc.setup.create(self.FIELDS, None, "WashOrgBackup_1")["resolve"]["state"], "queued")
        svc.tick()
        self.assertEqual(self.opened[0][0], dbname(B))  # the hidden Resolve opened the chosen database
        self.assertEqual(svc.setup.recent(1)[0]["resolve"]["state"], "done")
        self.assertEqual(self.pm.imports[0][:2], (b"template backup", "WC105_WSM_Varley_CV1"))
        self.assertTrue(drp.exists())  # the backup itself is left alone
        self.assertEqual(self.conf.read_text(), ORIGINAL)

    def test_a_resolve_that_stops_answering_is_given_up_on(self):
        svc = self.service()
        seen = {}

        def stuck(drp, name):  # never comes back until the watchdog stops Resolve
            seen.update(json.loads(svc.time_limit.path.read_text()))
            self.assertIsNone(svc.time_limit.overdue(seen["pid"]))  # not yet
            svc.time_limit.clock = lambda: seen["until"] + 1
            self.assertTrue(svc.time_limit.overdue(seen["pid"]))  # what the watchdog does
            self.fs.procs.pop(seen["pid"], None)
            return False
        self.pm.ImportProject = stuck
        svc.setup.create(self.FIELDS)
        svc.tick()
        self.assertEqual((seen["seconds"], seen["what"]), (rcb.PROJECT_LIMIT, "making WC105_WSM_Varley_CV1"))
        rec = svc.setup.recent(1)[0]["resolve"]
        self.assertEqual(rec["state"], "failed")
        self.assertIn("stopped answering", rec["message"])
        self.assertFalse(svc.time_limit.path.exists())
        self.assertEqual(self.fs.procs, {})

    def test_an_unknown_database_is_refused(self):
        row = self.service().setup.plan(self.FIELDS, None, "NotADatabase")["locations"][0]
        self.assertEqual(row["status"], "library_missing")

    def test_unfinished_jobs_are_offered_for_retry_after_a_restart(self):
        svc = self.service()
        svc.setup.create(self.FIELDS)
        again = self.service()
        rec = again.setup.recent(1)[0]["resolve"]
        self.assertEqual(rec["state"], "failed")
        self.assertIn("Retry", rec["message"])
        self.assertFalse(again.setup.has_pending())

    def test_a_queued_project_interrupts_a_backup_check(self):
        svc = self.service(connect=lambda c: FakeResolve(self.pm))
        self.fs.procs[42] = GUI
        self.pm.db = {"DbType": "PostgreSQL", "DbName": dbname(A)}
        for i in range(5):
            self.pm.add(["Busy"], f"P{i}", "2026-10-01 10:00:00")
        svc.setup._queue.append("nothing-real")  # as if a project had just been queued
        svc.request_run_now()
        svc._run_cycle()
        self.assertEqual(self.status.snapshot()["last_cycle"]["status"], "interrupted")

    def test_stop_ends_the_running_check(self):
        svc = None

        def connect(c):
            self.assertTrue(svc.request_stop_run())  # pressed while the check is running
            return FakeResolve(self.pm)
        svc = self.service(connect=connect)
        self.fs.procs[42] = GUI
        self.pm.db = {"DbType": "PostgreSQL", "DbName": dbname(A)}
        for i in range(3):
            self.pm.add(["Busy"], f"P{i}", "2026-10-01 10:00:00")
        svc.request_run_now()
        svc._run_cycle()
        self.assertEqual(self.status.snapshot()["last_cycle"]["status"], "interrupted")
        self.assertFalse(svc.request_stop_run())  # nothing running now
        self.assertFalse(svc.paused)               # only that check was stopped


class SafetyTests(Base):
    """What happens when the app or the power goes while a hidden check has Resolve's library choice changed."""

    def setUp(self):
        super().setUp()
        self.conf = self.tmp / "activedb.conf"
        self.conf.write_text(ORIGINAL)
        self.conf.chmod(0o666)
        self.saved = self.tmp / "app" / "activedb.conf.saved"
        self.lib = rcb.ActiveLibrary(self.conf, self.saved)
        self.dead = set()

    def watchdog(self, app=1, resolve=None, clock=None):
        arg = json.loads(rcb.watchdog_command(app, resolve, self.tmp / "none.json", self.conf, self.saved)[-1])
        alive = lambda pid: pid not in self.dead and (pid == app or pid in self.fs.procs)  # noqa: E731
        return rcb.run_watchdog(json.dumps(arg), alive=alive,
                                sleep=lambda s: self.ticks.pop(0)() if self.ticks else None,
                                hidden_factory=lambda cfg: self.hidden(cfg), clock=clock or (lambda: 0))

    def test_watchdog_stops_a_hidden_resolve_stuck_past_its_time_limit(self):
        h = self.hidden()
        h.launch()
        other = self.hidden()
        other.launch()
        now = [1000.0]
        limit = rcb.TimeLimit(self.saved.parent / rcb.DEADLINE_FILE, clock=lambda: now[0])
        self.saved.parent.mkdir(parents=True, exist_ok=True)
        with limit(h.pid, 600, "making X") as t:
            # a limit for another Resolve is none of this watchdog's business
            self.ticks = [lambda: now.__setitem__(0, 1700.0), lambda: None, lambda: self.fs.procs.pop(other.pid)]
            self.watchdog(resolve=other.pid, clock=lambda: now[0])
            self.assertIn(h.pid, self.fs.procs)
            self.assertEqual(self.fs.signals, [])
            now[0] = 1000.0
            self.ticks = [lambda: None, lambda: now.__setitem__(0, 1601.0)]  # in time, then over
            self.watchdog(resolve=h.pid, clock=lambda: now[0])
            self.assertNotIn(h.pid, self.fs.procs)
            self.assertEqual(self.fs.signals, [signal.SIGKILL])
        self.assertTrue(t.fired)
        self.assertFalse(limit.path.exists())
        with limit(h.pid, 600, "making Y") as t:
            pass
        self.assertFalse(t.fired)

    def test_no_time_limit_on_the_users_own_resolve(self):
        limit = rcb.TimeLimit(self.tmp / "d.json")
        with limit(None, 1, "backing up X") as t:
            self.assertFalse(limit.path.exists())
        self.assertFalse(t.fired)

    def test_writes_are_atomic_and_keep_resolves_permissions(self):
        self.assertTrue(self.lib.point_at(C))
        self.assertEqual(self.conf.read_text().splitlines()[0], f"cloud*:{C}")
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o666)
        self.assertEqual(self.saved.read_text(), ORIGINAL)
        self.assertEqual([p.name for p in self.tmp.iterdir() if "rcb-tmp" in p.name], [])
        self.lib.restore()
        self.assertEqual(self.conf.read_text(), ORIGINAL)
        self.assertEqual(self.conf.stat().st_mode & 0o777, 0o666)

    def test_a_failed_write_leaves_the_old_file(self):
        with mock.patch.object(rcb.os, "replace", side_effect=OSError("disk gone")):
            self.assertFalse(self.lib.point_at(C))
        self.assertEqual(self.conf.read_text(), ORIGINAL)
        self.assertEqual([p.name for p in self.tmp.iterdir() if "rcb-tmp" in p.name], [])

    def test_watchdog_quits_the_hidden_resolve_when_the_app_dies(self):
        h = self.hidden()
        h.launch()
        self.lib.point_at(C)
        self.ticks = [lambda: None, lambda: self.dead.add(1)]   # the app is force-quit a moment later
        self.watchdog(resolve=h.pid)
        self.assertEqual(self.fs.procs, {})                    # hidden Resolve quit...
        self.assertEqual(self.fs.signals, [])                  # ...properly, through scripting
        self.assertEqual(self.conf.read_text(), ORIGINAL)      # and the user's choice put back
        self.assertNotIn("open", [c[0] for c in self.fs.commands])

    def test_watchdog_hands_resolve_over_if_the_user_had_opened_it(self):
        h = self.hidden()
        h.launch()
        self.lib.point_at(C)
        self.fs.front = h.pid
        conf_at_open = []
        real_run = self.fs.run
        self.fs.run = lambda cmd, **kw: (conf_at_open.append(self.conf.read_text()) if cmd[0] == "open" else None,
                                         real_run(cmd, **kw))[1]
        self.dead.add(1)
        self.watchdog(resolve=h.pid)
        self.assertEqual(conf_at_open, [ORIGINAL])             # put back before Resolve opened for them

    def test_watchdog_does_nothing_while_the_app_is_alive(self):
        h = self.hidden()
        h.launch()
        self.lib.point_at(C)
        self.ticks = [lambda: self.fs.procs.clear()]           # the app quits it normally
        self.watchdog(resolve=h.pid)
        self.assertEqual(self.conf.read_text().splitlines()[0], f"cloud*:{C}")   # the app restores, not us
        self.assertTrue(self.saved.exists())

    def test_watchdog_restores_if_both_are_gone(self):
        self.lib.point_at(C)
        self.dead.add(1)
        self.ticks = []
        self.watchdog(resolve=12345)
        self.assertEqual(self.conf.read_text(), ORIGINAL)

    def test_watchdog_command(self):
        cmd = rcb.watchdog_command(1, 2, Path("/c.json"), self.conf, self.saved)
        self.assertEqual(cmd[1:3], [str(Path(rcb.__file__).resolve()), rcb.WATCHDOG_FLAG])
        self.assertEqual(json.loads(cmd[3])["resolve"], 2)
        with mock.patch.object(rcb.sys, "frozen", True, create=True):
            self.assertEqual(rcb.watchdog_command(1, 2, Path("/c.json"), self.conf, self.saved)[1],
                             rcb.WATCHDOG_FLAG)

class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg_path = self.tmp / "config.json"
        self.clock = Clock(dt.datetime(2026, 10, 13, 12, 0, 0))
        self.wall = lambda: 1_800_000_000.0

    def svc(self, **cfg):
        base = {"backup_dir": str(self.tmp / "out"), "min_free_gb": 0, "dashboard": {"port": 0}}
        self.cfg_path.write_text(json.dumps({**base, **cfg}))
        return rcb.Service(self.cfg_path, connect=lambda c: None, clock=self.clock, wall=self.wall,
                           state_dir=self.tmp)

    def test_interval_zero_means_continuously(self):
        self.assertEqual(self.svc(interval_minutes=0)._wait_after_cycle(), 60)

    def test_off_hours_interval(self):
        s = self.svc(interval_minutes=0, active_hours=["07:00", "11:00"], off_hours_interval_minutes=60)
        self.assertEqual(s._wait_after_cycle(), 3600)     # 12:00 is out of hours
        self.clock.t = dt.datetime(2026, 10, 13, 6, 30)
        self.assertEqual(s._wait_after_cycle(), 1800)     # but never past 07:00
        self.clock.t = dt.datetime(2026, 10, 13, 8, 0)
        self.assertEqual(s._wait_after_cycle(), 60)

    def test_off_hours_checks_run_and_show_when_next(self):
        s = self.svc(active_hours=["07:00", "11:00"], off_hours_interval_minutes=60)
        s.tick()
        snap = s.status.snapshot()
        self.assertEqual(snap["state"], "outside_active_hours")
        self.assertEqual(snap["last_cycle"]["status"], "resolve_unavailable")   # a check did run
        self.assertIsNotNone(snap["next_run_at"])

    def test_no_off_hours_checks_by_default(self):
        s = self.svc(active_hours=["07:00", "11:00"])
        s.tick()
        snap = s.status.snapshot()
        self.assertIsNone(snap.get("last_cycle"))        # no check ran
        self.assertIsNone(snap["next_run_at"])

    def test_settings_validation(self):
        clean, errs = rcb.validate_settings({"interval_minutes": 0, "off_hours_interval_minutes": 120,
                                             "background_resolve": False})
        self.assertEqual(errs, {})
        self.assertEqual(clean, {"interval_minutes": 0, "off_hours_interval_minutes": 120,
                                 "background_resolve": False})
        _, errs = rcb.validate_settings({"off_hours_interval_minutes": -1, "background_resolve": "yes"})
        self.assertEqual(set(errs), {"off_hours_interval_minutes", "background_resolve"})


if __name__ == "__main__":
    unittest.main()


class StrayTests(unittest.TestCase):
    """Leftovers of a crashed Resolve hold its scripting port; they're found and stopped."""

    PS = ("  100     1 /Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve -reportCrash /tmp/x -versionUpdate\n"
          "  101     1 fuscript -s\n"
          "  102   300 fuscript -s\n"                       # still has its Resolve: left alone
          "  300     1 /Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve\n"
          "  400     1 /usr/bin/something fuscript\n")

    def run_ps(self, cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=self.PS, stderr="")

    def test_finds_crash_reporter_and_orphaned_fuscript(self):
        self.assertEqual([p for p, _ in rcb.resolve_strays(self.run_ps)], [100, 101])

    def test_clear_kills_them(self):
        killed = []
        with self.assertLogs(rcb.log, "WARNING"):
            n = rcb.clear_resolve_strays(self.run_ps, lambda pid, sig: killed.append((pid, sig)))
        self.assertEqual(n, 2)
        self.assertEqual(killed, [(100, signal.SIGKILL), (101, signal.SIGKILL)])

    def test_force_stop_clears_strays(self):
        fs = FakeOS()
        h = rcb.HiddenResolve({"background_resolve": True}, popen=fs.popen, run=fs.run, kill=fs.kill,
                              sleep=lambda s: None, clock=itertools.count().__next__)
        h.launch()
        fs.procs[900] = "fuscript -s"                     # FakeOS ps has no ppid column, so add one via run
        ps = "".join(f"{p:>6} {1 if 'fuscript' in a else 0:>5} {a}\n" for p, a in fs.procs.items())
        h.run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=ps, stderr="")
        self.assertTrue(h.force_stop())
        self.assertEqual(fs.procs, {})
        self.assertEqual(fs.signals, [signal.SIGKILL, signal.SIGKILL])
