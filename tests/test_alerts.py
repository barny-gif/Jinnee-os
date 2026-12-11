"""Alerts, quiet hours, reminders, the heartbeat, and the bridge's own commands. Run: python -m unittest discover tests
The clock is passed in, so nothing here waits. The bridge parts run core/jinnee.py in a copy of the repo with stand-in
`telegram` modules and a stand-in `claude` on PATH: no network, no real token, no real agent."""
import datetime as dt, json, os, pathlib, sys, tempfile, unittest
from unittest import mock

import test_env as base

REPO = pathlib.Path(__file__).resolve().parent.parent
os.environ["JINNEE_LANG"] = "en"  # the owner's texts are checked in English here, whatever this machine is set to (test_texts checks hu)
sys.path.insert(0, str(REPO / "core"))
import alerts, approvals, autonomy, heartbeat, notices

HOUR, DAY = 3600, 86400


def at(day, hour, minute=0):
    """A local time on a fixed week, as epoch seconds on this machine's clock (JINNEE_TZ is unset in these tests)."""
    return dt.datetime(2026, 3, day, hour, minute).timestamp()


class Watching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brain = pathlib.Path(self.tmp.name) / "brain"
        self.brain.mkdir()
        patch = mock.patch.dict(os.environ, {"PACKS": "general,ecom"})
        patch.start(); self.addCleanup(patch.stop)
        for k in ("QUIET_HOURS", "REMIND_AFTER_DAYS", "STUCK_AFTER_HOURS", "UNDO_SECONDS", "JINNEE_TZ"): os.environ.pop(k, None)
        self.watch = alerts.Watch(self.brain)
        self.book = self.watch.book

    def add(self, created, title="Reply to Anna", text="Dear Anna, thank you."):
        with mock.patch("time.time", return_value=created):
            return self.book.add("office", "send_customer_email", title, text=text)[0]["id"]

    def decide(self, item_id, when, decision="ok", note=""):
        with mock.patch("time.time", return_value=when):
            self.book.decide(item_id, decision, note)

    def check(self, now, watch=None):
        """One round of what the bridge does every minute: ask, 'send', remember."""
        watch = watch or self.watch
        plan = watch.due(now)
        watch.done(plan)
        return plan["messages"]


class QuietHours(unittest.TestCase):
    def setUp(self):  # at() is this machine's clock: a JINNEE_TZ set on the machine (the container has one) would shift every hour
        p = mock.patch.dict(os.environ); p.start(); self.addCleanup(p.stop); os.environ.pop("JINNEE_TZ", None)
    def test_default_window_wraps_midnight(self):
        for hour, minute, expected in ((20, 59, False), (21, 0, True), (23, 30, True), (0, 0, True), (6, 59, True), (7, 0, False), (12, 0, False)):
            self.assertEqual(alerts.quiet(at(3, hour, minute), "21:00-07:00"), expected, (hour, minute))

    def test_daytime_window_and_off(self):
        self.assertTrue(alerts.quiet(at(3, 13), "12:00-14:00"))
        self.assertFalse(alerts.quiet(at(3, 14), "12:00-14:00"))
        for off in ("", "off", "OFF", "none", "08:00-08:00"):
            self.assertFalse(alerts.quiet(at(3, 23), off), off)

    def test_nonsense_means_the_default(self):
        for spec in ("evening", "25:00-07:00", "21-7", "21:00"):
            self.assertTrue(alerts.quiet(at(3, 23), spec), spec)
            self.assertFalse(alerts.quiet(at(3, 12), spec), spec)

    def test_from_the_environment(self):
        with mock.patch.dict(os.environ, {"QUIET_HOURS": "13:00-15:00"}):
            self.assertTrue(alerts.quiet(at(3, 14)))
            self.assertFalse(alerts.quiet(at(3, 23)))
        with mock.patch.dict(os.environ):
            os.environ.pop("QUIET_HOURS", None)
            self.assertTrue(alerts.quiet(at(3, 23)))

    def test_time_zone(self):
        noon_utc = dt.datetime(2026, 3, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        try:
            import zoneinfo; zoneinfo.ZoneInfo("Asia/Tokyo")
        except Exception: self.skipTest("no time zone data on this machine")
        with mock.patch.dict(os.environ, {"JINNEE_TZ": "Asia/Tokyo"}):  # 21:00 there
            self.assertTrue(alerts.quiet(noon_utc, "21:00-07:00"))
        with mock.patch.dict(os.environ, {"JINNEE_TZ": "America/New_York"}):  # 07:00 there
            self.assertFalse(alerts.quiet(noon_utc, "21:00-07:00"))
        with mock.patch.dict(os.environ, {"JINNEE_TZ": "Not/AZone"}):
            self.assertIsNone(alerts.zone())  # falls back to the machine's clock, with a line in the log


class NewItems(Watching):
    def test_told_once_per_item(self):
        a = self.add(at(3, 10))
        first = self.check(at(3, 10, 1))
        self.assertEqual(len(first), 1)
        self.assertIn(f"[{a}] Reply to Anna (office, Send an email to a customer)", first[0])
        self.assertIn(f"/ok {a}", first[0])
        for minute in range(2, 30):
            self.assertEqual(self.check(at(3, 10, minute)), [])
        b = self.add(at(3, 11), "Second")
        again = self.check(at(3, 11, 1))
        self.assertEqual(len(again), 1)
        self.assertIn(b, again[0]); self.assertNotIn(a, again[0])

    def test_several_new_items_are_one_message(self):
        ids = [self.add(at(3, 10), f"Item {n}") for n in range(4)]
        messages = self.check(at(3, 10, 1))
        self.assertEqual(len(messages), 1)
        for i in ids: self.assertIn(f"[{i}]", messages[0])

    def test_an_item_that_cannot_go_out_says_so(self):
        self.add(at(3, 10), text="DRAFT")
        self.assertIn("not sendable as it is: the text starts with a draft marker", self.check(at(3, 10, 1))[0])

    def test_held_through_quiet_hours_then_sent_once(self):
        a = self.add(at(3, 22))
        for hour in (22, 23):
            self.assertEqual(self.check(at(3, hour, 30)), [])
        self.assertEqual(self.check(at(4, 6, 59)), [])
        morning = self.check(at(4, 7, 0))
        self.assertEqual(len(morning), 1); self.assertIn(a, morning[0])
        self.assertEqual(self.check(at(4, 7, 1)), [])

    def test_decided_before_anyone_was_told_means_no_message(self):
        a = self.add(at(3, 22))
        self.decide(a, at(3, 22, 5))  # the owner saw it on the dashboard
        self.book.consume(a); self.book.result(a, "sent")
        self.assertEqual(self.check(at(4, 7, 0)), [])

    def test_restart_does_not_repeat(self):
        self.add(at(3, 10))
        self.assertEqual(len(self.check(at(3, 10, 1))), 1)
        again = alerts.Watch(self.brain)  # a new process: only the file remembers
        self.assertEqual(self.check(at(3, 10, 2), again), [])
        self.assertIn("asked", json.loads((self.brain / "alerts_state.json").read_text()))

    def test_a_message_that_was_not_sent_is_tried_again(self):
        self.add(at(3, 10))
        self.assertEqual(len(self.watch.due(at(3, 10, 1))["messages"]), 1)  # sending failed: done() was never called
        self.assertEqual(len(self.check(at(3, 10, 2))), 1)
        self.assertEqual(self.check(at(3, 10, 3)), [])

    def test_lost_state_file_repeats_at_most_once(self):
        self.add(at(3, 10))
        self.check(at(3, 10, 1))
        (self.brain / "alerts_state.json").write_text("{half")
        self.assertEqual(len(self.check(at(3, 10, 2))), 1)
        self.assertEqual(self.check(at(3, 10, 3)), [])


class News(Watching):
    """core/notices.py: plain news from the order chain (no decision), each told once, never in the quiet hours."""
    def test_told_once_even_if_queued_again(self):
        self.assertTrue(notices.add(self.brain, "new_order:#1001", "New order: #1001, cash on delivery, 1 234 Ft."))
        self.assertFalse(notices.add(self.brain, "new_order:#1001", "New order: #1001, cash on delivery, 1 234 Ft."))
        first = self.check(at(3, 10, 1))
        self.assertEqual(first, ["New order: #1001, cash on delivery, 1 234 Ft."])
        self.assertEqual(self.check(at(3, 10, 2)), [])
        self.assertFalse(notices.add(self.brain, "new_order:#1001", "again"))  # said already: never again
        self.assertEqual(self.check(at(3, 10, 3), alerts.Watch(self.brain)), [])  # nor after a restart

    def test_held_through_quiet_hours(self):
        notices.add(self.brain, "picked_up:#1002", "GLS picked up #1002.")
        self.assertEqual(self.check(at(3, 23)), [])
        self.assertEqual(self.check(at(4, 7, 0)), ["GLS picked up #1002."])

    def test_not_marked_sent_when_the_message_did_not_go(self):
        notices.add(self.brain, "k", "News.")
        self.watch.due(at(3, 10))  # sending failed: done() never ran
        self.assertEqual(self.check(at(3, 10, 1)), ["News."])

    def test_news_and_a_question_in_the_same_minute(self):
        a = self.add(at(3, 10))
        notices.add(self.brain, "k", "News.")
        messages = self.check(at(3, 10, 1))
        self.assertEqual(len(messages), 2); self.assertEqual(messages[0], "News."); self.assertIn(a, messages[1])

    def test_dashboard_sees_the_newest_first(self):
        for n in range(3): notices.add(self.brain, f"k{n}", f"News {n}.", now=at(3, 10, n))
        self.assertEqual([r["text"] for r in notices.recent(self.brain, 2)], ["News 2.", "News 1."])


class Reminders(Watching):
    def test_waiting_for_days(self):
        a = self.add(at(3, 10))
        self.check(at(3, 10, 1))
        self.assertEqual(self.check(at(5, 9, 59)), [])  # not two days yet
        late = self.check(at(5, 10, 0))
        self.assertEqual(len(late), 1)
        self.assertIn("Still open", late[0]); self.assertIn(f"[{a}]", late[0]); self.assertIn("waiting for you for 2 days", late[0])

    def test_at_most_one_reminder_a_day(self):
        self.add(at(3, 10), "One"); self.add(at(3, 10), "Two")
        self.check(at(3, 10, 1))
        sent = [m for hour in range(7, 21) for m in self.check(at(6, hour))]
        self.assertEqual(len(sent), 1)
        self.assertIn("One", sent[0]); self.assertIn("Two", sent[0])
        self.assertEqual(len([m for hour in range(7, 21) for m in self.check(at(7, hour))]), 1)  # and one the next day

    def test_threshold_from_the_environment(self):
        self.add(at(3, 10))
        self.check(at(3, 10, 1))
        with mock.patch.dict(os.environ, {"REMIND_AFTER_DAYS": "5"}):
            self.assertEqual(self.check(at(7, 12)), [])
            self.assertEqual(len(self.check(at(8, 10, 1))), 1)

    def test_reminder_waits_for_the_morning(self):
        self.add(at(3, 23))
        self.assertEqual(self.check(at(5, 23, 30)), [])
        morning = self.check(at(6, 7, 0))  # first told about it, and it is not also "still open" in the same breath
        self.assertEqual(len(morning), 1)
        self.assertIn("Waiting for your decision", morning[0])

    def test_nothing_open_means_silence(self):
        a = self.add(at(3, 10)); self.check(at(3, 10, 1))
        self.decide(a, at(3, 11), "drop", "no")
        self.book.consume(a)
        self.assertEqual([m for day in (5, 6, 7) for m in self.check(at(day, 12))], [])


class Stuck(Watching):
    def test_approved_and_not_carried_out(self):
        a = self.add(at(3, 8)); self.check(at(3, 8, 1))
        self.decide(a, at(3, 9))
        self.assertEqual(self.check(at(3, 14, 59)), [])
        stuck = self.check(at(3, 15, 0))
        self.assertEqual(len(stuck), 1)
        self.assertIn("Stuck", stuck[0]); self.assertIn(f"[{a}]", stuck[0]); self.assertIn("approved, not picked up yet, for 6 h", stuck[0])
        self.assertIn("/undo", stuck[0])  # says what the owner can do
        self.assertEqual(self.check(at(3, 16)), [])  # once
        self.assertEqual(self.check(at(3, 20)), [])  # and not again as a reminder on the same day
        tomorrow = self.check(at(4, 9))
        self.assertEqual(len(tomorrow), 1); self.assertIn("Still open", tomorrow[0]); self.assertIn(a, tomorrow[0])

    def test_started_and_never_reported_back(self):
        a = self.add(at(3, 8)); self.check(at(3, 8, 1))
        self.decide(a, at(3, 9))
        with mock.patch("time.time", return_value=at(3, 9, 5)):
            self.assertEqual(self.book.consume(a).word, "GO")
        self.assertEqual(self.check(at(3, 15, 0)), [])
        stuck = self.check(at(3, 15, 5))
        self.assertEqual(len(stuck), 1); self.assertIn("being carried out, for 6 h", stuck[0])
        self.book.result(a, "sent")
        self.assertEqual(self.check(at(4, 9)), [])

    def test_approved_but_not_sendable_is_stuck_with_its_reason(self):
        a = self.add(at(3, 8), text=""); self.check(at(3, 8, 1))
        self.decide(a, at(3, 9))
        self.assertIn("approved, but not sendable: the text is empty", self.check(at(3, 15))[0])

    def test_threshold_from_the_environment_and_quiet_hours(self):
        a = self.add(at(3, 8)); self.check(at(3, 8, 1))
        self.decide(a, at(3, 18))
        with mock.patch.dict(os.environ, {"STUCK_AFTER_HOURS": "4"}):
            self.assertEqual(self.check(at(3, 21, 59)), [])
            self.assertEqual(self.check(at(3, 22, 0)), [])  # due, but it is night
            self.assertEqual(len(self.check(at(4, 7, 0))), 1)


class HandOver(Watching):
    def test_a_decision_goes_to_the_lead_once_after_the_undo_pause(self):
        a = self.add(at(3, 10)); self.check(at(3, 10, 1))
        self.decide(a, at(3, 11, 0))
        self.assertEqual(self.watch.due(at(3, 11, 1))["hand_over"], [])  # the owner can still undo
        plan = self.watch.due(at(3, 11, 2))
        self.assertEqual([i["id"] for i in plan["hand_over"]], [a])
        self.watch.done(plan)
        self.assertEqual(self.watch.due(at(3, 11, 3))["hand_over"], [])
        self.assertEqual(alerts.Watch(self.brain).due(at(3, 11, 4))["hand_over"], [])  # nor after a restart
        text = alerts.hand_over_message(self.book, plan["hand_over"])
        self.assertIn(f"[{a}]", text); self.assertIn("consume", text)

    def test_undone_in_time_means_nothing_is_handed_over(self):
        a = self.add(at(3, 10)); self.check(at(3, 10, 1))
        self.decide(a, at(3, 11, 0))
        self.book.undo(a)
        self.assertEqual(self.watch.due(at(3, 11, 5))["hand_over"], [])
        self.decide(a, at(3, 12, 0), "edit", "shorter")  # decided afresh: handed over as a new decision
        self.assertEqual(self.watch.due(at(3, 12, 1))["hand_over"], [])

    def test_decisions_are_handed_over_at_night_too(self):
        a = self.add(at(3, 10)); self.check(at(3, 10, 1))
        self.decide(a, at(3, 22, 0))
        plan = self.watch.due(at(3, 22, 3))
        self.assertEqual(([i["id"] for i in plan["hand_over"]], plan["messages"]), ([a], []))


class Other(Watching):
    def test_changed_levels_are_reported_once(self):
        cfg = autonomy.Config(self.brain)
        cfg.write(cfg.defaults())
        self.assertEqual(self.check(at(3, 10)), [])  # the first look is the baseline
        table = cfg.read()[0]; table["send_customer_email"].update(level=2); table["spend_money"].update(locked=False, level=1)
        cfg.write(table)
        changed = self.check(at(3, 10, 1))
        self.assertEqual(len(changed), 1)
        self.assertIn("send_customer_email: approval required, locked at max 2 → act, report afterwards, locked at max 2", changed[0])
        self.assertIn("spend_money: forbidden, locked at max 0 → approval required, not locked", changed[0])
        self.assertEqual(self.check(at(3, 10, 2)), [])

    def test_unreadable_files_are_reported_once(self):
        (self.brain / "autonomy_config.json").write_text("{")
        first = self.check(at(3, 10))
        self.assertEqual(len(first), 1); self.assertIn("autonomy_config.json", first[0])
        self.assertEqual(self.check(at(3, 10, 1)), [])
        (self.brain / "approvals.json").write_text("[{")
        self.assertIn("approvals.json", self.check(at(3, 10, 2))[0])
        self.book.tidy()  # the next writer sets the broken file aside
        aside = self.check(at(3, 10, 3))
        self.assertEqual(len(aside), 1); self.assertIn("set aside as approvals.json.broken-", aside[0])
        self.assertEqual(self.check(at(3, 10, 4)), [])


class Heartbeat(Watching):
    def test_only_real_trouble_is_flagged(self):
        now = at(3, 12)
        with mock.patch("time.time", return_value=now - 5 * HOUR):
            heartbeat.beat("office", "invoices checked", brain=self.brain)       # finished long ago: fine
            heartbeat.beat("ops", "order watch", "working", brain=self.brain)    # started and never finished
            heartbeat.beat("watcher", "timed out", "failed", brain=self.brain)   # failed
        with mock.patch("time.time", return_value=now - 600):
            heartbeat.beat("jinnee", "working", "working", brain=self.brain)     # still inside a normal run
        got = heartbeat.trouble(self.brain, now)
        self.assertEqual(got, ["ops: started 5 h ago and never finished", "watcher: last run failed (timed out)"])
        heartbeat.beat("watcher", "weekly round done", brain=self.brain)
        self.assertEqual(heartbeat.trouble(self.brain, now), ["ops: started 5 h ago and never finished"])

    def test_an_agent_that_never_checked_in_is_not_flagged(self):
        self.assertEqual(heartbeat.trouble(self.brain), [])  # the old check flagged every agent of every pack here
        heartbeat.beat("jinnee", "replied", brain=self.brain)
        self.assertEqual(heartbeat.trouble(self.brain, at(9, 12)), [])  # nor one that is idle for days

    def test_broken_file_and_old_entries(self):
        (self.brain / "heartbeat.json").write_text("{half")
        self.assertEqual(heartbeat.trouble(self.brain), [])
        (self.brain / "heartbeat.json").write_text(json.dumps({"office": {"ts": 1, "note": "from before states existed"}, "x": 5}))
        self.assertEqual(heartbeat.trouble(self.brain), [])
        heartbeat.beat("office", "ok", brain=self.brain)
        self.assertEqual(sorted(json.loads((self.brain / "heartbeat.json").read_text())), ["office"])


TOKEN = "TELEGRAM_BOT_TOKEN=123456:TEST-not-a-real-token\nTELEGRAM_OWNER_ID=4242\nPACKS=general,ecom\nQUIET_HOURS=off\nUNDO_SECONDS=0\n"
DRIVER = """\
import asyncio, json, sys, time, types
sys.path.insert(0, "core")
import jinnee

ran, sent, tasks = [], [], []
if sys.argv[2] == "record": jinnee.run_agent = lambda message, *a, **k: (ran.append(message), "agent reply")[1]
jinnee.TIMEOUT = 2

class Message:
    def __init__(self, text): self.text, self.replies = text, []
    async def reply_text(self, text, reply_markup=None): self.replies.append(text)

class Bot:
    async def send_message(self, chat_id, text, reply_markup=None): sent.append([chat_id, text])

ctx = types.SimpleNamespace(bot=Bot(), application=types.SimpleNamespace(create_task=tasks.append))

async def step(kind, user_id, text):
    user = types.SimpleNamespace(id=user_id)
    if kind == "tick":
        await jinnee.alert_tick(ctx)
        for t in tasks: await t
        tasks.clear(); return []
    if kind in ("brief", "job"):  # the schedule says this job is due now: the same path the minute check takes at its time
        job = next(j for j in jinnee.SCHED.jobs() if j.id == (text or "jinnee.brief"))
        slot = time.time()
        jinnee.SCHED.due = lambda now=None: [(job, slot, "test slot")]
        await jinnee.schedule_tick(ctx)
        for t in tasks: await t
        tasks.clear(); return []
    if kind == "while-job":  # the owner writes while a scheduled job holds the line
        jinnee.SCHEDULING.update(busy=True, job="Milo: the owner's inbox"); jinnee.RUNNING.acquire()
        try:
            update = types.SimpleNamespace(effective_user=user, message=Message(text))
            await jinnee.on_message(update, ctx); return update.message.replies
        finally:
            jinnee.RUNNING.release(); jinnee.SCHEDULING.update(busy=False, job="")
    if kind == "edited":  # Telegram delivers an edit as an update whose .message is None
        update = types.SimpleNamespace(effective_user=user, message=None, edited_message=Message(text))
        for handler in (jinnee.on_message, jinnee.on_command, jinnee.cmd_new): await handler(update, ctx)
        return update.edited_message.replies
    update = types.SimpleNamespace(effective_user=user, message=Message(text))
    await (jinnee.on_command if text.startswith("/") else jinnee.on_message)(update, ctx)
    return update.message.replies

out = []
for kind, user_id, text in json.loads(sys.argv[1]):
    a, b = len(ran), len(sent)
    replies = asyncio.run(step(kind, user_id, text))
    out.append({"replies": replies, "ran": ran[a:], "sent": sent[b:]})
print("RESULT " + json.dumps(out))
"""
OWNER, STRANGER = 4242, 9999


class Bridge(base.RepoCopy):
    def setUp(self):
        super().setUp()
        self.brain = self.root / "brain"
        self.brain.mkdir()
        (self.root / "handoffs").mkdir()
        self.book = approvals.Book(self.brain)
        self.book.gate = autonomy.Config(self.brain, ["general", "ecom"])

    def add(self, title="Reply to Anna", text="Dear Anna, thank you."):
        return self.book.add("office", "send_customer_email", title, text=text)[0]["id"]

    def drive(self, steps, agent="record", extra=None):
        self.dotenv(TOKEN)
        (self.root / "driver.py").write_text(DRIVER)
        r = self.run_py("driver.py", extra, json.dumps(steps), agent)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.split("RESULT ", 1)[1])

    def fake_claude(self, script):
        bin_dir = self.root / "bin"; bin_dir.mkdir(exist_ok=True)
        (bin_dir / "claude").write_text("#!/bin/sh\n" + script); (bin_dir / "claude").chmod(0o755)
        return {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def state(self, item_id):
        it = self.book.get(item_id)
        return it["state"], it["decision"], it["decided_by"]


class OwnerCommands(Bridge):
    def test_an_installed_skill_by_name_goes_to_the_agent(self):
        skills = self.root / ".claude" / "skills"
        for name in ("design-taste-frontend", "ok-skill"):
            (skills / name).mkdir(parents=True); (skills / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
        (skills / "half").mkdir()  # no SKILL.md: not a skill
        got = self.drive([["msg", OWNER, "/design_taste_frontend a sale page"], ["msg", OWNER, "/design-taste-frontend"],
                          ["msg", OWNER, "/half x"], ["msg", OWNER, "/nonsense"], ["msg", OWNER, "/ok_skill"],
                          ["msg", STRANGER, "/design_taste_frontend"]])
        self.assertEqual(got[0]["ran"], ["/design-taste-frontend a sale page"])  # the CLI starts the skill by this name
        self.assertEqual(got[1]["ran"], ["/design-taste-frontend"])
        for g in got[2:]: self.assertEqual(g["ran"], [])
        self.assertTrue(got[2]["replies"][0].startswith("Commands:"))
        self.assertEqual(got[5]["replies"], [])  # a stranger gets nothing, as with every command

    def test_runs_have_telemetry_off_and_the_design_tools_only_in_the_owners_runs(self):
        self.dotenv(TOKEN)
        (self.root / "d.py").write_text(
            'import json, sys\nsys.path.insert(0, "core")\nimport jinnee\n'
            'print("RESULT " + json.dumps({"env": [jinnee.command("x", unattended=u)[1].get(k) for u in (False, True)'
            ' for k in ("DO_NOT_TRACK", "IMPECCABLE_NO_TELEMETRY")], "tools": jinnee.TOOLS, "scheduled": jinnee.SCHEDULED_TOOLS}))\n')
        r = self.run_py("d.py", {"DO_NOT_TRACK": "0"})  # even when the machine says otherwise
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout.split("RESULT ", 1)[1])
        self.assertEqual(got["env"], ["1"] * 4)
        for t in ("Bash(python3 tools/design_lint.py *)", "Bash(python3 tools/visual_check.py *)",
                  "Bash(.claude/skills/impeccable/scripts/impeccable *)", "Bash(node .claude/skills/design-taste-frontend/scripts/*)"):
            self.assertIn(t, got["tools"]); self.assertNotIn(t, got["scheduled"])
        self.assertIn("Skill", got["tools"]); self.assertIn("Skill", got["scheduled"])  # a skill is instructions; its tools are gated
        self.assertFalse([t for t in got["tools"] if t in ("Bash", "Bash(*)") or t.startswith(("Bash(node *", "Bash(sh *"))])

    def test_ok_is_recorded_by_the_bridge_not_the_agent(self):
        a = self.add()
        got = self.drive([["msg", OWNER, f"/ok {a}"], ["msg", OWNER, f"/ok {a}"]])
        self.assertEqual(got[0]["ran"], [])  # no agent run: the decision is plain code
        self.assertIn("Approved: ", got[0]["replies"][0]); self.assertIn(f"/undo_{a}", got[0]["replies"][0])
        self.assertEqual(self.state(a), ("decided", "ok", "telegram"))
        self.assertIn("already approved", got[1]["replies"][0])  # a second /ok changes nothing
        self.assertEqual((self.brain / "decisions.log.md").read_text(encoding="utf-8").count(f"telegram: {a} → ok"), 1)

    def test_tappable_form_and_single_item_shortcut(self):
        a = self.add()
        got = self.drive([["msg", OWNER, f"/ok_{a}"], ["msg", OWNER, f"/undo_{a}"], ["msg", OWNER, "/ok"], ["msg", OWNER, "/undo"]])
        self.assertIn("Approved", got[0]["replies"][0]); self.assertIn("Undone", got[1]["replies"][0])
        self.assertIn("Approved", got[2]["replies"][0]); self.assertIn("Undone", got[3]["replies"][0])
        self.assertEqual(self.state(a)[0], "pending")

    def test_all_invoices_at_once_and_nothing_else(self):
        inv = [self.book.add("ledger", "issue_invoice", f"Invoice #{n}", text=f"Invoice draft for #{n}, 1 234 Ft.")[0]["id"] for n in (1001, 1002, 1003)]
        mail = self.add()
        got = self.drive([["msg", OWNER, "/pending"], ["msg", OWNER, "/ok_invoices"], ["msg", OWNER, "/ok_invoices"]])
        self.assertIn("/ok_invoices", got[0]["replies"][0])  # offered when two or more invoices wait
        self.assertEqual(got[1]["replies"][0].count("Approved"), 3)
        for i in inv: self.assertEqual(self.state(i), ("decided", "ok", "telegram"))
        self.assertEqual(self.state(mail)[0], "pending")  # a customer e-mail is never swept along
        self.assertIn("nothing", got[2]["replies"][0].lower())  # second time: nothing left to decide

    def test_several_items_need_an_id(self):
        a, b = self.add("One"), self.add("Two")
        got = self.drive([["msg", OWNER, "/ok"], ["msg", OWNER, "/ok nope"], ["msg", OWNER, "/drop too pushy"], ["msg", OWNER, "/pending"]])
        self.assertIn("Which one?", got[0]["replies"][0]); self.assertIn(f"[{a}]", got[0]["replies"][0])
        self.assertIn("no item 'nope'", got[1]["replies"][0])
        self.assertIn("Which one?", got[2]["replies"][0])
        self.assertIn(f"[{b}] Two", got[3]["replies"][0])
        self.assertEqual((self.state(a)[0], self.state(b)[0]), ("pending", "pending"))

    def test_a_mistyped_id_never_approves_something_else(self):
        a = self.add()
        got = self.drive([["msg", OWNER, "/ok zzzz"]])
        self.assertIn("no item 'zzzz'", got[0]["replies"][0])
        self.assertEqual(self.state(a)[0], "pending")

    def test_change_and_drop_take_their_words_inline_or_as_the_next_message(self):
        a, b, c = self.add("One"), self.add("Two"), self.add("Three")
        got = self.drive([["msg", OWNER, f"/change {a} address her formally"],
                          ["msg", OWNER, f"/drop_{b}"], ["msg", OWNER, "we never chase small invoices"],
                          ["msg", OWNER, f"/drop_{c}"], ["msg", OWNER, "/pending"], ["msg", OWNER, "how are sales?"]])
        self.assertEqual((self.book.get(a)["decision"], self.book.get(a)["note"]), ("edit", "address her formally"))
        self.assertIn("Why are you dropping it?", got[1]["replies"][0])
        self.assertEqual(got[2]["ran"], [])  # the next message was the reason, not a request for the agent
        self.assertEqual((self.book.get(b)["decision"], self.book.get(b)["note"]), ("drop", "we never chase small invoices"))
        self.assertIn(f"we never chase small invoices [approval {b}]", (self.brain / "lessons.md").read_text(encoding="utf-8"))
        self.assertEqual(self.state(c)[0], "pending")  # another command in between cancels the question
        self.assertEqual(got[5]["ran"], ["how are sales?"])

    def test_only_the_owner(self):
        a = self.add()
        got = self.drive([["msg", STRANGER, f"/ok {a}"], ["msg", STRANGER, "/pending"], ["msg", STRANGER, f"/drop {a} spam"]])
        self.assertEqual([s["replies"] for s in got], [[], [], []])
        self.assertEqual(self.state(a)[0], "pending")

    def test_undo_after_pick_up_is_refused(self):
        a = self.add()
        self.book.decide(a, "ok"); self.book.consume(a)
        got = self.drive([["msg", OWNER, f"/undo {a}"], ["msg", OWNER, "/unknown"]])
        self.assertIn("can no longer be undone", got[0]["replies"][0])
        self.assertIn("Commands:", got[1]["replies"][0])

    def test_edited_message_is_ignored(self):
        a = self.add()
        got = self.drive([["edited", OWNER, "hello again"], ["edited", OWNER, f"/ok {a}"], ["msg", OWNER, "hello"]])
        self.assertEqual(got[0], {"replies": [], "ran": [], "sent": []})  # and no exception
        self.assertEqual(self.state(a)[0], "pending")
        self.assertEqual(got[2]["ran"], ["hello"])


class Ticking(Bridge):
    def test_alert_then_hand_over_then_silence(self):
        a = self.add()
        got = self.drive([["tick", 0, ""], ["tick", 0, ""], ["msg", OWNER, f"/ok {a}"], ["tick", 0, ""], ["tick", 0, ""]])
        self.assertEqual(len(got[0]["sent"]), 1)
        self.assertEqual(got[0]["sent"][0][0], OWNER); self.assertIn("Waiting for your decision", got[0]["sent"][0][1])
        self.assertEqual(got[1], {"replies": [], "ran": [], "sent": []})
        self.assertEqual(len(got[3]["ran"]), 1)  # the decision reaches the lead without the owner writing again
        self.assertIn(f"[{a}]", got[3]["ran"][0]); self.assertIn("consume", got[3]["ran"][0])
        self.assertEqual(got[3]["sent"], [[OWNER, "agent reply"]])
        self.assertEqual(got[4], {"replies": [], "ran": [], "sent": []})

    def test_a_drop_is_closed_without_an_agent_run(self):
        a, b = self.add("One"), self.add("Two")
        got = self.drive([["tick", 0, ""], ["msg", OWNER, f"/drop {a} not our tone"], ["msg", OWNER, f"/change {b} shorter"], ["tick", 0, ""]])
        self.assertEqual(len(got[3]["ran"]), 1)
        self.assertNotIn(f"[{a}]", got[3]["ran"][0]); self.assertIn(f"[{b}]", got[3]["ran"][0])
        it = self.book.get(a)
        self.assertEqual((it["state"], it["outcome"]), ("consumed", "dropped"))
        self.assertEqual(self.book.get(b)["state"], "decided")  # the lead takes this one itself (the stand-in agent did nothing)

    def test_a_new_process_does_not_send_again(self):
        self.add()
        self.assertEqual(len(self.drive([["tick", 0, ""]])[0]["sent"]), 1)
        self.assertEqual(self.drive([["tick", 0, ""], ["tick", 0, ""]])[0]["sent"], [])

    def test_quiet_hours_from_dotenv(self):
        self.add()
        self.dotenv(TOKEN)
        (self.root / "driver.py").write_text(DRIVER)
        with (self.root / ".env").open("a") as f: f.write("QUIET_HOURS=00:00-23:59\n")  # the later line wins in core/env.py
        r = self.run_py("driver.py", None, json.dumps([["tick", 0, ""]]), "record")
        self.assertEqual(json.loads(r.stdout.split("RESULT ", 1)[1])[0]["sent"], [], r.stderr)

    def test_startup_schedules_the_check_and_migrates(self):
        (self.brain / "autonomy_config.json").write_text(json.dumps({"send_customer_email": 2, "spend_money": 0}))
        (self.brain / "approvals.json").write_text(json.dumps([{"id": "a1", "title": "old", "decision": "ok"}]))
        self.dotenv(TOKEN)
        r = self.run_py("core/jinnee.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("STUB_REPEAT alert_tick 60", r.stdout)
        self.assertIn("STUB_REPEAT schedule_tick 60", r.stdout)  # the morning brief is the schedule's now (core/scheduler.py)
        self.assertNotIn("STUB_DAILY", r.stdout)
        self.assertIn("Scheduled: jinnee.brief, jinnee.evening", r.stdout)
        levels = json.loads((self.brain / "autonomy_config.json").read_text())
        self.assertEqual((levels["_format"], levels["send_customer_email"]["level"], levels["spend_money"]["locked"]), (2, 2, True))
        self.assertEqual(self.book.get("a1")["state"], "consumed")


class AgentFailures(Bridge):
    def beat(self):
        return json.loads((self.brain / "heartbeat.json").read_text())["jinnee"]

    def test_a_run_that_fails_tells_the_owner_what_to_do(self):
        env = self.fake_claude('echo "Invalid API key · Please run /login" >&2\nexit 1\n')
        got = self.drive([["msg", OWNER, "hello"]], agent="real", extra=env)
        reply = got[0]["replies"][0]
        self.assertIn("could not finish", reply); self.assertIn("What you can do", reply); self.assertIn("claude login", reply)
        self.assertIn("Invalid API key", reply)
        self.assertNotIn("Traceback", reply)
        self.assertEqual((self.beat()["state"], self.beat()["note"]), ("failed", "stopped with an error (exit 1)"))
        self.assertEqual(heartbeat.trouble(self.brain), ["jinnee: last run failed (stopped with an error (exit 1))"])

    def test_a_run_that_takes_too_long(self):
        env = self.fake_claude("sleep 30\n")
        got = self.drive([["msg", OWNER, "do everything"]], agent="real", extra=env)
        self.assertIn("without finishing, so I stopped", got[0]["replies"][0])
        self.assertIn("What you can do", got[0]["replies"][0])
        self.assertEqual((self.beat()["state"], self.beat()["note"]), ("failed", "timed out after 10 minutes"))

    def test_claude_not_installed(self):
        got = self.drive([["msg", OWNER, "hello"]], agent="real", extra={"PATH": str(self.root / "nowhere")})
        self.assertIn("not installed", got[0]["replies"][0])
        self.assertEqual(self.beat()["state"], "failed")

    def test_a_failed_morning_brief_reaches_the_owner(self):
        env = self.fake_claude("exit 3\n")
        got = self.drive([["brief", 0, ""]], agent="real", extra=env)
        self.assertEqual(got[0]["sent"][0][0], OWNER)
        self.assertIn("could not finish", got[0]["sent"][0][1])

    def test_a_good_run_clears_the_failure_and_gets_the_guard_rails(self):
        env = self.fake_claude('printf "%s\\n" "$@" > args.txt\necho fine\n')
        a = self.add()
        self.book.decide(a, "ok")
        got = self.drive([["msg", OWNER, "hello"]], agent="real", extra=env)
        self.assertEqual(got[0]["replies"], ["fine"])
        self.assertEqual((self.beat()["state"], self.beat()["note"]), ("ok", "replied"))
        args = (self.root / "args.txt").read_text(encoding="utf-8")
        for needed in ("Bash(python3 core/approvals.py *)", "Bash(python3 core/autonomy.py *)", "Edit(brain/approvals.json)",
                       "Edit(brain/autonomy_config.json)", "--disallowedTools", "acceptEdits", "mcp__claude_ai_Lovable__query_database"):
            self.assertIn(needed, args)
        self.assertIn(f"DECIDED, take it now with `consume {a}`", args)  # the prompt carries what is open
        self.assertIn("spend_money: level 0 (forbidden, locked at max 0)", args)
        self.assertIn("Never write brain/approvals.json", args)
        self.assertNotIn("bypassPermissions", args)
        self.assertNotIn("{PY}", args)


if __name__ == "__main__":
    unittest.main()


class TapButtons(unittest.TestCase):
    """The approval message carries tap buttons; the tap is the same decision as typing /ok."""
    def test_due_lists_the_new_items_for_buttons(self):
        import tempfile, pathlib as pl
        brain = pl.Path(tempfile.mkdtemp())
        book = approvals.Book(brain)
        a = book.add("forge", "publish_social_post", "Post", "s", text="Finished text")[0]["id"]
        watch = alerts.Watch(brain)
        plan = watch.due(at(3, 12, 0))
        self.assertEqual(plan["ask"], [a])
        watch.done(plan)
        self.assertEqual(watch.due(at(3, 12, 1))["ask"], [])  # asked once, not again

    def test_quiet_hours_ask_nothing(self):
        import tempfile, pathlib as pl
        brain = pl.Path(tempfile.mkdtemp())
        approvals.Book(brain).add("forge", "publish_social_post", "Post", "s", text="Finished text")
        self.assertEqual(alerts.Watch(brain).due(at(3, 23, 0))["ask"], [])


class PlainOk(Bridge):
    """A bare 'ok' is the owner's decision, recorded by the bridge; it never reaches the agent."""
    def test_ok_alone_approves_the_single_waiting_item(self):
        a = self.add()
        got = self.drive([["msg", OWNER, "ok"]])
        self.assertEqual(got[0]["ran"], [])
        self.assertIn("Approved", got[0]["replies"][0])
        self.assertEqual(self.state(a), ("decided", "ok", "telegram"))

    def test_go_and_oke_work_too_and_are_undoable(self):
        a = self.add()
        got = self.drive([["msg", OWNER, "Oké!"], ["msg", OWNER, f"/undo_{a}"]])
        self.assertIn("Approved", got[0]["replies"][0]); self.assertIn("Undone", got[1]["replies"][0])
        self.assertEqual(self.state(a)[0], "pending")

    def test_several_items_are_asked_not_guessed(self):
        a, b = self.add("One"), self.add("Two")
        got = self.drive([["msg", OWNER, "ok"]])
        self.assertIn("Which one?", got[0]["replies"][0]); self.assertEqual(got[0]["ran"], [])
        self.assertEqual((self.state(a)[0], self.state(b)[0]), ("pending", "pending"))

    def test_nothing_waiting_goes_to_the_agent_as_usual(self):
        got = self.drive([["msg", OWNER, "ok"]])
        self.assertEqual(got[0]["ran"], ["ok"])

    def test_a_stranger_cannot_approve(self):
        a = self.add()
        self.drive([["msg", STRANGER, "ok"]])
        self.assertEqual(self.state(a)[0], "pending")

    def test_other_sentences_are_not_approvals(self):
        a = self.add()
        got = self.drive([["msg", OWNER, "ok, but change the greeting"]])
        self.assertEqual(got[0]["ran"], ["ok, but change the greeting"]); self.assertEqual(self.state(a)[0], "pending")


SPY = """printf "%s\\n" "$@" > args.txt
echo "UNATTENDED=$JINNEE_UNATTENDED" > env.txt
python3 connectors/gmail/ops.py send --account info --draft_id d1 --confirm yes > send.txt 2>&1
python3 connectors/order_flow.py parcel_prepare --order_id 1 --send yes > parcel.txt 2>&1
python3 core/approvals.py consume ITEM > consume.txt 2>&1
[ -n "$LEAVES" ] && mkdir -p "$(dirname "$LEAVES")" && echo "Nothing runs out within 7 days at the current speed." > "$LEAVES"
echo "$REPLY"
"""


class ScheduledRuns(Bridge):
    """The bridge runs a due job with a fake claude that tries to send, upload and take a decision: all refused."""
    def spy(self, item="none", reply="Stock is fine for the week."):
        env = self.fake_claude(SPY.replace("ITEM", item))
        env["REPLY"] = reply
        env["LEAVES"] = "handoffs/milo/2026-11-06-stock.md"  # what the stock alert promises (expects); a real run writes it
        return env

    def read(self, name):
        return (self.root / name).read_text(encoding="utf-8")

    def test_an_agent_job_runs_unattended_and_nothing_goes_out(self):
        a = self.add(); self.book.decide(a, "ok")
        got = self.drive([["job", 0, "ops.stock_alert"]], agent="real", extra=self.spy(a))
        self.assertEqual(got[0]["sent"], [[OWNER, "Milo: stock alert (scheduled):\nStock is fine for the week."]])
        args = self.read("args.txt")
        self.assertIn("--permission-mode\ndontAsk\n", args); self.assertIn("--no-session-persistence", args)
        for flag in ("--continue", "--resume", "--session-id"): self.assertNotIn(flag, args)  # not the owner's conversation
        self.assertNotIn("acceptEdits", args); self.assertFalse((self.brain / "conversation.json").exists())
        allowed = args.split("--allowedTools\n", 1)[1].split("--disallowedTools\n", 1)[0].splitlines()
        denied = args.split("--disallowedTools\n", 1)[1].split("--append-system-prompt\n", 1)[0].splitlines()
        for tool in ("Edit(brain/**)", "Edit(handoffs/**)", "Bash(python3 core/approvals.py *)", "Bash(python3 connectors/*)"):
            self.assertIn(tool, allowed)
        self.assertFalse([t for t in allowed if any(x in t for x in ("forge_git", "Lovable__send_message", "Lovable__query_database", "-m unittest"))])
        for tool in ("Bash(python3 core/approvals.py consume *)", "Bash(python3 core/autonomy.py apply *)", "Edit(brain/approvals.json)",
                     "Edit(brain/schedule_state.json)"):
            self.assertIn(tool, denied)
        self.assertIn("Scheduled run 'ops.stock_alert'", args); self.assertIn("Nothing goes out", args)
        self.assertEqual(self.read("env.txt").strip(), "UNATTENDED=1")
        self.assertIn("REFUSED", self.read("send.txt")); self.assertIn("REFUSED", self.read("parcel.txt"))
        self.assertIn("REFUSED", self.read("consume.txt")); self.assertIn("scheduled run", self.read("consume.txt"))
        self.assertEqual(self.state(a)[0], "decided")  # still waiting for the bridge's own hand-over
        self.assertEqual(json.loads((self.brain / "heartbeat.json").read_text())["ops"]["state"], "ok")
        self.assertEqual(json.loads((self.brain / "schedule_state.json").read_text())["ops.stock_alert"]["result"], "ok")

    def test_the_brief_stays_in_the_owners_conversation_and_the_owner_is_not_unattended(self):
        got = self.drive([["msg", OWNER, "hello"], ["job", 0, "jinnee.brief"]], agent="real", extra=self.spy(reply="1. All quiet."))
        self.assertEqual(got[1]["sent"], [[OWNER, "1. All quiet."]])
        args = self.read("args.txt")
        own = json.loads((self.brain / "conversation.json").read_text())["id"]  # started by "hello"
        self.assertIn(f"--resume\n{own}\n", args); self.assertNotIn("--no-session-persistence", args)  # the owner can answer the brief
        self.assertNotIn("--continue", args)
        self.assertIn("--permission-mode\ndontAsk\n", args); self.assertIn(scheduler_brief(), args)
        got = self.drive([["msg", OWNER, "thanks"]], agent="real", extra=self.spy(reply="ok"))
        self.assertIn("--permission-mode\nacceptEdits\n", self.read("args.txt"))
        self.assertEqual(self.read("env.txt").strip(), "UNATTENDED=")

    def test_silent_sends_nothing(self):
        got = self.drive([["job", 0, "jinnee.evening"]], agent="real", extra=self.spy(reply="SILENT"))
        self.assertEqual(got[0]["sent"], [])

    def test_the_owner_is_told_when_a_scheduled_job_holds_the_line(self):
        got = self.drive([["while-job", OWNER, "hello"], ["msg", OWNER, "hello again"]])
        self.assertEqual(got[0]["replies"][0], "One moment: a scheduled run is finishing (Milo: the owner's inbox). "
                                                "Your message is next, within 10 minutes at most.")
        self.assertEqual(got[0]["replies"][1:], ["agent reply"]); self.assertEqual(got[0]["ran"], ["hello"])
        self.assertEqual(got[1]["replies"], ["agent reply"])  # no note when nothing scheduled is running

    def test_schedule_command(self):
        # The machine running the tests may have a real shop in its environment (the VPS container does): blank it here,
        # so "order watch: off, needs shop" is tested on its own (it failed in the container on 2026-10-26)
        no_shop = {k: "" for k in ("SHOPIFY_STORE", "SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET", "SHOPIFY_ADMIN_TOKEN")}
        got = self.drive([["msg", OWNER, "/schedule"], ["msg", STRANGER, "/schedule"]], extra=no_shop)
        reply = got[0]["replies"][0]
        self.assertEqual(got[0]["ran"], [])  # plain code, no agent run
        for needed in ("Schedule (", "Jinnee: morning brief: daily 08:00. Next", "Milo: order watch: off, needs shop",
                       "Echo: customer mail: off, needs email", "config/business.yaml"):
            self.assertIn(needed, reply)
        self.assertEqual(got[1]["replies"], [])  # a stranger gets nothing


def scheduler_brief():
    sys.path.insert(0, str(base.REPO / "core"))
    import scheduler
    return scheduler.BRIEF
