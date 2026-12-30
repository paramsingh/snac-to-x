import tempfile
from contextlib import closing
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bridge

ACTOR = "https://example.test/me"
ID = ACTOR + "/p/123.456"


def note(**overrides):
    return {"type":"Note","id":ID,"attributedTo":ACTOR,
            "published":"2026-01-01T00:00:00Z","to":[bridge.PUBLIC],
            "content":"hello<br>world", "tag":[], "attachment":[], **overrides}


class BridgeTests(unittest.TestCase):
    def test_public_only(self):
        self.assertTrue(bridge.eligible(note(), ACTOR, ID))
        for change in ({"to":[]},{"to":[ACTOR+"/followers"],"cc":[bridge.PUBLIC]},
                       {"attributedTo":"https://other.test/me"},{"inReplyTo":ID},
                       {"sensitive":True},{"summary":"CW"},{"type":"Announce"}):
            self.assertFalse(bridge.eligible(note(**change), ACTOR, ID))

    def test_id_constraints(self):
        self.assertTrue(bridge.safe_note_id(ACTOR,ID))
        for bad in ("https://elsewhere.test/me/p/123.456",ID+"?x=y",
                    "http://example.test/me/p/123.456",ACTOR+"/admin",
                    ACTOR+"/p/123.456/../admin"):
            self.assertFalse(bridge.safe_note_id(ACTOR,bad))

    def test_render(self):
        self.assertEqual(bridge.render(note()),("hello\nworld","native"))
        self.assertEqual(bridge.render(note(content="hello @someone"))[0],None)
        self.assertEqual(bridge.render(note(tag=[{"type":"Mention"}]))[0],None)
        self.assertEqual(bridge.plain('<a href="https://example.test/">link</a>'),"link https://example.test/")
        result, kind = bridge.render(note(content="a long thought "*100))
        self.assertEqual(kind,"excerpt")
        self.assertTrue(result.endswith(ID))
        self.assertLessEqual(bridge.weighted_length(result),280)
        result,kind=bridge.render(note(content="photo",attachment=[{"type":"Image"}]))
        self.assertEqual(kind,"excerpt")
        self.assertTrue(result.endswith(ID))
        self.assertEqual(bridge.cost("plain tweet"),1.5)
        self.assertEqual(bridge.cost("a link example.com"),20)

    def test_duplicate_and_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            args = SimpleNamespace(state=Path(d),actor=ACTOR,feed=ACTOR+".rss",
                                   username="test",monthly_cap_cents=500,daily_max=3)
            (args.state/"tokens.json").touch()
            with closing(bridge.db_open(args.state)) as db:
                bridge.arm(args,db)
                with patch.object(bridge,"collect",return_value=([(time.time(),ID,"hello","native")],0)), \
                     patch.object(bridge,"access_token",return_value="mock"), \
                     patch.object(bridge,"post",return_value="123") as post:
                    bridge.run_live(args,db)
                    bridge.run_live(args,db)
                    self.assertEqual(post.call_count,1)
                second=ID+"7"
                with patch.object(bridge,"collect",return_value=([(time.time(),second,"hey","native")],0)), \
                     patch.object(bridge,"access_token",return_value="mock"), \
                     patch.object(bridge,"post",side_effect=TimeoutError) as post:
                    with self.assertRaises(TimeoutError): bridge.run_live(args,db)
                    with self.assertRaises(ValueError): bridge.run_live(args,db)
                    self.assertEqual(post.call_count,1)

    def test_cap_and_arm_required(self):
        with tempfile.TemporaryDirectory() as d:
            args=SimpleNamespace(state=Path(d),actor=ACTOR,feed=ACTOR+".rss",
                                 username="test",monthly_cap_cents=1,daily_max=3)
            with closing(bridge.db_open(args.state)) as db:
                with self.assertRaises(ValueError): bridge.run_live(args,db)
                (args.state/"tokens.json").touch()
                bridge.arm(args,db)
                with patch.object(bridge,"collect",return_value=([(time.time(),ID,"hello","native")],0)), \
                     patch.object(bridge,"access_token") as token, patch.object(bridge,"post") as post:
                    bridge.run_live(args,db)
                    token.assert_not_called()
                    post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
