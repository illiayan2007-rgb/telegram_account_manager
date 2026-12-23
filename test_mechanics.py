"""Runnable checks for the storage/lifecycle/proxy mechanics.

Run: .venv\\Scripts\\python.exe -m unittest test_mechanics -v
"""
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config
from integrations.group_join_queue import GroupJoinQueue
from tam.adapters.storage import ProfessionalStore


def _account(index, status="🟢 Валид"):
    return {
        "id": f"acc-{index}",
        "phone": f"+1555000{index:04d}",
        "session": f"s{index}",
        "country": "US",
        "status": status,
        "notes": "x" * 200,
    }


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = ProfessionalStore(Path(self.tmp) / "test.db")

    def tearDown(self):
        self.store.close()

    def test_upsert_touches_one_row_only(self):
        accounts = [_account(i) for i in range(80)]
        self.store.persist_config({"accounts": accounts, "proxies": []})
        loaded = {a["id"]: a for a in self.store.load_accounts()}
        self.assertEqual(len(loaded), 80)

        changed = dict(loaded["acc-3"])
        changed["status"] = "🟡 Ограничение сообщений"
        self.store.upsert_account(changed)

        after = {a["id"]: a for a in self.store.load_accounts()}
        self.assertEqual(len(after), 80)
        self.assertEqual(after["acc-3"]["status"], "🟡 Ограничение сообщений")
        self.assertEqual(after["acc-4"]["status"], "🟢 Валид")
        self.assertEqual(after["acc-4"]["notes"], "x" * 200)

    def test_upsert_inserts_unknown_account(self):
        self.store.persist_config({"accounts": [_account(1)], "proxies": []})
        self.store.upsert_account(_account(2))
        self.assertEqual(len(self.store.load_accounts()), 2)

    def test_single_write_is_cheaper_than_full_persist(self):
        accounts = [_account(i) for i in range(300)]
        payload = {"accounts": accounts, "proxies": []}
        t0 = time.perf_counter()
        self.store.persist_config(payload)
        full = time.perf_counter() - t0
        t0 = time.perf_counter()
        self.store.upsert_account(accounts[0])
        single = time.perf_counter() - t0
        print(f"\n  full persist 300 accounts: {full * 1000:.1f} ms; "
              f"single upsert: {single * 1000:.1f} ms")
        self.assertLess(single, full)


class AvatarCacheTest(unittest.TestCase):
    def setUp(self):
        config._AVATAR_SET_CACHE.clear()
        self.root = Path(tempfile.mkdtemp())
        self.folder = config.country_session_folder("US")
        self.pool = self.root / self.folder / "male"
        self.pool.mkdir(parents=True)
        (self.pool / "a.jpg").write_bytes(b"1")

    def tearDown(self):
        config._AVATAR_SET_CACHE.clear()

    def test_repeated_lookups_are_cached(self):
        first, _ = config.avatar_sets_for_profile("US", "male", avatars_root=self.root)
        second, _ = config.avatar_sets_for_profile("US", "male", avatars_root=self.root)
        self.assertIs(first, second)
        self.assertEqual([p.name for p in first[0]], ["a.jpg"])

    def test_new_file_appears_after_cache_clear(self):
        config.avatar_sets_for_profile("US", "male", avatars_root=self.root)
        (self.pool / "b.jpg").write_bytes(b"2")
        config._AVATAR_SET_CACHE.clear()
        sets, _ = config.avatar_sets_for_profile("US", "male", avatars_root=self.root)
        self.assertEqual(sorted(p.name for p in sets[0]), ["a.jpg", "b.jpg"])


class ConfigMirrorTest(unittest.TestCase):
    def test_interval_and_force(self):
        import main
        self.assertFalse(main.config_mirror_is_due(100.0, 130.0))
        self.assertTrue(main.config_mirror_is_due(100.0, 161.0))
        self.assertTrue(main.config_mirror_is_due(100.0, 101.0, force=True))
        self.assertTrue(main.config_mirror_is_due(0.0, 0.5))

    def test_writer_skips_repeated_saves(self):
        import threading

        import main

        writes = []
        original_save_json = main.save_json
        main.save_json = lambda path, data: writes.append(path)
        try:
            fake = SimpleNamespace(
                config_data={"accounts": []},
                _state_lock=threading.RLock(),
                _config_mirror_written_at=0.0,
                _closing=False,
            )
            main.App._write_config_mirror(fake)
            self.assertEqual(len(writes), 1)
            main.App._write_config_mirror(fake)
            main.App._write_config_mirror(fake)
            self.assertEqual(len(writes), 1)
            main.App._write_config_mirror(fake, force=True)
            self.assertEqual(len(writes), 2)
        finally:
            main.save_json = original_save_json


class ProxyLockTest(unittest.TestCase):
    def test_lock_is_per_proxy(self):
        from core import TelegramAuthManager
        manager = TelegramAuthManager(SimpleNamespace(config_data={}))
        self.assertIs(
            manager._proxy_identity_lock_for("proxy-a"),
            manager._proxy_identity_lock_for("proxy-a"),
        )
        self.assertIsNot(
            manager._proxy_identity_lock_for("proxy-a"),
            manager._proxy_identity_lock_for("proxy-b"),
        )


class AvatarReservationIndexTest(unittest.TestCase):
    def _accounts(self, count):
        result = []
        for index in range(count):
            gender = "male" if index % 3 else "female"
            country = "US" if index % 2 else "DE"
            result.append({
                "id": f"acc-{index}",
                "country": country,
                "profile_gender": gender,
                "profile_avatar_files": [
                    f"{country}/{gender}/set{index % 5}/{shot}.jpg"
                    for shot in range(3)
                ],
            })
        result.append({"id": "acc-empty", "country": "US", "profile_gender": "male"})
        return result

    def test_index_tolerates_missing_avatar_field(self):
        from core import TelegramAuthManager

        accounts = [{"id": "acc-1", "profile_avatar_files": None}]
        auth = TelegramAuthManager(SimpleNamespace(config_data={"accounts": accounts}))
        index = auth.avatar_reservations(accounts)
        self.assertEqual(index, {})

    def test_index_matches_per_account_scan(self):
        from core import TelegramAuthManager

        accounts = self._accounts(60)
        auth = TelegramAuthManager(SimpleNamespace(config_data={"accounts": accounts}))
        index = auth.avatar_reservations(accounts)

        for account in accounts:
            own = {
                str(name).replace("\\", "/").strip().casefold()
                for name in (account.get("profile_avatar_files") or [])
            }
            expected = auth._allocated_avatar_files(
                account, account["country"], account["profile_gender"]
            ) - own
            actual = auth.allocated_from_pool(
                index, account, account["country"], account["profile_gender"]
            )
            self.assertEqual(actual, expected, account["id"])

    def test_index_is_built_once_per_refresh(self):
        from core import TelegramAuthManager

        accounts = self._accounts(400)
        auth = TelegramAuthManager(SimpleNamespace(config_data={"accounts": accounts}))
        t0 = time.perf_counter()
        index = auth.avatar_reservations(accounts)
        for account in accounts:
            auth.allocated_from_pool(
                index, account, account["country"], account["profile_gender"]
            )
        indexed = time.perf_counter() - t0

        t0 = time.perf_counter()
        for account in accounts:
            auth._allocated_avatar_files(
                account, account["country"], account["profile_gender"]
            )
        per_row = time.perf_counter() - t0

        print(f"\n  400 accounts: one index {indexed * 1000:.1f} ms; "
              f"per-row scan {per_row * 1000:.1f} ms")
        self.assertLess(indexed * 10, per_row)


class ContactResolutionTest(unittest.TestCase):
    """A mutual add must work for a phone that is not in the contact book yet."""

    def _app(self, client):
        import main

        probe = main.App.__new__(main.App)
        probe.config_data = {"contact_queue_match_geo": False}
        probe.auth = SimpleNamespace(
            account_client=lambda account: client,
            invalidate_ai_contact_cache=lambda session: None,
        )
        return probe

    @staticmethod
    def _client(import_users):
        from telethon import functions

        calls = []

        class FakeClient:
            async def get_entity(self, target):
                calls.append(("get_entity", target))
                raise ValueError(f"Cannot find any entity corresponding to {target!r}")

            async def __call__(self, request):
                calls.append(request)
                if isinstance(request, functions.contacts.ImportContactsRequest):
                    return SimpleNamespace(users=list(import_users))
                return SimpleNamespace()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

        return FakeClient(), calls

    def test_unknown_phone_is_imported_then_added(self):
        import asyncio

        from telethon import functions, types

        user = types.User(id=777, first_name="Peer", last_name="", phone="+15551234567")
        client, calls = self._client([user])
        resolved = asyncio.run(
            self._app(client)._add_contact_from_account(
                {"phone": "+15550000001", "session": "s"}, "+15551234567"
            )
        )

        self.assertIs(resolved, user)
        imported = [c for c in calls if isinstance(c, functions.contacts.ImportContactsRequest)]
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0].contacts[0].phone, "+15551234567")
        added = [c for c in calls if isinstance(c, functions.contacts.AddContactRequest)]
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].phone, "+15551234567")
        self.assertEqual(added[0].first_name, "Peer")

    def test_unresolvable_phone_raises_clear_error(self):
        import asyncio

        client, calls = self._client([])
        with self.assertRaises(RuntimeError) as raised:
            asyncio.run(
                self._app(client)._add_contact_from_account(
                    {"phone": "+15550000002", "session": "s"}, "+15559999999"
                )
            )
        self.assertIn("не найден", str(raised.exception))
        self.assertEqual(len(calls), 2)  # get_entity + one import, no add


class GroupDiscoveryTest(unittest.TestCase):
    """An account may find groups itself, but the manual list must stay authoritative."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.queue = GroupJoinQueue(
            self.root / "groups.json",
            daily_min=3,
            daily_max=3,
            max_attempts_per_day=5,
        )
        started = time.time() - 30 * 86400
        self.queue.set_active_accounts(["acc-1"], {"acc-1": started})

    def test_discovered_target_survives_manual_list_save(self):
        self.queue.replace_targets(["https://t.me/manualgroup"])
        key = self.queue.add_discovered_target("https://t.me/foundgroup")
        self.assertEqual(key, "public:foundgroup")

        # Saving the settings form must not erase what accounts discovered.
        self.queue.replace_targets([])
        self.assertEqual(self.queue.target_pool(), ["public:foundgroup"])
        self.assertEqual(self.queue.target_inputs(), [])
        self.assertEqual(self.queue.auto_target_inputs(), ["https://t.me/foundgroup"])

        assignment = self.queue.ensure_assignment("acc-1")
        self.assertEqual(assignment["target_key"], "public:foundgroup")
        self.queue.record_joined("acc-1", assignment["target_key"])
        members = self.queue.membership_targets_for_account("acc-1")
        self.assertEqual([item["target_key"] for item in members], ["public:foundgroup"])

    def test_manual_target_removes_the_same_auto_target(self):
        key = self.queue.add_discovered_target("@foundgroup")
        self.queue.replace_targets(["https://t.me/FOUNDGROUP"])
        self.assertEqual(self.queue.target_pool(), [key])
        self.assertEqual(self.queue.auto_target_inputs(), [])

    def test_filter_skips_wrong_kinds_and_picks_a_valid_group(self):
        import main

        known = {"public:known"}
        entities = [
            SimpleNamespace(username="broadcastonly", megagroup=False, broadcast=True, participants_count=5000),
            SimpleNamespace(username="", megagroup=True, broadcast=False, participants_count=5000),
            SimpleNamespace(username="smallgroup", megagroup=True, broadcast=False, participants_count=5),
            SimpleNamespace(username="known", megagroup=True, broadcast=False, participants_count=500),
            SimpleNamespace(username="scamgroup", megagroup=True, broadcast=False, scam=True, participants_count=500),
            SimpleNamespace(username="membergroup", megagroup=True, broadcast=False, left=False, participants_count=500),
            SimpleNamespace(username="goodgroup", megagroup=True, broadcast=False, participants_count=500),
        ]
        picked = main.App._pick_discoverable_group(entities, known, 100, 0)
        self.assertEqual(picked["key"], "public:goodgroup")
        self.assertIsNone(main.App._pick_discoverable_group(entities[:-1], known, 100, 0))
        self.assertIsNone(main.App._pick_discoverable_group(entities, known, 100, 400))

    def test_worker_registers_a_found_group(self):
        import asyncio
        import main

        probe = main.App.__new__(main.App)
        probe.config_data = {
            "group_join_discover_enabled": True,
            "group_join_discover_queries": ["чат"],
            "group_join_discover_min_members": 100,
            "group_join_discover_max_members": 0,
            "group_join_discover_cooldown_minutes": 360,
        }
        probe.group_join_queue = self.queue
        probe._safe_mode_stop_requested = False
        probe._closing = False
        probe.log = lambda *args, **kwargs: None
        probe.audit_event = lambda *args, **kwargs: None
        saved = []
        probe.save_account_entry = lambda acc, refresh=True: saved.append(dict(acc))
        calls = []

        class FakeClient:
            async def __call__(self, request):
                calls.append(request)
                return SimpleNamespace(chats=[
                    SimpleNamespace(username="goodgroup", megagroup=True, broadcast=False, participants_count=500),
                    SimpleNamespace(username="toosmall", megagroup=True, broadcast=False, participants_count=7),
                ])

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

        probe.auth = SimpleNamespace(
            can_run_outbound=lambda acc: (True, ""),
            account_client=lambda acc, cancel_check=None: FakeClient(),
        )
        account = {"id": "acc-1", "phone": "+15550000001"}
        result = asyncio.run(
            probe._safe_group_discover_scheduled(account, SimpleNamespace(kind="group_discover"))
        )
        self.assertEqual(result["result"], "success")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].q, "чат")
        self.assertIn("public:goodgroup", self.queue.target_pool())
        self.assertNotIn("public:toosmall", self.queue.target_pool())
        self.assertGreater(account["group_discover_next_epoch"], time.time())
        self.assertTrue(saved)

    def test_task_spec_respects_cooldown_and_manual_priority(self):
        import main

        probe = main.App.__new__(main.App)
        probe.config_data = {
            "group_join_enabled": True,
            "group_join_discover_enabled": True,
            "group_join_start_days": 0,
            "group_join_discover_queries": ["чат"],
            "safe_adaptation_enabled": False,
        }
        probe.group_join_queue = self.queue
        account = {
            "id": "acc-1",
            "phone": "+15550000001",
            "status": "🟢 Валид",
            "folder": "active",
            "operator_state": "active",
            "lifecycle_stage": "ready",
            "age_started_epoch": time.time() - 30 * 86400,
        }
        now = time.time()
        spec = probe._group_discover_task_spec(account, datetime.fromtimestamp(now))
        self.assertEqual(spec["kind"], "group_discover")
        self.assertLessEqual(spec["not_before"].timestamp(), now + 1)

        account["group_discover_next_epoch"] = now + 3600
        spec = probe._group_discover_task_spec(account, datetime.fromtimestamp(now))
        self.assertGreater(spec["not_before"].timestamp(), now + 3000)

        # A manual/auto target already assigned to this account stops the search.
        manual = GroupJoinQueue(self.root / "manual.json", daily_min=3, daily_max=3)
        manual.set_active_accounts(["acc-1"], {"acc-1": time.time() - 30 * 86400})
        manual.replace_targets(["https://t.me/manualgroup"])
        self.assertIsNotNone(manual.ensure_assignment("acc-1"))
        probe.group_join_queue = manual
        account.pop("group_discover_next_epoch")
        self.assertIsNone(probe._group_discover_task_spec(account, datetime.fromtimestamp(now)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
