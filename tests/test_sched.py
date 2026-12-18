import unittest

from tests.test_core_helpers import MIN, NOW, inp, lease, cfg
from bouncer.sched import eff_prio, learned_peak, schedule


def granted_ids(out):
    return [g["id"] for g in out["grants"]]


class OverAdmit(unittest.TestCase):
    """Reserve the learned peak even when early measurements are small."""

    def test_spike_after_launch_keeps_reservation(self):
        # J1 just launched: measures 1 GB but its kind's learned peak is 20 GB. Machine shows only ~6 GB used.
        j1 = lease(1, kind="render-batch", state="running", mem=8, started_ago=0.1)
        j2 = lease(2, kind="render-batch", mem=8, queued_ago=1)
        o = schedule(inp([j1, j2], remotebox={"used_gb": 6.0, "measured": {"L0001": 1.0}}, peaks={"render-batch": 20.0}))
        self.assertEqual(granted_ids(o), [], "a snapshot gate would admit here")
        self.assertIn("mem needs 20.0", o["waiting"]["L0002"])
        self.assertIn("job1 L0001 reserves 20.0", o["waiting"]["L0002"])

    def test_measured_above_declared_wins(self):
        j1 = lease(1, state="running", mem=8, started_ago=5)
        j2 = lease(2, mem=30)
        # j1 measures 18 GB (declared 8): reserve is 18, unmanaged is 5, so free = 44.8-5-18 = 21.8 < 30
        o = schedule(inp([j1, j2], remotebox={"used_gb": 23.0, "measured": {"L0001": 18.0}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("free after reservations 21.8", o["waiting"]["L0002"])

    def test_unmanaged_is_machine_used_minus_managed_measured(self):
        o = schedule(inp([lease(1, mem=20)], remotebox={"used_gb": 30.0}))
        self.assertEqual(granted_ids(o), [])        # 44.8 - 30 = 14.8 free
        self.assertIn("unmanaged 30.0", o["waiting"]["L0001"])
        o = schedule(inp([lease(1, mem=20)], remotebox={"used_gb": 24.0}))
        self.assertEqual(granted_ids(o), ["L0001"])


class BackfillGap(unittest.TestCase):
    """Backfill uses resources while the blocked queue head waits."""

    def setup(self, preview_est=60, editor_started_ago=100):
        ed = lease(1, "interactive-editor", kind="editor", state="running", mem=13, gpu="gpu0", slots=["editor", "heavy"],
                   est=240, started_ago=editor_started_ago)
        render = lease(2, "render", kind="render-batch", mem=26, gpu="gpu1", slots=["heavy"], est=120, queued_ago=5)
        small = lease(3, "preview", kind="preview", mem=10, gpu="gpu1", est=preview_est, queued_ago=1, prio=40)
        # Unmanaged apps use 18 GB: free = 44.8 - 18 - 13 = 13.8 GB, so render (26) cannot start
        return [ed, render, small], {"used_gb": 31.0, "measured": {"L0001": 13.0}}

    def test_backfill_fills_gap_without_delaying_head(self):
        ls, mr = self.setup(preview_est=60)           # editor ends in 140 min; preview runs 60
        o = schedule(inp(ls, remotebox=mr))
        self.assertEqual(granted_ids(o), ["L0003"], "machine must not idle while a smaller lease fits")
        self.assertIn("mem needs 26.0 GB, free after reservations 13.8 GB", o["waiting"]["L0002"])
        self.assertIn("interactive-editor L0001 reserves 13.0", o["waiting"]["L0002"])

    def test_backfill_refused_when_it_would_delay_head(self):
        ls, mr = self.setup(preview_est=200)          # outlasts the editor (shadow 140 min away)
        o = schedule(inp(ls, remotebox=mr))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("backfill would delay render L0002", o["waiting"]["L0003"])
        self.assertIn("shadow start is in 2h20m", o["waiting"]["L0003"])

    def test_backfill_ok_when_it_uses_nothing_the_head_waits_for(self):
        ls, mr = self.setup()
        # head blocked on a GPU only; a job that needs only a little memory but no gpu may run any length
        render = lease(2, "render", kind="render-batch", mem=5, gpu="gpu0", slots=["heavy"], est=120, queued_ago=5)
        tiny = lease(3, "tiny", mem=0, est=900, queued_ago=1, prio=10)
        o = schedule(inp([ls[0], render, tiny], remotebox=mr))
        self.assertEqual(granted_ids(o), ["L0003"])

    def test_head_starts_when_room_appears_not_starved(self):
        ls, mr = self.setup()
        ls[0]["state"] = "done"
        o = schedule(inp(ls, remotebox={"used_gb": 18.0}))
        self.assertEqual(granted_ids(o)[0], "L0002")        # head first, then whatever still fits

    def test_stream_of_small_jobs_cannot_starve_head(self):
        ls, mr = self.setup()
        smalls = [lease(10 + i, f"s{i}", mem=10, gpu=None, est=600, queued_ago=1, prio=40) for i in range(4)]
        o = schedule(inp([ls[0], ls[1]] + smalls, remotebox=mr))
        self.assertEqual(granted_ids(o), [], "10-hour jobs outlast the shadow time, so none may jump the head")


class StoppedLeasesKeepTheirLocks(unittest.TestCase):
    """Review finding: a prio-90 lane took the worktree of a lane stopped for a game, uncommitted work and all."""

    def test_stopped_lease_keeps_worktree_but_a_second_lease_cannot_take_it(self):
        a = lease(1, "A", state="paused_stopped", prio=10, claude=1, mem=5, worktree="D:\\wt\\x", queued_ago=30)
        b = lease(2, "B", prio=90, mem=5, worktree="d:\\WT\\x\\")
        o = schedule(inp([a, b]))
        self.assertEqual(granted_ids(o), ["L0001"], "A relaunches onto its own tree; B must not")
        self.assertIn("worktree", o["waiting"]["L0002"])
        self.assertIn("(stopped)", o["waiting"]["L0002"])

    def test_stopped_lease_keeps_singleton_slot_even_while_a_game_blocks_its_relaunch(self):
        a = lease(1, "A", kind="editor", state="paused_stopped", prio=10, mem=13, slots=["editor", "heavy"], queued_ago=30)
        b = lease(2, "B", kind="editor", prio=90, mem=13, slots=["editor", "heavy"])
        o = schedule(inp([a, b], holds={"remotebox": [{"kind": "game", "reason": "game running (x)", "blocks_resume": True}]}))
        self.assertEqual(granted_ids(o), [])
        o = schedule(inp([a, b]))
        self.assertEqual(granted_ids(o), ["L0001"])
        self.assertIn("slot editor full", o["waiting"]["L0002"])

    def test_stopped_lease_holds_no_memory(self):
        a = lease(1, "A", state="paused_stopped", prio=10, mem=30, worktree="D:\\wt\\x")
        c = lease(2, "C", prio=50, mem=30)
        o = schedule(inp([a, c], holds={"remotebox": [{"kind": "game", "reason": "g", "blocks_resume": True}]}, remotebox={"used_gb": 5.0}))
        self.assertEqual(o["ledger"]["remotebox"]["reserved"], 0.0)


class BackfillProtection(unittest.TestCase):
    def test_a_stream_of_small_jobs_cannot_starve_a_memory_blocked_lease_behind_a_slot_blocked_one(self):
        r1 = lease(1, "editor", kind="editor", state="running", mem=20, slots=["editor", "heavy"], est=240, started_ago=10)
        h1 = lease(2, "H1", kind="editor", mem=5, slots=["editor"], prio=80, queued_ago=1)       # waits on slot editor
        h2 = lease(3, "H2", mem=30, prio=70, queued_ago=1)                                              # waits on memory
        s1 = lease(4, "S1", mem=4, prio=50, est=600)
        s2 = lease(5, "S2", mem=4, prio=50, est=600)
        o = schedule(inp([r1, h1, h2, s1, s2], remotebox={"used_gb": 25.0, "measured": {"L0001": 20.0}}))
        self.assertIn("slot editor full", o["waiting"]["L0002"])
        self.assertIn("mem needs 30.0", o["waiting"]["L0003"])
        self.assertEqual(granted_ids(o), [], "the 4 GB stream must not take the memory H2 is waiting for")
        self.assertIn("delay H2", o["waiting"]["L0004"])
        # a short job that is gone before H2's shadow start is fine
        quick = lease(6, "quick", mem=4, prio=50, est=30)
        o = schedule(inp([r1, h1, h2, quick], remotebox={"used_gb": 25.0, "measured": {"L0001": 20.0}}))
        self.assertEqual(granted_ids(o), ["L0006"])

    def test_job_with_no_shared_blocker_still_may_not_leave_the_head_short_at_its_shadow(self):
        # the head waits only on the `heavy` slots; a 600-minute 20 GB job uses none of them, but when heavy frees
        # the head (25 GB) would no longer fit in memory
        h1 = lease(1, "u1", kind="worker-lane", state="running", mem=5, slots=["heavy"], est=60, started_ago=10)
        h2 = lease(2, "u2", kind="worker-lane", state="running", mem=5, slots=["heavy"], est=60, started_ago=10)
        head = lease(3, "head", kind="worker-lane", mem=25, slots=["heavy"], prio=80, queued_ago=1)
        big = lease(4, "big", mem=20, prio=50, est=600)
        small = lease(5, "small", mem=2, prio=50, est=600)
        mr = {"used_gb": 15.0, "measured": {"L0001": 5.0, "L0002": 5.0}}
        o = schedule(inp([h1, h2, head, big, small], remotebox=mr))
        self.assertIn("slot heavy full", o["waiting"]["L0003"])
        self.assertNotIn("L0004", granted_ids(o))
        self.assertIn("short on mem", o["waiting"]["L0004"])
        self.assertEqual(granted_ids(o), ["L0005"], "a 2 GB job leaves the head room: allowed")

    def test_two_backfilled_jobs_together_may_not_break_the_head(self):
        h1 = lease(1, "u1", kind="worker-lane", state="running", mem=5, slots=["heavy"], est=60, started_ago=10)
        h2 = lease(2, "u2", kind="worker-lane", state="running", mem=5, slots=["heavy"], est=60, started_ago=10)
        head = lease(3, "head", kind="worker-lane", mem=25, slots=["heavy"], prio=80, queued_ago=1)
        a = lease(4, "a", mem=8, prio=50, est=600)
        b = lease(5, "b", mem=8, prio=49, est=600)
        mr = {"used_gb": 15.0, "measured": {"L0001": 5.0, "L0002": 5.0}}
        o = schedule(inp([h1, h2, head, a, b], remotebox=mr))
        self.assertEqual(granted_ids(o), ["L0004"], "44.8 - 5 unmanaged - 8 = 31.8 fits the head; a second 8 GB job (23.8) would not")


class Aging(unittest.TestCase):
    def test_priority_ages_one_per_ten_minutes_capped(self):
        c = cfg()["sched"]
        l = lease(1, prio=50, queued_ago=95)
        self.assertEqual(eff_prio(l, NOW, c), 59)
        self.assertEqual(eff_prio(lease(1, prio=50, queued_ago=10000), NOW, c), 80)

    def test_old_low_priority_beats_new_higher_priority(self):
        old = lease(1, "old", prio=30, queued_ago=300, mem=30)      # eff 60
        new = lease(2, "new", prio=55, queued_ago=0, mem=30)        # eff 55
        o = schedule(inp([new, old]))                               # only one 30 GB fits
        self.assertEqual(granted_ids(o), ["L0001"])

    def test_ties_older_first(self):
        a = lease(1, "a", mem=30, queued_ago=5)
        b = lease(2, "b", mem=30, queued_ago=5)
        b["queued_at"] -= 1
        self.assertEqual(granted_ids(schedule(inp([a, b]))), ["L0002"])


class Locks(unittest.TestCase):
    def test_editor_slot_is_a_singleton_and_counts_as_heavy(self):
        a = lease(1, "ue1", kind="editor", state="running", mem=13, gpu="gpu0", slots=["editor", "heavy"], started_ago=10)
        b = lease(2, "ue2", kind="editor", mem=13, gpu="gpu0", slots=["editor", "heavy"])
        o = schedule(inp([a, b], remotebox={"used_gb": 18.0, "measured": {"L0001": 13.0}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("gpu gpu0 held by ue1 L0001", o["waiting"]["L0002"])
        self.assertIn("slot editor full", o["waiting"]["L0002"])

    def test_heavy_slots_two(self):
        ls = [lease(1, "u1", slots=["heavy"], mem=5, state="running", started_ago=1),
              lease(2, "u2", slots=["heavy"], mem=5, state="running", started_ago=1),
              lease(3, "u3", slots=["heavy"], mem=5)]
        o = schedule(inp(ls, remotebox={"used_gb": 15.0, "measured": {"L0001": 5, "L0002": 5}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("slot heavy full (2/2", o["waiting"]["L0003"])

    def test_worktree_lock_case_insensitive_on_remotebox(self):
        a = lease(1, "a", state="running", worktree="D:\\Worktrees\\Glow\\", started_ago=1, mem=5)
        b = lease(2, "b", worktree="d:/worktrees/glow", mem=5)
        o = schedule(inp([a, b], remotebox={"used_gb": 10, "measured": {"L0001": 5}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("worktree", o["waiting"]["L0002"])

    def test_worktree_case_sensitive_on_localbox(self):
        a = lease(1, "a", machine="localbox", state="running", worktree="/w/Glow", started_ago=1, mem=1)
        b = lease(2, "b", machine="localbox", worktree="/w/glow", mem=1)
        self.assertEqual(granted_ids(schedule(inp([a, b]))), ["L0002"])

    def test_gpu_exclusive_and_external_use(self):
        a = lease(1, "a", machine="localbox", gpu="gpu0", mem=1)
        o = schedule(inp([a], localbox={"ext_gpus_busy": ["gpu0"]}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("outside Bouncer", o["waiting"]["L0001"])
        a2 = lease(2, "b", machine="localbox", gpu="gpu0", mem=1)
        o = schedule(inp([a, a2]))
        self.assertEqual(granted_ids(o), ["L0001"])      # one gpu, two jobs

    def test_localbox_cpu_capacity(self):
        ls = [lease(i, f"c{i}", machine="localbox", kind="cargo", mem=8, cpu=4) for i in (1, 2)]
        o = schedule(inp(ls))
        self.assertEqual(granted_ids(o), ["L0001"])
        self.assertIn("cpu needs 4", o["waiting"]["L0002"])

    def test_localbox_mem_is_total_minus_reserve(self):
        o = schedule(inp([lease(1, machine="localbox", mem=40)], localbox={"used_gb": 10.0, "cap_mem": 46.0}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("localbox mem needs 40.0", o["waiting"]["L0001"])


class Occupancy(unittest.TestCase):
    def test_unmanaged_editor_occupies_editor_and_heavy(self):
        ue = lease(1, "ue", kind="editor", mem=13, gpu="gpu0", slots=["editor", "heavy"])
        o = schedule(inp([ue], remotebox={"occupancy": {"slots": {"editor": 1, "heavy": 1}}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("slot editor full (1/1: unmanaged process)", o["waiting"]["L0001"])
        worker = lease(2, "u", slots=["heavy"], mem=5)
        o = schedule(inp([worker], remotebox={"occupancy": {"slots": {"editor": 1, "heavy": 2}}}))
        self.assertEqual(granted_ids(o), [])                 # heavy 2/2 used by the unmanaged jobs
        o = schedule(inp([worker], remotebox={"occupancy": {"slots": {"editor": 1, "heavy": 1}}}))
        self.assertEqual(granted_ids(o), ["L0002"])

    def test_unmanaged_worker_lockfile_takes_the_worktree(self):
        l = lease(1, worktree="D:\\Worktrees\\scene", slots=["heavy"], mem=5)
        o = schedule(inp([l], remotebox={"occupancy": {"worktrees_locked": ["d:/worktrees/scene/"]}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("worktree", o["waiting"]["L0001"])


class Holds(unittest.TestCase):
    GAME = {"remotebox": [{"kind": "game", "reason": "game running (game.exe)", "blocks_resume": True}]}

    def test_game_hold_blocks_new_launches(self):
        o = schedule(inp([lease(1)], holds=self.GAME))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("remotebox on hold: game running", o["waiting"]["L0001"])

    def test_hold_is_per_machine(self):
        o = schedule(inp([lease(1), lease(2, machine="localbox", mem=1)], holds=self.GAME))
        self.assertEqual(granted_ids(o), ["L0002"])

    def test_window_blocks_launch_but_not_resume(self):
        win = {"remotebox": [{"kind": "window", "reason": "time window nightly", "blocks_resume": False}]}
        susp = lease(1, "s", state="paused_suspended", started_ago=30)
        o = schedule(inp([susp, lease(2)], holds=win))
        self.assertEqual(o["resumes"], ["L0001"])
        self.assertEqual(granted_ids(o), [])

    def test_suspended_resume_highest_priority_first_after_quiet(self):
        a = lease(1, "a", state="paused_suspended", prio=40, started_ago=30)
        b = lease(2, "b", state="paused_suspended", prio=70, started_ago=30)
        o = schedule(inp([a, b]))
        self.assertEqual(o["resumes"], ["L0002", "L0001"])
        o = schedule(inp([a, b], holds=self.GAME))
        self.assertEqual(o["resumes"], [])
        self.assertIn("paused: game running", o["waiting"]["L0001"])

    def test_stopped_relaunch_goes_through_admission_in_priority_order(self):
        a = lease(1, "a", state="paused_stopped", prio=40, mem=30, queued_ago=1)
        b = lease(2, "b", state="paused_stopped", prio=70, mem=30, queued_ago=1)
        o = schedule(inp([a, b]))
        self.assertEqual(o["grants"], [{"id": "L0002", "op": "relaunch_resume"}])

    def test_pending_resume_not_resent(self):
        s = lease(1, state="paused_suspended", pending=True)
        self.assertEqual(schedule(inp([s]))["resumes"], [])


class Chains(unittest.TestCase):
    def test_after_waits_then_runs(self):
        a = lease(1, "build", state="running", started_ago=1, mem=2)
        b = lease(2, "test", after=["build"], mem=2)
        o = schedule(inp([a, b], remotebox={"used_gb": 7.0, "measured": {"L0001": 2.0}}))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("waiting for build (running)", o["waiting"]["L0002"])
        a["state"] = "done"
        self.assertEqual(granted_ids(schedule(inp([a, b]))), ["L0002"])

    def test_after_failure_fails_dependants_transitively_over_ticks(self):
        a = lease(1, "build", state="failed")
        b = lease(2, "test", after=["build"])
        o = schedule(inp([a, b]))
        self.assertEqual(o["fail"], {"L0002": "dependency failed: build failed"})
        self.assertEqual(granted_ids(o), [])

    def test_after_unknown_name_waits(self):
        o = schedule(inp([lease(1, after=["ghost"])]))
        self.assertIn("no such lease yet", o["waiting"]["L0001"])

    def test_not_before_and_give_up(self):
        o = schedule(inp([lease(1, not_before=NOW + 600)]))
        self.assertIn("not before", o["waiting"]["L0001"])
        o = schedule(inp([lease(1, give_up_at=NOW - 1)]))
        self.assertEqual(o["expire"], ["L0001"])
        self.assertEqual(granted_ids(o), [])


class Usage(unittest.TestCase):
    def test_claude_blocked_until_reset_plus_two_minutes(self):
        l = lease(1, "lane", claude=1, mem=5)
        u = {"claude_blocked_until": NOW + 3600, "claude_note": "5-hour limit, resets 4:20am"}
        o = schedule(inp([l], usage=u))
        self.assertEqual(granted_ids(o), [])
        self.assertIn("usage: claude blocked until", o["waiting"]["L0001"])
        o = schedule(inp([l], usage=u, now=NOW + 3600 + 60))
        self.assertEqual(granted_ids(o), [])
        o = schedule(inp([l], usage=u, now=NOW + 3600 + 121))
        self.assertEqual(granted_ids(o), ["L0001"])

    def test_non_claude_lease_unaffected_by_claude_block(self):
        o = schedule(inp([lease(1, mem=5)], usage={"claude_blocked_until": NOW + 3600}))
        self.assertEqual(granted_ids(o), ["L0001"])

    def test_codex_thresholds(self):
        l = lease(1, codex=1, mem=5)
        self.assertEqual(granted_ids(schedule(inp([l], usage={"codex": {"primary_pct": 94, "secondary_pct": 99}}))), ["L0001"])
        self.assertEqual(granted_ids(schedule(inp([l], usage={"codex": {"primary_pct": 95, "secondary_pct": 10}}))), [])
        o = schedule(inp([l], usage={"codex": {"primary_pct": 10, "secondary_pct": 100}}))
        self.assertIn("usage: codex blocked", o["waiting"]["L0001"])

    def test_lane_caps(self):
        r = lease(1, "c1", claude=1, state="running", started_ago=1, mem=5)
        q = lease(2, "c2", claude=1, mem=5)
        o = schedule(inp([r, q], remotebox={"used_gb": 10, "measured": {"L0001": 5}}))
        self.assertIn("claude lane cap 1 reached", o["waiting"]["L0002"])
        cx = [lease(i, f"x{i}", codex=1, mem=2) for i in (1, 2, 3)]
        self.assertEqual(granted_ids(schedule(inp(cx))), ["L0001", "L0002"])


class Misc(unittest.TestCase):
    def test_unreachable_remotebox_grants_nothing_but_localbox_works(self):
        o = schedule(inp([lease(1), lease(2, machine="localbox", mem=1)], remotebox={"reachable": False, "unreach_note": "sync failing for 4m"}))
        self.assertEqual(granted_ids(o), ["L0002"])
        self.assertIn("remotebox unreachable (sync failing for 4m)", o["waiting"]["L0001"])

    def test_disk_gate(self):
        o = schedule(inp([lease(1)], remotebox={"disks": {"C:": 12.0, "D:": 100}}))
        self.assertIn("disk C:: 12.0 GB free < gate 18 GB", o["waiting"]["L0001"])

    def test_learned_peak_p90_times_1_1_after_three_samples(self):
        sc = cfg()["sched"]
        self.assertIsNone(learned_peak([5, 6], sc))
        self.assertEqual(learned_peak([10] * 3, sc), 11.0)
        s = list(range(1, 11))              # p90 nearest rank = 9
        self.assertEqual(learned_peak(s, sc), 9.9)
        self.assertEqual(learned_peak([100] + [1] * 10, sc), 1.1)     # only the last 10 count

    def test_ledger_reports_cap_reserved_unmanaged_free(self):
        a = lease(1, state="running", mem=10, started_ago=1)
        o = schedule(inp([a], remotebox={"used_gb": 15.0, "measured": {"L0001": 9.0}}))
        led = o["ledger"]["remotebox"]
        self.assertEqual((led["reserved"], led["unmanaged"], led["free"]), (10.0, 6.0, 28.8))


if __name__ == "__main__":
    unittest.main()
