#!/usr/bin/env python3
"""Scenario tests for watchdog.py using throwaway bridge homes."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHDOG = os.path.join(HERE, "watchdog.py")
OWNER = "owner@im.wechat"


def make_bridge(root, saved_age_days=1.0, cursor_age_secs=10,
                error_lines=0, expired=False, heartbeat_age_secs=None):
    state = os.path.join(root, "state")
    os.makedirs(state)
    os.makedirs(os.path.join(root, "logs"))
    os.makedirs(os.path.join(root, "outbox"))
    now = time.time()
    session = {"bot_token": "x", "ilink_bot_id": "b@im.bot",
               "ilink_user_id": OWNER, "saved_at": now - saved_age_days * 86400}
    with open(os.path.join(state, "session.json"), "w") as f:
        json.dump(session, f)
    cursor = os.path.join(state, "cursor.txt")
    with open(cursor, "w") as f:
        f.write("buf")
    os.utime(cursor, (now - cursor_age_secs, now - cursor_age_secs))
    if heartbeat_age_secs is not None:
        heartbeat = os.path.join(state, "last_poll.txt")
        with open(heartbeat, "w") as f:
            f.write(str(now - heartbeat_age_secs))
        os.utime(heartbeat, (now - heartbeat_age_secs,
                             now - heartbeat_age_secs))
    with open(os.path.join(root, "logs", "daemon.log"), "w") as f:
        for _ in range(error_lines):
            f.write("poll error: Remote end closed connection\n")
    if expired:
        open(os.path.join(state, "session_expired"), "w").close()
    return root


def run_watchdog(root, state_file):
    env = dict(os.environ, WATCHDOG_BRIDGE_HOME=root,
               WATCHDOG_STATE_FILE=state_file)
    out = subprocess.run([sys.executable, WATCHDOG],
                         capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def outbox_files(root):
    return sorted(os.listdir(os.path.join(root, "outbox")))


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "bridge")
        self.state_file = os.path.join(self.tmp, "watchdog-state.json")

    def test_healthy_no_alert(self):
        make_bridge(self.root)
        v1 = run_watchdog(self.root, self.state_file)  # baseline run
        v2 = run_watchdog(self.root, self.state_file)
        self.assertEqual(v2["facts"]["alerts"], [])
        self.assertEqual(v2["sent"], [])
        self.assertEqual(outbox_files(self.root), [])
        self.assertGreater(v2["facts"]["remaining_days"], 28)

    def test_stuck_alerts_once_then_cooldown(self):
        make_bridge(self.root, cursor_age_secs=3600)
        v1 = run_watchdog(self.root, self.state_file)
        self.assertEqual([s["kind"] for s in v1["sent"]], ["stuck"])
        files = outbox_files(self.root)
        self.assertEqual(len(files), 1)
        payload = json.load(open(os.path.join(self.root, "outbox", files[0])))
        self.assertEqual(payload["to_user_id"], OWNER)
        self.assertIn("恢复步骤", payload["text"])
        v2 = run_watchdog(self.root, self.state_file)
        self.assertEqual(v2["sent"], [])
        self.assertEqual(v2["suppressed_cooldown"], ["stuck"])
        self.assertEqual(len(outbox_files(self.root)), 1)

    def test_stale_cursor_with_live_polling_is_not_stuck(self):
        # Gateway keeps closing long-polls, so no poll succeeded for
        # half an hour — but the loop is alive and trying. No stuck alert.
        make_bridge(self.root, cursor_age_secs=1800,
                    heartbeat_age_secs=10)
        v = run_watchdog(self.root, self.state_file)
        self.assertEqual(v["facts"]["alerts"], [])
        self.assertEqual(v["sent"], [])
        self.assertEqual(outbox_files(self.root), [])

    def test_stuck_after_hour_without_successful_poll(self):
        # Same live loop, but nothing succeeded for over an hour:
        # messages really are delayed now, so alert.
        make_bridge(self.root, cursor_age_secs=3700,
                    heartbeat_age_secs=10)
        v = run_watchdog(self.root, self.state_file)
        self.assertEqual([s["kind"] for s in v["sent"]], ["stuck"])

    def test_stuck_when_poll_loop_stops_attempting(self):
        # Cursor is fresh, but the loop has not attempted a poll in an
        # hour: the bridge is not polling at all.
        make_bridge(self.root, cursor_age_secs=10,
                    heartbeat_age_secs=3600)
        v = run_watchdog(self.root, self.state_file)
        self.assertEqual([s["kind"] for s in v["sent"]], ["stuck"])

    def test_expiry_soon_stage1(self):
        make_bridge(self.root, saved_age_days=26.0)
        v = run_watchdog(self.root, self.state_file)
        kinds = [s["kind"] for s in v["sent"]]
        self.assertEqual(kinds, ["expiry_soon:stage1"])
        self.assertEqual(len(outbox_files(self.root)), 1)

    def test_expired_goes_to_main_chat_only(self):
        make_bridge(self.root, expired=True)
        v = run_watchdog(self.root, self.state_file)
        self.assertEqual(v["sent"], [{"kind": "expired",
                                      "channel": "main_chat_only"}])
        self.assertEqual(outbox_files(self.root), [])

    def test_error_spike(self):
        make_bridge(self.root, error_lines=50)
        seed = {"last_error_total": 0, "error_history": [5, 5],
                "session_saved_at_seen": None}
        # saved_at differs per bridge; seed with the real one so the
        # session-reset logic keeps our history.
        session = json.load(open(os.path.join(self.root, "state",
                                              "session.json")))
        seed["session_saved_at_seen"] = session["saved_at"]
        with open(self.state_file, "w") as f:
            json.dump(seed, f)
        v = run_watchdog(self.root, self.state_file)
        kinds = [s["kind"] for s in v["sent"]]
        self.assertIn("errors_spike", kinds)
        self.assertEqual(v["facts"]["errors_last_period"], 50)


if __name__ == "__main__":
    unittest.main(verbosity=2)
