"""Synthetic unit checks only: no Telegram session, sockets, vault or real DB."""
from __future__ import annotations

import copy
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from uchenik import telegram_read as reader
from uchenik.telegram_state import fresh

NOW = datetime(2026, 12, 10, 6, 40, tzinfo=timezone.utc)


class FakeDB:
    def __init__(self):
        self.pending = []
        self.durable = []
        self.fail_commit = False
        self.on_commit = None
        self.rollbacks = 0

    def commit(self):
        if self.fail_commit:
            raise OSError("synthetic commit failure")
        self.durable.extend(self.pending)
        self.pending.clear()
        if self.on_commit:
            self.on_commit()

    def rollback(self):
        self.rollbacks += 1
        self.pending.clear()


def post(ident=1, text="Учебный текст", source="17", broadcast=True):
    return {"peer": {"id": source, "broadcast": broadcast}, "message_id": ident, "text": text}


def message(ident, text=None):
    return SimpleNamespace(id=ident, message=text or f"Урок {ident}", date=NOW - timedelta(minutes=100 - ident))


class FakeClient:
    def __init__(self, rows=(), entity=None):
        self.rows = list(rows)
        self.entity = entity or SimpleNamespace(id=17, broadcast=True)
        self.iter_calls = []
        self.entity_calls = 0
        self.next_calls = 0
        self.on_next = None
        self.on_entity = None
        self.error = None

    def is_user_authorized(self):
        return True

    def get_entity(self, ident):
        self.entity_calls += 1
        if self.on_entity:
            self.on_entity()
        if self.error:
            raise self.error
        return self.entity

    def iter_messages(self, entity, **kwargs):
        self.iter_calls.append(kwargs)
        rows = [row for row in self.rows if row.id > kwargs.get("min_id", 0)]
        rows.sort(key=lambda row: row.id, reverse=not kwargs.get("reverse", False))
        def iterate():
            for row in rows:
                self.next_calls += 1
                if self.on_next:
                    self.on_next(self.next_calls)
                yield row
        return iterate()

    def send_message(self, *args, **kwargs):
        raise AssertionError("read adapter must never send")


class TelegramTeamTests(unittest.TestCase):
    def setUp(self):
        self.state = fresh()
        self.source = self.state["source"]
        self.source["consent"] = True
        self.source["rights"].update(read=True, retain=True)
        self.source["plan"] = {
            "version": 1, "mode": "regular", "start_utc": "2026-12-01T00:00:00+00:00",
            "end_utc": None, "sources": [{"id": "17", "kind": "broadcast", "title": "Учебный канал"}],
            "folders": [],
        }
        self.db = FakeDB()
        self.add_calls = []
        self.after_add = None
        self.patchers = [
            patch.object(reader, "load", side_effect=lambda: copy.deepcopy(self.state)),
            patch.object(reader, "update", side_effect=self.update),
            patch.object(reader, "new_task", return_value="synthetic-task"),
            patch.object(reader, "finish_task", side_effect=lambda db, *args: db.commit()),
            patch.object(reader, "add_document", side_effect=self.add_document),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)

    def update(self, mutator):
        mutator(self.state)
        return copy.deepcopy(self.state)

    def add_document(self, db, source, title, body):
        row = (source, title, body)
        self.add_calls.append(row)
        if self.after_add:
            self.after_add()
        if row in db.pending or row in db.durable:
            return "duplicate"
        db.pending.append(row)
        return "saved"

    def ingest(self, posts):
        return reader.ingest_messages(self.db, posts, now=NOW)

    def collect(self, client, **kwargs):
        return reader.collect_allowed(client, now=NOW, **kwargs)

    def test_regular_edit_is_retained_and_cursor_does_not_move_back(self):
        self.assertEqual(self.ingest([post(1), post(2)])["saved"], 2)
        changed = self.ingest([post(1, "Исправленный урок")])
        self.assertEqual((changed["saved"], changed["edited"]), (1, 1))
        self.assertEqual(self.db.durable[-1][0], "telegram:канал:channel:17:1:правка")
        self.assertEqual(self.source["cursors"]["broadcast:channel:17"]["last_message_id"], 2)
        self.assertFalse(changed["model_called"])

    def test_regular_identical_repeat_does_not_write(self):
        self.ingest([post()])
        self.assertEqual(self.ingest([post()])["saved"], 0)
        self.assertEqual(len(self.db.durable), 1)

    def test_commit_failure_does_not_acknowledge_seen_or_cursor(self):
        self.db.fail_commit = True
        with self.assertRaises(OSError):
            self.ingest([post()])
        self.assertEqual(self.source["cursors"], {})
        self.assertEqual(self.source["seen"], {})
        self.assertEqual(self.db.durable, [])

    def test_cursor_is_not_acknowledged_before_commit(self):
        self.db.on_commit = lambda: self.assertEqual(self.source["cursors"], {})
        self.ingest([post()])
        self.assertEqual(self.source["cursors"]["broadcast:channel:17"]["last_message_id"], 1)

    def test_failed_ack_replay_uses_existing_document_dedup(self):
        with patch.object(reader, "update", side_effect=OSError("synthetic state failure")):
            with self.assertRaises(OSError):
                self.ingest([post()])
        self.assertEqual(len(self.db.durable), 1)
        replay = self.ingest([post()])
        self.assertEqual(replay["saved"], 0)
        self.assertEqual(len(self.db.durable), 1)
        self.assertEqual(self.source["cursors"]["broadcast:channel:17"]["last_message_id"], 1)

    def test_no_text_is_stored_without_retain(self):
        self.source["rights"]["retain"] = False
        self.assertEqual(self.ingest([post()])["reason"], "not_retained")
        self.assertEqual(self.db.durable, [])
        self.assertEqual(self.add_calls, [])

    def test_revoke_during_ingest_rolls_back_without_ack(self):
        self.after_add = lambda: self.source.update(revoked=True)
        found = self.ingest([post(1), post(2)])
        self.assertEqual(found["reason"], "forbidden")
        self.assertEqual(self.db.durable, [])
        self.assertEqual(self.db.pending, [])
        self.assertEqual(self.source["seen"], {})
        self.assertEqual(self.db.rollbacks, 1)

    def test_rights_change_during_ingest_rolls_back(self):
        self.after_add = lambda: self.source["rights"].update(retain=False)
        self.assertEqual(self.ingest([post()])["reason"], "selection_changed")
        self.assertEqual(self.db.durable, [])

    def test_revoke_at_commit_does_not_resurrect_cursors(self):
        self.db.on_commit = lambda: self.source.update(revoked=True, cursors={}, seen={})
        self.ingest([post()])
        self.assertEqual(self.source["cursors"], {})
        self.assertEqual(self.source["seen"], {})

    def test_bounded_batches_resume_without_skipping_backlog(self):
        client = FakeClient([message(i) for i in range(1, 6)])
        saved = []
        for _ in range(3):
            found = self.collect(client, max_posts=2)
            saved.extend(row["message_id"] for row in found["posts"])
            self.ingest(found["posts"])
        self.assertEqual(saved, [1, 2, 3, 4, 5])
        self.assertEqual(len(self.db.durable), 5)
        self.assertTrue(client.iter_calls[0]["reverse"])
        self.assertEqual([row["min_id"] for row in client.iter_calls], [0, 2, 4])

    def test_once_uses_same_oldest_first_bounded_sdk_iterator(self):
        self.source["plan"]["mode"] = "once"
        client = FakeClient([message(i) for i in range(1, 4)])
        found = self.collect(client, max_posts=2)
        self.assertEqual([row["message_id"] for row in found["posts"]], [1, 2])
        self.assertFalse(found["complete"])

    def test_reverse_iterator_keeps_start_and_end_boundary(self):
        self.source["plan"]["start_utc"] = (NOW - timedelta(minutes=98)).isoformat()
        self.source["plan"]["end_utc"] = (NOW - timedelta(minutes=96)).isoformat()
        client = FakeClient([message(i) for i in range(1, 6)])
        found = self.collect(client)
        self.assertEqual([row["message_id"] for row in found["posts"]], [2, 3])
        self.assertTrue(found["complete"])

    def test_revoke_while_waiting_for_message_discards_collected_text(self):
        client = FakeClient([message(1), message(2), message(3)])
        client.on_next = lambda count: self.source.update(revoked=True) if count == 2 else None
        found = self.collect(client)
        self.assertEqual(found["posts"], [])
        self.assertEqual(found["coverage"][0]["reason"], "forbidden")
        self.assertEqual(client.next_calls, 2)
        self.assertTrue(found["stopped"])

    def test_changed_selection_after_entity_prevents_history_read(self):
        client = FakeClient([message(1)])
        client.on_entity = lambda: self.source["plan"].update(version=2)
        found = self.collect(client)
        self.assertEqual(found["posts"], [])
        self.assertEqual(client.next_calls, 0)
        self.assertEqual(found["coverage"][0]["reason"], "selection_changed")

    def test_flood_wait_stops_without_retry_and_blocks_second_collect(self):
        client = FakeClient()
        client.error = reader.FloodWait(60)
        first = self.collect(client)
        self.assertEqual(first["coverage"][0]["reason"], "FloodWait")
        self.assertEqual(self.collect(client)["reason"], "flood_wait")
        self.assertEqual(client.entity_calls, 1)

    def test_native_telethon_flood_wait_is_recognized_without_error_text(self):
        class FloodWaitError(Exception):
            seconds = 30
        client = FakeClient()
        client.error = FloodWaitError("sensitive error content must not be returned")
        found = self.collect(client)
        self.assertEqual(found["coverage"][0]["reason"], "FloodWaitError")
        self.assertNotIn("sensitive", str(found))
        self.assertEqual(self.collect(client)["reason"], "flood_wait")

    def test_personal_user_with_group_id_is_never_iterated(self):
        self.source["plan"]["sources"] = [{"id": "17", "kind": "group", "peer_type": "channel", "title": "Группа"}]
        client = FakeClient([message(1)], entity=SimpleNamespace(id=17, broadcast=False, bot=False))
        found = self.collect(client)
        self.assertEqual(found["coverage"][0]["reason"], "not_the_qualified_group")
        self.assertEqual(client.iter_calls, [])

    def test_explicit_user_payload_is_not_ingested_as_group(self):
        self.source["plan"]["sources"] = [{"id": "17", "kind": "group", "peer_type": "channel", "title": "Группа"}]
        payload = post(broadcast=False)
        payload["peer"]["kind"] = "user"
        self.assertEqual(self.ingest([payload])["saved"], 0)
        self.assertEqual(self.db.durable, [])

    def test_model_permission_is_bound_to_exact_selected_source(self):
        self.source["rights"].update(infer=True, external_model=True)
        self.assertTrue(reader.model_may_quote("telegram:канал:17:1"))
        self.assertTrue(reader.model_may_quote("telegram:канал:17:1:правка"))
        self.assertFalse(reader.model_may_quote("telegram:канал:18:1"))
        self.assertFalse(reader.model_may_quote("telegram:группа:17:1"))
        self.assertFalse(reader.model_may_quote("telegram:канал:17"))
        self.source["plan"]["sources"] = []
        self.assertFalse(reader.model_may_quote("telegram:канал:17:1"))

    def test_model_permission_does_not_survive_consent_or_infer_revocation(self):
        self.source["rights"].update(infer=True, external_model=True)
        self.source["consent"] = False
        self.assertFalse(reader.model_may_quote("telegram:канал:17:1"))
        self.source["consent"] = True
        self.source["rights"]["infer"] = False
        self.assertFalse(reader.model_may_quote("telegram:канал:17:1"))

    def test_group_and_channel_same_numeric_id_remain_separate(self):
        self.source["plan"]["sources"].append({"id": "17", "kind": "group", "peer_type": "channel", "title": "Группа"})
        client = FakeClient([message(1)])
        def select_entity():
            client.entity = SimpleNamespace(id=17, broadcast=client.entity_calls == 1,
                                            megagroup=client.entity_calls != 1)
        client.on_entity = select_entity
        found = self.collect(client)
        self.assertEqual(len(found["posts"]), 2)
        self.assertEqual(self.ingest(found["posts"])["saved"], 2)
        self.assertEqual(set(self.source["cursors"]), {"broadcast:channel:17", "group:channel:17"})
        self.assertEqual({row[0] for row in self.db.durable}, {"telegram:канал:channel:17:1", "telegram:группа:channel:17:1"})

    def test_legacy_untyped_group_still_blocked_before_entity(self):
        self.source["plan"]["sources"] = [{"id": "17", "kind": "group", "title": "Группа"}]
        client = FakeClient([message(1)])
        found = self.collect(client)
        self.assertEqual(found["reason"], "selection_requires_reconfirmation")
        self.assertEqual(client.entity_calls, 0)
        self.assertEqual(client.iter_calls, [])
        self.assertEqual(self.db.durable, [])

    def test_personal_user_cannot_override_explicit_typed_group(self):
        self.source["plan"]["sources"] = [{"id": "17", "kind": "group", "peer_type": "channel", "title": "Группа"}]
        client = FakeClient([message(1)], entity=SimpleNamespace(id=17, broadcast=False, bot=False))
        found = self.collect(client)
        self.assertEqual(found["coverage"][0]["reason"], "not_the_qualified_group")
        self.assertEqual(client.iter_calls, [])
        self.assertEqual(self.db.durable, [])

    def test_sdk_iterator_signature_supports_selected_ready_mechanism(self):
        import inspect
        from telethon import TelegramClient
        parameters = inspect.signature(TelegramClient.iter_messages).parameters
        self.assertTrue({"min_id", "reverse", "offset_date"} <= set(parameters))

    def test_desktop_vault_presence_is_not_live_read_evidence(self):
        from uchenik import telegram_face
        with patch.object(telegram_face, "public_status", return_value={"revoked": False}), \
             patch.object(telegram_face, "bot_public", return_value={}), \
             patch.object(telegram_face, "reminders_public", return_value=[]), \
             patch.object(telegram_face, "desktop_ready", return_value=True):
            found = telegram_face.status()
        self.assertTrue(found["desktop"])
        self.assertFalse(found["live"])
        self.assertIn("ещё не проверены", found["note"])


if __name__ == "__main__":
    unittest.main()
