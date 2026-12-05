import json
import tempfile
import time
import unittest
from pathlib import Path

import test_cognition as samples
from astrbot_plugin_self_cognition.cognition import parse_reflection, digest, living_context
from astrbot_plugin_self_cognition.memory import Memory
from astrbot_plugin_self_cognition.relationships import matching_relationships
from astrbot_plugin_self_cognition.store import Store


class RelationshipTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "memory.sqlite3"
        self.store = Store(self.path)
        self.store.ensure_scope("room", "test:GroupMessage:123", "friend")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def remember(self, key, words, labels, ended=()):
        job = {
            "id": key,
            "scope": "room",
            "generation": 0,
            "actor": "user:narrator",
            "name": "小林",
            "origin": "test:GroupMessage:123",
            "source_kind": "dialogue",
            "human": words,
            "reply": "原来如此。",
        }
        self.store.enqueue(job)
        data = {
            "relations": [
                {
                    "source": "小明",
                    "target": "小红",
                    "labels": labels,
                    "ended_labels": list(ended),
                    "evidence": words,
                    "description": words,
                }
            ]
        }
        self.assertTrue(self.store.apply(job, parse_reflection(json.dumps(data, ensure_ascii=False), words)))

    def test_people_can_have_multiple_independent_relationship_tags(self):
        self.remember("one", "小明和小红既是同事，也是朋友，还很信任对方。", ["同事", "朋友", "互相信任"])
        data = self.store.dashboard("room")
        self.assertEqual({r["label"] for r in data["relations"]}, {"同事", "朋友", "互相信任"})
        self.assertEqual({r["source"] for r in data["relations"]}, {"named:" + digest("小明")[:24]})
        self.assertEqual({r["target"] for r in data["relations"]}, {"named:" + digest("小红")[:24]})
        self.assertEqual({r["reporter"] for r in data["relations"]}, {"user:narrator"})

    def test_adding_a_tag_does_not_replace_any_other_tag(self):
        self.remember("one", "小明和小红是朋友。", ["朋友"])
        self.remember("two", "小明和小红现在也成了同事。", ["同事"])
        self.assertEqual({r["label"] for r in self.store.context("room")["relations"]}, {"朋友", "同事"})

    def test_ending_one_tag_keeps_others_and_its_history(self):
        self.remember("one", "小明和小红是朋友也是同事。", ["朋友", "同事"])
        self.remember("two", "小明离职了，他和小红不再是同事，但还是朋友。", ["朋友"], ["同事"])
        data = self.store.dashboard("room")
        self.assertEqual({r["label"]: r["status"] for r in data["relations"]}, {"朋友": "current", "同事": "ended"})
        self.assertEqual({r["status"] for r in data["relation_history"] if r["label"] == "同事"}, {"current", "ended"})

    def test_old_pair_graph_migrates_without_losing_its_relation(self):
        self.remember("one", "小明和小红是朋友。", ["朋友"])
        with self.store.db:
            self.store.db.execute("ALTER TABLE relations RENAME TO latest_relations")
            self.store.db.execute(
                "CREATE TABLE relations(scope TEXT,source TEXT,target TEXT,label TEXT,evidence TEXT,confidence REAL,updated REAL,PRIMARY KEY(scope,source,target))"
            )
            self.store.db.execute(
                "INSERT INTO relations SELECT scope,source,target,label,evidence,confidence,updated FROM latest_relations"
            )
            self.store.db.execute("DROP TABLE latest_relations")
        self.store.close()
        self.store = Store(self.path)
        self.remember("two", "小明和小红现在也是同事。", ["同事"])
        self.assertEqual({r["label"] for r in self.store.context("room")["relations"]}, {"朋友", "同事"})

    def test_relevant_people_are_recalled_before_recent_unrelated_relations(self):
        self.remember("one", "小明和小红是朋友。", ["朋友"])
        for i in range(20):
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO relations VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "room",
                        "other" + str(i),
                        "another" + str(i),
                        "同学",
                        "其他人的事",
                        0.8,
                        time.time() + 10,
                        "current",
                        "",
                        "",
                    ),
                )
        state, view = self.store.read_view("room")
        cache = Memory(self.store)
        cache.states["room"], cache.views["room"] = state, view
        recalled = cache.recall("room", "user:narrator", "小红与小明最近怎么样？")
        self.assertEqual(recalled["relations"][0]["label"], "朋友")
        lines = living_context(recalled, "小林")
        self.assertIn("小明", lines[0])
        self.assertIn("小红", lines[0])
        self.assertIn("小林提到", lines[0])

    def test_legacy_single_label_still_parses(self):
        parsed = parse_reflection(json.dumps(samples.reflection(), ensure_ascii=False), samples.HUMAN)
        self.assertEqual(parsed["relations"][0]["label"], "同事")

    def record(self, scope, actor, words, output, key, captured=None):
        state = self.store.scope(scope)
        job = dict(id=key, scope=scope, generation=state["generation"], actor=actor, name=actor,
                   origin=state["origin"], source_kind="dialogue", human=words, reply="", captured=captured or time.time())
        self.assertTrue(self.store.capture(job))
        known = self.store.dashboard(scope)["entities"]
        result = parse_reflection(json.dumps(output, ensure_ascii=False), words, known_entities=known)
        self.assertTrue(self.store.apply(job, result))

    def cached(self):
        cache = Memory(self.store)
        for state in self.store.scopes():
            scope = state["id"]
            cache.states[scope], cache.views[scope] = self.store.read_view(scope)
        return cache

    def test_private_chats_share_a_friendship_and_its_correction_without_copying_quotes(self):
        for scope in ("alice", "bob", "same-name"):
            self.store.ensure_scope(scope, "test:FriendMessage:" + scope, "friend")
        self.store.ensure_scope("other-persona", "test:FriendMessage:bob", "different")
        words = "我叫林夏。周宁是我的朋友，我们聊过一件私事。"
        self.record("alice", "user:alice", words, {
            "identities": [{"entity": "$speaker", "name": "林夏", "evidence": "我叫林夏"}],
            "relations": [{"source": "$speaker", "target": "周宁", "labels": ["朋友"],
                           "evidence": "周宁是我的朋友", "description": "这里涉及一件私事"}],
            "portrait": {"impression": "有些私事只在这里聊过"},
        }, "alice")
        self.record("bob", "user:bob", "我叫周宁。", {
            "identities": [{"entity": "$speaker", "name": "周宁", "evidence": "我叫周宁"}],
        }, "bob")
        cache = self.cached()
        recalled = cache.recall("bob", "user:bob", "你知道我跟林夏是什么关系吗？", conversation=True)
        row, = recalled["relations"]
        self.assertEqual({row["source"], row["target"]}, {"user:alice", "user:bob"})
        self.assertEqual(row["label"], "朋友")
        self.assertTrue(row["mutual"])
        self.assertEqual(row["evidence"], "")
        self.assertNotIn("私事", " ".join(living_context(recalled, "周宁")))
        self.assertEqual(cache.recall("bob", "user:bob", "今天吃什么？", conversation=True)["relations"], [])
        private = cache.recall("other-persona", "user:bob", "林夏是朋友吗？", conversation=True)
        self.assertEqual(private["relations"], [])
        self.record("room", "user:alice", "我之前说错了，我跟周宁从来不是朋友。", {
            "relations": [{"source": "周宁", "target": "$speaker", "retracted_labels": ["朋友"],
                           "evidence": "我跟周宁从来不是朋友"}],
        }, "correction")
        cache = self.cached()
        correction, = cache.recall("bob", "user:bob", "我和林夏是什么关系？", conversation=True)["relations"]
        self.assertEqual(correction["status"], "retracted")
        self.assertFalse(correction["disputed"])
        self.assertEqual(correction["scope_count"], 2)
        self.record("same-name", "user:other", "我叫周宁。", {
            "identities": [{"entity": "$speaker", "name": "周宁", "evidence": "我叫周宁"}],
        }, "homonym")
        cache = self.cached()
        merged = cache.relationship_network("bob")["relations"]
        self.assertFalse(any("user:bob" in {row["source"], row["target"]} for row in merged))

    def test_identity_reflection_uses_the_speaker_who_provided_the_evidence(self):
        turns = [
            {"human": "我来了。", "actor": "user:alice", "name": "林夏"},
            {"human": "我叫陈然，和小周是朋友。", "actor": "user:chen", "name": "账号"},
        ]
        words = "\n".join(turn["human"] for turn in turns)
        job = dict(id="scene", scope="room", origin="test:GroupMessage:123", generation=0,
                   actor="user:alice", name="林夏", human=words, reply="", turns=turns, source_kind="dialogue")
        self.store.enqueue(job)
        output = {
            "identities": [{"entity": "$speaker", "name": "陈然", "evidence": "我叫陈然"}],
            "relations": [{"source": "$speaker", "target": "小周", "label": "朋友", "evidence": "和小周是朋友"}],
            "people": [{"actor": "$speaker", "portrait": {"impression": "没有写明是谁的画像"}}],
        }
        self.assertTrue(self.store.apply(job, parse_reflection(json.dumps(output, ensure_ascii=False), words)))
        panel = self.store.dashboard("room")
        self.assertEqual(panel["portraits"]["user:chen"]["identity"]["name"], "陈然")
        self.assertNotIn("user:alice", panel["portraits"])
        edge, = panel["relations"]
        self.assertEqual(edge["source"], "user:chen")
        self.assertEqual(edge["reporter"], "user:chen")

    def test_explicit_name_uses_the_longest_match_and_excludes_unrelated_friends(self):
        network = {"entities": [
            {"id": "alice", "name": "林夏"}, {"id": "bob", "name": "小红"},
            {"id": "carol", "name": "小红豆"}, {"id": "dave", "name": "Sam"},
        ], "relations": [
            {"source": "alice", "target": who, "shared": True, "status": "current", "label": "朋友", "updated": 1}
            for who in ("bob", "carol", "dave")
        ]}
        rows = matching_relationships(network, "alice", "我跟小红豆什么关系？")
        self.assertEqual([row["target"] for row in rows], ["carol"])
        self.assertEqual(matching_relationships(network, "alice", "Samsung",), [])
        network["entities"].append({"id": "another", "name": "小红"})
        self.assertEqual(matching_relationships(network, "alice", "我跟小红什么关系？"), [])

    def test_late_older_reflection_cannot_revive_a_friendship_or_old_name(self):
        self.store.ensure_scope("alice", "test:FriendMessage:alice", "friend")
        corrected = "我跟陈然已经不是朋友了，别叫我小林，叫我林夏。"
        self.record("alice", "user:alice", corrected, {
            "relations": [{"source": "$speaker", "target": "陈然", "ended_labels": ["朋友"], "evidence": corrected}],
            "identities": [{"entity": "$speaker", "preferred_name": "林夏", "remove_names": ["小林"], "evidence": corrected}],
        }, "new", captured=200)
        old = "我跟陈然是朋友，叫我小林。"
        self.record("alice", "user:alice", old, {
            "relations": [{"source": "$speaker", "target": "陈然", "label": "朋友", "evidence": old}],
            "identities": [{"entity": "$speaker", "preferred_name": "小林", "evidence": old}],
        }, "late", captured=100)
        panel = self.store.dashboard("alice")
        self.assertEqual(panel["relations"][0]["status"], "ended")
        self.assertEqual(panel["portraits"]["user:alice"]["identity"]["preferred_name"], "林夏")
        person = next(person for person in panel["entities"] if person["id"] == "user:alice")
        self.assertNotIn("小林", person["aliases"])

    def test_later_firsthand_ending_is_a_change_and_outside_speculation_does_not_restore_it(self):
        for actor in ("alice", "bob"):
            words = "我叫" + ("林夏" if actor == "alice" else "陈然") + "。"
            self.record("room", "user:" + actor, words, {
                "identities": [{"entity": "$speaker", "name": words[2:-1], "evidence": words}],
            }, actor, captured=100)
        self.record("room", "user:alice", "陈然是我的朋友。", {
            "relations": [{"source": "$speaker", "target": "陈然", "label": "朋友", "evidence": "陈然是我的朋友"}],
        }, "first", captured=200)
        self.record("room", "user:bob", "林夏和我已经不是朋友了。", {
            "relations": [{"source": "林夏", "target": "$speaker", "ended_labels": ["朋友"], "evidence": "已经不是朋友了"}],
        }, "end", captured=300)
        self.record("room", "user:other", "林夏和陈然还是朋友吧。", {
            "relations": [{"source": "林夏", "target": "陈然", "label": "朋友", "evidence": "还是朋友吧"}],
        }, "guess", captured=400)
        local, = self.store.dashboard("room")["relations"]
        graph, = self.cached().relationship_network("room")["relations"]
        for edge in (local, graph):
            self.assertEqual(edge["status"], "ended")
            self.assertEqual(edge["reporter"], "user:bob")
            self.assertFalse(edge["disputed"])
