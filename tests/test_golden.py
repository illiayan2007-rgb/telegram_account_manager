"""Golden tests: behaviour the rebuild must not change.

Run: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import asyncio
import random
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core
from tam.domain.age import (
    SECONDS_PER_DAY,
    day_number,
    format_remaining,
    next_day_boundary_epoch,
    parse_anchor_epoch,
)
from integrations.autopilot_scheduler import AutopilotScheduler
from integrations.group_join_queue import GroupJoinQueue
from integrations.telegram_contact_queue import ContactQueue, DeferredOperation
from tam.domain.accounts import (
    contact_queue_account_id,
    normalise_contact_phone_target,
    scheduler_account_id,
)
from tam.domain.export import (
    record_account_export_result,
    safe_export_folder_name,
    select_accounts_for_export,
)
from tam.domain.outbound import outbound_verdict


def _scheduler(state_path, **kwargs):
    kwargs.setdefault("window_start", "12:00")
    kwargs.setdefault("window_end", "20:00")
    kwargs.setdefault("spread_bucket_seconds", 60)
    kwargs.setdefault("rng", random.Random(7))
    return AutopilotScheduler(state_path, **kwargs)


class AccountAgeTest(unittest.TestCase):
    ANCHOR = 1_700_000_000.0

    def test_day_boundaries_are_exact_24h(self):
        self.assertEqual(day_number(self.ANCHOR, now_epoch=self.ANCHOR), 1)
        self.assertEqual(day_number(self.ANCHOR, now_epoch=self.ANCHOR + 86399), 1)
        self.assertEqual(day_number(self.ANCHOR, now_epoch=self.ANCHOR + 86400), 2)
        self.assertEqual(
            next_day_boundary_epoch(self.ANCHOR, now_epoch=self.ANCHOR + 10),
            self.ANCHOR + SECONDS_PER_DAY,
        )

    def test_anchor_parsing_falls_back(self):
        self.assertEqual(parse_anchor_epoch(None, fallback_epoch=123.0), 123.0)
        self.assertEqual(parse_anchor_epoch(0, fallback_epoch=123.0), 123.0)
        self.assertEqual(parse_anchor_epoch("1700000000"), self.ANCHOR)
        self.assertEqual(
            parse_anchor_epoch("2024-01-01"),
            datetime(2024, 1, 1).timestamp(),
        )

    def test_format_remaining(self):
        self.assertEqual(format_remaining(0), "0 мин.")
        self.assertEqual(format_remaining(90061), "1 д. 1 ч. 2 мин.")


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "scheduler.json"
        self.now = datetime(2024, 1, 1, 10, 0, 0)
        self.noon = self.now.replace(hour=13)

    def test_window_bounds_day_and_overnight(self):
        sched = _scheduler(self.path)
        start, end = sched._window_bounds(self.now)
        self.assertEqual(start, datetime(2024, 1, 1, 12, 0))
        self.assertEqual(end, datetime(2024, 1, 1, 20, 0))

        night = _scheduler(self.path, window_start="20:00", window_end="02:00")
        start, end = night._window_bounds(datetime(2024, 1, 2, 1, 0))
        self.assertEqual(start, datetime(2024, 1, 1, 20, 0))
        self.assertEqual(end, datetime(2024, 1, 2, 2, 0))
        start, end = night._window_bounds(datetime(2024, 1, 2, 10, 0))
        self.assertEqual(start, datetime(2024, 1, 2, 20, 0))
        self.assertEqual(end, datetime(2024, 1, 3, 2, 0))
        self.assertFalse(night.is_within_window(datetime(2024, 1, 2, 10, 0)))

    def test_slot_is_inside_window_and_not_before(self):
        sched = _scheduler(self.path)
        slot = sched._choose_slot(self.now, self.now)
        self.assertGreaterEqual(slot, datetime(2024, 1, 1, 12, 0))
        self.assertLessEqual(slot, datetime(2024, 1, 1, 20, 0))

        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon,
                                 not_before=self.noon.replace(hour=19))
        scheduled = task.scheduled_datetime()
        self.assertGreaterEqual(scheduled, datetime(2024, 1, 1, 19, 0))
        self.assertLessEqual(scheduled, datetime(2024, 1, 1, 20, 0))

    def test_ensure_task_is_idempotent_per_account_kind(self):
        sched = _scheduler(self.path)
        first = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        second = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        self.assertEqual(first.task_id, second.task_id)
        self.assertEqual(len(sched.state.tasks), 1)
        self.assertIs(sched.get_active("acc", "warmup"), first)

    def test_plan_token_change_reschedules(self):
        sched = _scheduler(self.path)
        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon, plan_token="a")
        old_slot = task.scheduled_at
        same = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon, plan_token="b")
        self.assertEqual(same.task_id, task.task_id)
        self.assertEqual(same.metadata["plan_token"], "b")
        self.assertNotEqual(same.scheduled_at, old_slot)

    def test_overdue_outside_window_moves_to_next_window(self):
        sched = _scheduler(self.path)
        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.now)
        late = datetime(2024, 1, 1, 21, 0, 0)
        moved = sched.ensure_task("acc", "warmup", "Прогрев", now=late)
        self.assertEqual(moved.task_id, task.task_id)
        scheduled = moved.scheduled_datetime()
        self.assertGreaterEqual(scheduled, datetime(2024, 1, 2, 12, 0))
        self.assertLessEqual(scheduled, datetime(2024, 1, 2, 20, 0))

    def test_due_only_inside_window_and_sorted(self):
        sched = _scheduler(self.path)
        a = sched.ensure_task("a", "warmup", "Прогрев", now=self.noon)
        b = sched.ensure_task("b", "warmup", "Прогрев", now=self.noon)
        self.assertEqual(sched.due(self.now), [])
        end_of_day = datetime(2024, 1, 1, 20, 0, 0)
        self.assertEqual(
            [task.task_id for task in sched.due(end_of_day)],
            [task.task_id for task in sorted((a, b), key=lambda item: item.scheduled_at)],
        )
        self.assertEqual(len(sched.due(end_of_day, limit=1)), 1)

    def test_mark_running_failed_and_complete(self):
        sched = _scheduler(self.path)
        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        self.assertIsNone(sched.mark_running("missing"))

        sched.mark_running(task.task_id)
        self.assertEqual(task.status, "running")
        self.assertEqual(task.attempts, 1)

        sched.mark_failed(task.task_id, "flood", retry_after_seconds=60,
                          max_attempts=3, now=datetime(2024, 1, 1, 14, 0))
        self.assertEqual(task.status, "scheduled")
        self.assertGreaterEqual(task.scheduled_datetime(), datetime(2024, 1, 1, 14, 1))
        self.assertIn(task.task_id, [item.task_id for item in sched.due(datetime(2024, 1, 1, 20, 0))])

        sched.mark_running(task.task_id)
        sched.mark_failed(task.task_id, "flood", max_attempts=2)
        self.assertEqual(task.status, "failed")
        self.assertIsNone(sched.get_active("acc", "warmup"))

        other = sched.ensure_task("acc2", "warmup", "Прогрев", now=self.noon)
        self.assertTrue(sched.mark_complete(other.task_id))
        self.assertIsNone(sched.get_active("acc2", "warmup"))

    def test_cancel_and_cancel_account_kinds_except(self):
        sched = _scheduler(self.path)
        keep = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        drop = sched.ensure_task("acc", "contact", "Контакт", now=self.noon)
        self.assertEqual(sched.cancel_account_kinds_except("acc", ["warmup"]), 1)
        self.assertEqual(drop.status, "cancelled")
        self.assertTrue(sched.cancel(keep.task_id))
        self.assertFalse(sched.cancel(keep.task_id))

    def test_state_survives_restart_and_running_is_recovered(self):
        sched = _scheduler(self.path)
        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        sched.mark_running(task.task_id)

        reloaded = _scheduler(self.path)
        recovered = reloaded.get_active("acc", "warmup")
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.task_id, task.task_id)
        self.assertEqual(recovered.status, "scheduled")
        self.assertIn("recovered", recovered.error)

    def test_broken_state_falls_back_to_backup(self):
        sched = _scheduler(self.path)
        task = sched.ensure_task("acc", "warmup", "Прогрев", now=self.noon)
        sched.ensure_task("acc2", "warmup", "Прогрев", now=self.noon)
        backup = self.path.with_suffix(".json.bak")
        self.assertTrue(backup.exists())
        self.path.write_text("{not json", encoding="utf-8")
        reloaded = _scheduler(self.path)
        self.assertIsNotNone(reloaded.get_active("acc", "warmup"))
        self.assertEqual(reloaded.get_active("acc", "warmup").task_id, task.task_id)

    def test_spread_zero_is_still_inside_window(self):
        sched = _scheduler(self.path)
        sched.set_spread_bucket_seconds(0)
        slot = sched._choose_slot(self.now, self.now)
        self.assertGreaterEqual(slot, datetime(2024, 1, 1, 12, 0))
        self.assertLessEqual(slot, datetime(2024, 1, 1, 20, 0))


class ContactQueueTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "contacts.json"
        self.queue = ContactQueue(self.path, daily_limit=3, delay_seconds=0, max_attempts=2)

    def run_one(self, account_id, execute):
        return asyncio.run(self.queue.run_one_for_account_async(account_id, execute))

    def test_implicit_pair_exists_in_memory_but_is_not_persisted(self):
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b"])
        operation = self.queue.next_pending_operation("a")
        self.assertIsNotNone(operation)
        self.assertEqual(operation.operation_id, "a->b")

        reloaded = ContactQueue(self.path, daily_limit=3, delay_seconds=0, max_attempts=2)
        self.assertEqual(reloaded.state.operations, [])
        self.assertEqual(self.queue.status()["pending"], 1)

    def test_success_counts_one_per_day(self):
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b"])
        result = self.run_one("a", lambda account, contact: self._ok(account, contact))
        self.assertEqual(result["result"], "success")
        status = self.queue.account_status("a")
        self.assertEqual(status["used"], 1)
        self.assertEqual(status["remaining"], 2)
        self.assertEqual(self.queue.account_eta("a"), 0)

    @staticmethod
    async def _ok(account, contact):
        return True

    def test_deferred_does_not_consume_attempt_or_quota(self):
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b"])
        retry_at = time.time() + 60

        async def gate(account, contact):
            raise DeferredOperation("окно закрыто", retry_at=retry_at)

        result = self.run_one("a", gate)
        self.assertEqual(result["result"], "deferred")
        self.assertEqual(result["retry_at"], retry_at)
        operation = self.queue.operation_for("a", "b")
        self.assertEqual(operation.status.value, "pending")
        self.assertEqual(operation.attempts, 0)
        self.assertEqual(self.queue.account_status("a")["used"], 0)
        self.assertEqual(self.queue.next_pending_operation("a").operation_id, "a->b")

    def test_daily_limit_blocks_fourth_run(self):
        self.queue = ContactQueue(self.path, daily_limit=3, delay_seconds=0, max_attempts=2)
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b", "c", "d", "e"])
        for _ in range(3):
            self.assertEqual(self.run_one("a", self._ok)["result"], "success")
        self.assertEqual(self.run_one("a", self._ok)["result"], "daily_limit")
        self.assertEqual(self.queue.account_status("a")["used"], 3)

    def test_failure_uses_attempts_then_stops(self):
        self.queue = ContactQueue(self.path, daily_limit=3, delay_seconds=0, max_attempts=1)
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b"])

        async def boom(account, contact):
            raise RuntimeError("boom")

        self.assertEqual(self.run_one("a", boom)["result"], "failed")
        operation = self.queue.operation_for("a", "b")
        self.assertEqual(operation.status.value, "failed")
        self.assertEqual(operation.attempts, 1)
        self.assertEqual(self.run_one("a", self._ok)["result"], "empty")

    def test_pause_and_resume(self):
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b"])
        self.queue.pause("оператор")
        self.assertEqual(self.run_one("a", self._ok)["result"], "paused")
        self.queue.resume()
        self.assertEqual(self.run_one("a", self._ok)["result"], "success")

    def test_reciprocal_success_is_idempotent(self):
        self.queue.register_accounts(["a", "b"], {"a": time.time(), "b": time.time()})
        self.assertTrue(self.queue.record_reciprocal_success("a", "b"))
        self.assertFalse(self.queue.record_reciprocal_success("a", "b"))
        self.assertEqual(self.queue.account_status("a")["used"], 1)
        self.assertEqual(self.queue.operation_for("a", "b").status.value, "success")

    def test_replace_targets_keeps_success_history(self):
        self.queue.register_accounts(["a"], {"a": time.time()})
        self.queue.add_targets(["b", "c"])
        self.assertTrue(self.queue.record_reciprocal_success("a", "b"))
        result = self.queue.replace_targets(["c"])
        self.assertEqual(result["removed_targets"], 1)
        self.assertEqual(result["removed_operations"], 0)
        self.assertEqual(self.queue.operation_for("a", "b").status.value, "success")
        self.assertEqual(self.queue.next_pending_operation("a").contact_id, "c")


class GroupQueueTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "groups.json"
        self.queue = GroupJoinQueue(
            self.path,
            daily_min=2, daily_max=2,
            delay_min_seconds=0, delay_max_seconds=0,
            max_attempts_per_day=5, max_accounts_per_group=2,
            global_delay_seconds=0, already_pause_seconds=0,
            request_pause_seconds=0, error_pause_seconds=0,
            approval_retry_seconds=21600, error_retry_seconds=1800,
        )
        self.now = datetime.now().replace(microsecond=0)

    def test_replace_targets_normalises_and_dedupes(self):
        displays, invalid = self.queue.replace_targets(
            ["@Alpha", "https://t.me/alpha", "bad target"]
        )
        self.assertEqual(displays, ["https://t.me/alpha"])
        self.assertEqual(invalid, ["bad target"])
        self.assertEqual(self.queue.target_pool(), ["public:alpha"])

    def test_discovered_targets_survive_manual_save(self):
        self.queue.replace_targets(["@alpha"])
        self.assertEqual(self.queue.add_discovered_target("@betagroup"), "public:betagroup")
        self.assertEqual(self.queue.add_discovered_target("nonsense value"), "")
        self.queue.replace_targets(["@alpha"])
        self.assertEqual(self.queue.target_pool(), ["public:alpha", "public:betagroup"])

    def test_assignment_is_single_and_reserved(self):
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a"])
        pair = self.queue.ensure_assignment("a", self.now)
        self.assertEqual(pair["status"], "reserved")
        self.assertEqual(pair["target_key"], "public:alpha")
        self.assertEqual(self.queue.ensure_assignment("a", self.now), pair)
        self.assertEqual(len(self.queue.state["pair_state"]), 1)
        self.assertIsNone(self.queue.ensure_assignment("stranger", self.now))

    def test_join_consumes_daily_quota_and_pauses(self):
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a"])
        pair = self.queue.ensure_assignment("a", self.now)
        self.queue.mark_attempt("a", pair["target_key"], self.now)
        self.assertEqual(self.queue.attempts_remaining("a", self.now), 4)
        self.queue.record_joined("a", pair["target_key"], now=self.now)
        self.assertEqual(self.queue.daily_remaining("a", self.now), 1)
        self.assertEqual(self.queue.assignment_for_account("a"), None)
        self.assertIsNone(self.queue.ensure_assignment("a", self.now))

    def test_max_accounts_per_group_cap_uses_active_pool_only(self):
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a", "b", "c"])
        for account in ("a", "b"):
            pair = self.queue.ensure_assignment(account, self.now)
            self.assertIsNotNone(pair)
            self.queue.record_joined(account, pair["target_key"], now=self.now)
        self.assertIsNone(self.queue.ensure_assignment("c", self.now))

        self.queue.set_active_accounts(["c"])
        pair = self.queue.ensure_assignment("c", self.now)
        self.assertIsNotNone(pair)
        self.assertEqual(pair["target_key"], "public:alpha")

    def test_waiting_approval_holds_slot(self):
        self.queue.configure(max_accounts_per_group=1)
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a", "b"])
        pair = self.queue.ensure_assignment("a", self.now)
        self.queue.record_waiting_approval("a", pair["target_key"], self.now)
        self.assertEqual(
            self.queue.assignment_for_account("a")["status"], "waiting_approval"
        )
        self.assertIsNone(self.queue.ensure_assignment("b", self.now))

    def test_daily_attempt_cap_stops_allocation(self):
        self.queue.configure(max_attempts_per_day=1)
        self.queue.replace_targets(["@alpha", "@beta"])
        self.queue.set_active_accounts(["a"])
        pair = self.queue.ensure_assignment("a", self.now)
        self.queue.mark_attempt("a", pair["target_key"], self.now)
        self.queue.record_permanent_failure("a", pair["target_key"], "boom", now=self.now)
        self.assertIsNone(self.queue.ensure_assignment("a", self.now))

    def test_permanent_failure_can_disable_target(self):
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a"])
        pair = self.queue.ensure_assignment("a", self.now)
        self.queue.record_permanent_failure(
            "a", pair["target_key"], "удалена", disable_target=True, now=self.now
        )
        self.assertIn("public:alpha", self.queue.state["disabled_targets"])
        self.assertIsNone(self.queue.ensure_assignment("a", self.now))

    def test_state_survives_restart(self):
        self.queue.replace_targets(["@alpha"])
        self.queue.set_active_accounts(["a"])
        self.queue.ensure_assignment("a", self.now)
        reloaded = GroupJoinQueue(
            self.path,
            daily_min=2, daily_max=2,
            delay_min_seconds=0, delay_max_seconds=0,
            max_attempts_per_day=5, max_accounts_per_group=2,
        )
        self.assertEqual(reloaded.active_account_ids(), {"a"})
        self.assertEqual(reloaded.assignment_for_account("a")["status"], "reserved")


class OutboundMatrixTest(unittest.TestCase):
    def verdict(self, account, config=None):
        saved = []
        fake = SimpleNamespace(
            app=SimpleNamespace(
                config_data=dict(config or {}),
                save_account_entry=lambda item: saved.append(dict(item)),
            )
        )
        allowed, reason = core.TelegramAuthManager.can_run_outbound(fake, account)
        return allowed, reason, saved

    def account(self, **overrides):
        base = {
            "id": "acc-1",
            "folder": "active",
            "operator_state": "active",
            "status": "🟢 Валид",
            "spam_bot_status": "ok",
        }
        base.update(overrides)
        return base

    def test_active_account_can_send(self):
        allowed, reason, _ = self.verdict(self.account())
        self.assertTrue(allowed)
        self.assertEqual(reason, "")

    def test_folder_and_operator_state_block(self):
        self.assertFalse(self.verdict(self.account(folder="spam"))[0])
        self.assertFalse(self.verdict(self.account(operator_state="paused"))[0])
        self.assertFalse(self.verdict(self.account(connection_mode="blocked"))[0])
        self.assertFalse(self.verdict(self.account(telegram_restricted=True))[0])

    def test_required_proxy_must_be_assigned_and_verified(self):
        self.assertFalse(self.verdict(self.account(proxy_required=True))[0])
        self.assertFalse(self.verdict(self.account(
            proxy_required=True, proxy_id="p1", proxy={"host": "1.2.3.4"}
        ))[0])
        allowed, reason, _ = self.verdict(self.account(
            proxy_required=True, proxy_id="p1", proxy={"host": "1.2.3.4"},
            proxy_route_status="verified",
        ))
        self.assertTrue(allowed, reason)

    def test_spam_unknown_blocks_unless_check_disabled(self):
        self.assertFalse(self.verdict(self.account(spam_bot_status="not_checked"))[0])
        self.assertTrue(self.verdict(
            self.account(spam_bot_status="not_checked"),
            {"spam_check_enabled": False},
        )[0])
        self.assertTrue(self.verdict(
            self.account(spam_bot_status="unknown"),
            {"spam_fail_closed_unknown": False},
        )[0])

    def test_status_prefixes_block(self):
        self.assertFalse(self.verdict(self.account(status="🔴 Бан"))[0])
        self.assertFalse(self.verdict(self.account(status="🟠 Проверка"))[0])
        self.assertFalse(self.verdict(self.account(status="⚪ Нет сессии"))[0])
        self.assertFalse(self.verdict(self.account(status="🟡 Лимит"))[0])

    def test_floodwait_active_and_expired(self):
        allowed, reason, _ = self.verdict(self.account(
            outbound_paused=True,
            outbound_pause_reason="FloodWait",
            cooldown_until=time.time() + 100,
        ))
        self.assertFalse(allowed)
        self.assertTrue(reason.startswith("FloodWait"))

        account = self.account(
            status="🟡 FloodWait",
            outbound_paused=True,
            outbound_pause_reason="FloodWait",
            cooldown_until=time.time() - 5,
        )
        allowed, reason, saved = self.verdict(account)
        self.assertTrue(allowed, reason)
        self.assertFalse(account["outbound_paused"])
        self.assertEqual(account["status"], "🟢 Валид")
        self.assertEqual(len(saved), 1)

    def test_peerflood_and_generic_pause_block(self):
        allowed, reason, _ = self.verdict(self.account(
            outbound_paused=True, outbound_pause_reason="PeerFlood"
        ))
        self.assertFalse(allowed)
        self.assertIn("PeerFlood", reason)
        allowed, reason, _ = self.verdict(self.account(
            outbound_paused=True, outbound_pause_reason="Ручная проверка"
        ))
        self.assertFalse(allowed)
        self.assertIn("ручной проверки", reason)


    def test_policy_module_is_clock_injectable(self):
        account = self.account(
            status="🟡 FloodWait",
            outbound_paused=True,
            outbound_pause_reason="FloodWait",
            cooldown_until=1000.0,
        )
        unpaused = []
        allowed, reason = outbound_verdict(
            account, {}, now=999.0, on_unpause=unpaused.append
        )
        self.assertFalse(allowed)
        self.assertIn("осталось", reason)
        self.assertEqual(unpaused, [])

        allowed, reason = outbound_verdict(
            account, {}, now=1000.0, on_unpause=unpaused.append
        )
        self.assertTrue(allowed, reason)
        self.assertEqual(unpaused, [account])
        self.assertFalse(account["outbound_paused"])


class ExportHelpersTest(unittest.TestCase):
    def test_select_respects_country_and_count(self):
        accounts = [
            {"id": "1", "country": "🇺🇸 США"},
            {"id": "2", "country": "🇺🇸 США"},
            {"id": "3", "country": "🇩🇪 Германия"},
        ]
        selected, available = select_accounts_for_export(accounts, "🇺🇸 США", "1")
        self.assertEqual([acc["id"] for acc in selected], ["1"])
        self.assertEqual(available, 2)

        everything, available = select_accounts_for_export(accounts, "Все страны", "3")
        self.assertEqual(len(everything), 3)
        self.assertEqual(available, 3)

        with self.assertRaises(ValueError):
            select_accounts_for_export(accounts, "🇺🇸 США", "3")
        with self.assertRaises(ValueError):
            select_accounts_for_export(accounts, "🇫🇷 Франция", "1")

    def test_safe_folder_name(self):
        self.assertEqual(safe_export_folder_name("+1 (555) 000/1"), "+1__555__000_1")
        self.assertEqual(safe_export_folder_name(""), "account")
        self.assertEqual(safe_export_folder_name("...", "fallback"), "fallback")
        self.assertEqual(len(safe_export_folder_name("x" * 200)), 80)

    def test_record_result_complete_partial_failed(self):
        account = {"country": "🇺🇸 США"}
        self.assertTrue(record_account_export_result(
            account, "both", "batch-1", ["session", "tdata"], completed_at="2024-01-01 10:00:00"
        ))
        self.assertTrue(account["exported"])
        self.assertEqual(account["last_export_attempt_status"], "complete")
        self.assertEqual(account["export_count"], 1)
        self.assertEqual(account["export_country"], "🇺🇸 США")

        partial = {"country": "🇺🇸 США"}
        self.assertFalse(record_account_export_result(partial, "both", "b", ["session"]))
        self.assertEqual(partial["last_export_attempt_status"], "partial")
        self.assertNotIn("exported", partial)

        failed = {"country": "🇺🇸 США"}
        self.assertFalse(record_account_export_result(failed, "tdata", "b", []))
        self.assertEqual(failed["last_export_attempt_status"], "failed")

    def test_identity_helpers(self):
        account = {"id": "42", "phone": "+15550001", "session": "s1"}
        self.assertEqual(scheduler_account_id(account), "42")
        self.assertEqual(contact_queue_account_id(account), "+15550001")
        self.assertEqual(scheduler_account_id({"session": "s1"}), "s1")
        self.assertEqual(contact_queue_account_id({"session": "s1"}), "s1")
        self.assertEqual(normalise_contact_phone_target("+1 (555) 000-1"), "+15550001")
        self.assertEqual(normalise_contact_phone_target("15550001"), "")
        self.assertEqual(normalise_contact_phone_target("@user"), "")


if __name__ == "__main__":
    unittest.main()
