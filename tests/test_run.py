import os
import sys
import unittest
from unittest.mock import patch

from bouncer import run
from bouncer.commands import attribution, owner_default
from bouncer.platform.generic import GenericBackend


class Foreground(unittest.TestCase):
    def test_generic_backend_uses_declared_env_and_returns_child_exit(self):
        lid = "L0031"
        argv = [sys.executable, "-c", f"import os,sys; sys.exit(7 if os.environ.get('BOUNCER_LEASE_ID') == '{lid}' else 8)"]
        lease = dict(id=lid, state="running", res={"cpu": 2})
        calls = []

        def post(action, body, **_):
            calls.append((action, body))
            return {"lease": lease} if action in ("submit", "started", "finish") else {"ctl": None, "cpu_alloc": 2}

        with patch.object(run.client, "post", side_effect=post), patch.object(run.client, "get",
                return_value={"state": "granted", "cpu_alloc": 2}), patch.object(run.config, "load", side_effect=run.config.ConfigError):
            self.assertEqual(run.run({"name": "simple"}, argv, hb_interval=0.01, poll_interval=0.01, backend=GenericBackend()), 7)
        start = next(body for action, body in calls if action == "started")
        self.assertIn("pid", start["ref"])
        self.assertEqual(calls[-1][0], "finish")
        self.assertEqual(calls[-1][1]["exit_code"], 7)

    def test_environment_respects_explicit_parallelism_and_assigns_gpu(self):
        env = run.build_env({"cpu": 4, "gpu": "any"}, "L0030", {"MAKEFLAGS": "-j9"}, cpu_override=2,
                            gpu_assigned="accelerator", gpu_index=3)
        self.assertEqual(env, {"MAKEFLAGS": "-j9", "BOUNCER_LEASE_ID": "L0030", "CARGO_BUILD_JOBS": "2",
                               "CMAKE_BUILD_PARALLEL_LEVEL": "2", "NINJAFLAGS": "-j2", "CUDA_VISIBLE_DEVICES": "3"})

    def test_kind_inference(self):
        cases = [
            (["cargo", "+nightly", "check"], "build-light"), (["cargo", "nextest", "run"], "test"),
            (["env", "FLAG=1", "nice", "-n", "5", "cargo", "build"], "build"),
            (["sh", "-lc", "python -m unittest"], "test"),
            (["python3", "script.py"], "python"), (["ffmpeg.exe"], "ffmpeg"), (["blender", "-b"], "render-gpu"),
            (["unknown"], "script"),
        ]
        for argv, kind in cases:
            with self.subTest(argv=argv):
                self.assertEqual(run.infer_kind(argv), kind)

    def test_owner_attribution(self):
        cwd = os.path.join("jobs", "checkout")
        self.assertEqual(owner_default({}, cwd), "checkout")
        self.assertEqual(attribution({"T3CODE_THREAD_ID": "thread", "T3CODE_CLI_PATH": "t3-test"}, cwd),
                         {"owner": "checkout@t3:thread", "actor": "cli", "t3_thread": "thread", "t3_cli": "t3-test"})
        self.assertEqual(owner_default({"BOUNCER_OWNER": "override", "T3CODE_THREAD_ID": "thread"}, cwd), "override")

    def test_runner_retries_the_same_lease(self):
        lease = dict(id="L0031", state="granted", res={}, retry_count=0)
        retry = dict(lease, state="queued", retry_count=1, reason="retry 1 after exit 6")
        with patch.object(run.client, "post", return_value={"lease": lease}) as post, patch.object(run, "_wait_to_spawn",
                return_value={"state": "granted"}), patch.object(run, "_run_granted",
                side_effect=[(6, 1, True), (0, 1, True)]) as execute, patch.object(run, "_terminal_report",
                side_effect=[retry, dict(retry, state="done")]) as finish, patch.object(run, "_say"):
            self.assertEqual(run.run({}, ["test-job"], backend=GenericBackend()), 0)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual([call.args for call in finish.call_args_list], [("L0031", 6, 1, 0), ("L0031", 0, 1, 1)])

    def test_runner_sends_immutable_ref_snapshot_across_suspend(self):
        class MutatingJob:
            def __init__(self):
                self.ref = {"kind": "winjob", "name": "Local\\bouncer-L0099", "pid": 77, "start": 123}
                self.polls = 0

            def poll(self):
                self.polls += 1
                return 0 if self.polls >= 4 else None

            def memory_gb(self):
                return 0.1, 0.1

            def suspend(self):
                self.ref["extra_mutated"] = True

            def resume(self):
                self.ref.pop("extra_mutated", None)

            def set_cpu(self, _cores):
                return False

            def alive(self):
                return False

            def stop(self, grace_s=10.0):
                pass

        class FakeBackend:
            def spawn(self, _spec):
                return MutatingJob()

        lease = dict(id="L0099", state="running", res={"cpu": 1})
        seen_refs = []
        hb_calls = [0]

        def post(action, body, **_):
            if action == "started":
                seen_refs.append(dict(body["ref"]))
                return {"lease": lease}
            if action == "heartbeat":
                seen_refs.append(dict(body["ref"]))
                hb_calls[0] += 1
                if hb_calls[0] == 1:
                    return {"ctl": {"op": "suspend", "seq": 1}, "cpu_alloc": 1}
                return {"ctl": None, "cpu_alloc": 1}
            return {"lease": lease}

        with patch.object(run.client, "post", side_effect=post), patch.object(run.client, "get",
                return_value={"state": "granted", "cpu_alloc": 1}), patch.object(run.config, "load", side_effect=run.config.ConfigError):
            self.assertEqual(run.run({"name": "mut"}, ["cmd"], hb_interval=0.0, poll_interval=0.01, backend=FakeBackend()), 0)
        self.assertGreaterEqual(len(seen_refs), 2)
        for r in seen_refs:
            self.assertNotIn("extra_mutated", r)
