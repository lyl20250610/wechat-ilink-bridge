#!/usr/bin/env python3
"""WeChat bridge health watchdog.

Runs every 15 minutes (scheduled externally). Deterministic checks only - it never reads message content,
contacts, or anything beyond the bridge's own operational state:

- session file: only the `saved_at` timestamp and the owner's id (for
  addressing alerts) are read; the token is never touched or printed.
- session_expired flag file (written by the bridge when the gateway says
  the login has expired).
- cursor file mtime: every successful long-poll response refreshes it, so
  a stale cursor means the bridge has stopped receiving.
- daemon log: count of error lines. The log has no timestamps, so this
  watchdog records the total on every run and uses the delta between
  runs as "errors in the last period", keeping a short history for trend.
- whether the daemon process is alive.

Alert rules (verified by test_watchdog.py):
- expired:      expired flag present, or no session at all -> WeChat
                delivery is impossible; the verdict tells the caller to
                surface it in the main chat instead.
- stuck:        daemon process missing, or the poll loop has not
                attempted a poll in > 20 min, or no poll has succeeded
                in > 60 min despite attempts. A stale cursor alone
                while the loop is alive and trying does NOT count: the
                gateway routinely closes long-polls without responding,
                and that is not a dead bridge.
- errors_spike: errors in the last period >= 40 AND >= 2x the average of
                the previous periods (needs >= 2 prior samples; with no
                history the absolute bar is >= 100) -> WeChat alert.
- expiry_soon:  session remaining <= 5 days (stage 1) or <= 2 days
                (stage 2), once per stage per session -> WeChat alert.

Same-kind alerts repeat at most every 6 hours while the condition
persists (follow-up wording). When a condition clears, its alert state
resets so a later recurrence alerts again. A new session (saved_at
change, i.e. the user rescanned) resets all expiry state.

Output: one JSON verdict on stdout. By default it also writes alert JSON
into the bridge outbox and updates its state file. --dry-run evaluates
without writing outbox or state.
"""

import json
import os
import subprocess
import sys
import time

BRIDGE_HOME = os.environ.get(
    "WATCHDOG_BRIDGE_HOME",
    os.path.expanduser("~/workspace/wechat-ilink-bridge"))
STATE_FILE = os.environ.get(
    "WATCHDOG_STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "watchdog-state.json"))

SESSION_LIFETIME_DAYS = 30.0
CURSOR_STALE_SECS = 20 * 60
# While the poll loop is alive and attempting, a stale cursor only means
# the gateway keeps closing long-polls without a response; that alone is
# not "stuck". Only a full hour with no successful poll counts.
CURSOR_STALE_WITH_HEARTBEAT_SECS = 60 * 60
HEARTBEAT_STALE_SECS = 20 * 60
ERROR_SPIKE_ABS = 40
ERROR_SPIKE_NO_HISTORY_ABS = 100
ERROR_SPIKE_RATIO = 2.0
ALERT_COOLDOWN_SECS = 6 * 3600
EXPIRY_STAGES = [(5.0, "stage1"), (2.0, "stage2")]

RECOVERY_STEPS = (
    "恢复步骤：\n"
    "1. 在 Muse 主聊天里对我说「重新生成微信二维码」；\n"
    "2. 我会发你一张新的二维码，用微信扫一扫确认（可能还会让你确认一个数字）；\n"
    "3. 扫好后在微信里先给我发一条消息，每天 8:00 的外刊和 23:00 的国际新闻推送就会恢复。"
)


def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _count_errors(log_path):
    try:
        n = 0
        with open(log_path, errors="replace") as f:
            for line in f:
                if "error" in line or "failed" in line:
                    n += 1
        return n
    except OSError:
        return 0


def _daemon_alive():
    try:
        out = subprocess.run(
            ["pgrep", "-f", r"^python3 .*ilink\.py daemon"],
            capture_output=True, text=True, timeout=10)
        return bool(out.stdout.strip())
    except Exception:
        return None  # unknown; don't alert on this alone


def evaluate(now, bridge_home, prev_state):
    """Decision step. Returns a facts dict including the alerts list."""
    state_dir = os.path.join(bridge_home, "state")
    session = _load_json(os.path.join(state_dir, "session.json")) or {}
    saved_at = session.get("saved_at")
    owner = session.get("ilink_user_id")
    expired = os.path.exists(os.path.join(state_dir, "session_expired"))

    cursor_path = os.path.join(state_dir, "cursor.txt")
    try:
        cursor_age = now - os.path.getmtime(cursor_path)
    except OSError:
        cursor_age = None

    # Touched by ilink.py on every poll attempt. Lets the watchdog tell
    # "the loop is alive and trying, the gateway just keeps dropping
    # long-polls" apart from "nothing is polling at all". Absent on
    # daemons from before the heartbeat was added: fall back to the
    # cursor-only rule in that case.
    heartbeat_path = os.path.join(state_dir, "last_poll.txt")
    try:
        heartbeat_age = now - os.path.getmtime(heartbeat_path)
    except OSError:
        heartbeat_age = None

    total_errors = _count_errors(
        os.path.join(bridge_home, "logs", "daemon.log"))
    prev_total = prev_state.get("last_error_total")
    if prev_total is None or total_errors < prev_total:
        errors_delta = None  # first run or log rotated: no baseline yet
    else:
        errors_delta = total_errors - prev_total
    history = list(prev_state.get("error_history") or [])
    if errors_delta is not None:
        history = (history + [errors_delta])[-6:]

    remaining_days = None
    if saved_at:
        remaining_days = SESSION_LIFETIME_DAYS - (now - saved_at) / 86400.0

    facts = {
        "logged_in": bool(session),
        "owner": owner,
        "session_saved_at": saved_at,
        "remaining_days": (round(remaining_days, 2)
                           if remaining_days is not None else None),
        "expired_flag": expired,
        "cursor_age_secs": (round(cursor_age) if cursor_age is not None
                            else None),
        "last_poll_age_secs": (round(heartbeat_age)
                               if heartbeat_age is not None else None),
        "daemon_alive": _daemon_alive(),
        "errors_total": total_errors,
        "errors_last_period": errors_delta,
        "error_history": history,
    }

    alerts = []
    if expired or not session:
        alerts = ["expired"]
    else:
        if facts["daemon_alive"] is False:
            alerts.append("stuck")
        elif heartbeat_age is None:
            # No heartbeat file (old daemon): cursor-only rule as before.
            if cursor_age is None or cursor_age > CURSOR_STALE_SECS:
                alerts.append("stuck")
        else:
            if heartbeat_age > HEARTBEAT_STALE_SECS:
                # The poll loop itself stopped attempting.
                alerts.append("stuck")
            elif cursor_age is not None \
                    and cursor_age > CURSOR_STALE_WITH_HEARTBEAT_SECS:
                # Alive and trying, but no successful poll in an hour:
                # messages really are delayed now.
                alerts.append("stuck")
        if errors_delta is not None:
            prior = prev_state.get("error_history") or []
            if len(prior) >= 2:
                avg = sum(prior) / len(prior)
                if errors_delta >= ERROR_SPIKE_ABS \
                        and errors_delta >= ERROR_SPIKE_RATIO * max(avg, 1):
                    alerts.append("errors_spike")
            elif errors_delta >= ERROR_SPIKE_NO_HISTORY_ABS:
                alerts.append("errors_spike")
        if remaining_days is not None:
            for limit, stage in EXPIRY_STAGES:
                if remaining_days <= limit:
                    alerts.append("expiry_soon:" + stage)
                    break
    facts["alerts"] = alerts
    return facts


def compose_alert(kind, facts, followup=False):
    head = "【微信桥健康提醒】"
    if kind == "errors_spike":
        hist = facts["error_history"][:-1]
        avg = round(sum(hist) / len(hist)) if hist else 0
        body = (f"这段时间微信桥的连接报错明显增多（最近一个检查周期内 "
                f"{facts['errors_last_period']} 次，平时约 {avg} 次）。"
                "消息收发可能变慢或偶尔中断，我会继续盯着。")
    elif kind == "stuck":
        body = ("微信桥已经有一阵没有成功收到服务器响应了，"
                "你发到微信的消息我可能暂时收不到，每日推送也可能延迟。")
    elif kind.startswith("expiry_soon"):
        body = (f"微信登录大约还剩 {facts['remaining_days']:.1f} 天到期。"
                "到期后每天 8:00 的外刊和 23:00 的国际新闻推送会中断，"
                "建议提前重新扫码续上。")
    elif kind == "expired":
        body = ("微信登录已经过期，每日推送已经中断。微信通道本身发不出这条提醒，"
                "所以我改在主聊天里告诉你。")
    else:
        body = "微信桥状态异常。"
    if followup:
        body += "\n（这是同一问题的跟进提醒：情况还在持续。）"
    return f"{head}\n{body}\n{RECOVERY_STEPS}"


def main(argv):
    dry_run = "--dry-run" in argv
    now = time.time()
    prev_state = _load_json(STATE_FILE) or {}

    session = _load_json(os.path.join(BRIDGE_HOME, "state",
                                      "session.json")) or {}
    # A new session (rescan) resets all alert state, but keeps the error
    # baseline/history so trend detection survives the rescan.
    if session.get("saved_at") != prev_state.get("session_saved_at_seen"):
        prev_state = {"last_error_total": prev_state.get("last_error_total"),
                      "error_history": prev_state.get("error_history") or []}

    facts = evaluate(now, BRIDGE_HOME, prev_state)
    sent = []
    suppressed = []
    new_state = dict(prev_state)
    new_state.update({
        "session_saved_at_seen": session.get("saved_at"),
        "last_error_total": facts["errors_total"],
        "error_history": facts["error_history"],
        "last_run_at": now,
    })
    alert_state = dict(prev_state.get("alert_state") or {})

    active_kinds = set()
    for kind in facts["alerts"]:
        active_kinds.add(kind.split(":")[0])
        last = alert_state.get(kind, {}).get("last_sent_at", 0)
        followup = last > 0
        if now - last < ALERT_COOLDOWN_SECS:
            suppressed.append(kind)
            continue
        if kind == "expired":
            # Cannot be delivered over WeChat; caller surfaces it in chat.
            alert_state[kind] = {"last_sent_at": now}
            sent.append({"kind": kind, "channel": "main_chat_only"})
            continue
        text = compose_alert(kind, facts, followup=followup)
        if not dry_run:
            out = {"to_user_id": facts["owner"], "text": text}
            name = f"watchdog-{kind.split(':')[0]}-{int(now)}.json"
            outbox = os.path.join(BRIDGE_HOME, "outbox")
            os.makedirs(outbox, exist_ok=True)
            tmp = os.path.join(outbox, name + ".tmp")
            with open(tmp, "w") as f:
                json.dump(out, f, ensure_ascii=False)
            os.replace(tmp, os.path.join(outbox, name))
        alert_state[kind] = {"last_sent_at": now}
        sent.append({"kind": kind, "channel": "wechat",
                     "text_preview": text[:60]})
    # Reset state for conditions that cleared.
    for kind in list(alert_state):
        if kind.split(":")[0] not in active_kinds:
            del alert_state[kind]
    new_state["alert_state"] = alert_state

    if not dry_run:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(new_state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)

    verdict = {"facts": facts, "sent": sent,
               "suppressed_cooldown": suppressed, "dry_run": dry_run}
    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
