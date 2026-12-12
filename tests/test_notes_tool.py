"""The notes tool offline tests (Delve J2, D-71): reading the backend's mirror (the files in
tests/fixtures/notes were written by delve-backend's own writer, invented notes), the
events it appends for the backend (create, append, check, move), what it refuses (no
delete, no rewrite, no folder; unknown notes, folders and items), the store's longer line.
Exit 0 = all OK.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PLUGIN = os.path.join(ROOT, "hermes", "plugins", "agentcards")
sys.path.insert(0, PLUGIN)
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="notes-test-home-")
import notes_tool  # noqa: E402
import store  # noqa: E402

FIXTURE = Path(ROOT) / "tests" / "fixtures" / "notes"
DEFAULT = "00000000-0000-0000-0000-000000000001"
SHOP = "018f0000-0000-7000-8000-00000000a001"
BOAT = "018f0000-0000-7000-8000-00000000a002"
IDEAS, MILK, BREAD, SEASON, FEE = (f"018f0000-0000-7000-8000-00000000b00{i}" for i in range(1, 6))


class NotesToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="notes-test-"))
        self.mirror = self.tmp / "mirror"
        shutil.copytree(FIXTURE, self.mirror)
        self.events = self.tmp / "cards" / "notes.jsonl"
        self.tool = notes_tool.Notes(self.mirror, self.events)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, **args) -> dict:
        return json.loads(self.tool.handle(args))

    def written(self) -> list[dict]:
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text(encoding="utf-8").splitlines()]

    # --- reading

    def test_folders_in_the_mirrors_order_with_their_notes(self) -> None:
        out = self.call(action="folders")
        self.assertTrue(out["success"])
        names = [(f["name"], f["kind"], f["default"], f["count"]) for f in out["folders"]]
        self.assertEqual(names, [("Notes", "notes", True, 1), ("Bevásárlás", "checklist", False, 2),
                                 ("Hajó (Minta)", "notes", False, 2)])
        shop = out["folders"][1]["notes"]
        self.assertEqual([(n["title"], n["done"]) for n in shop], [("Tej", False), ("Kenyér", True)])
        boat = out["folders"][2]["notes"]
        self.assertEqual(boat[0]["title"], "Szezon előtt")
        self.assertEqual(boat[0]["open_items"], 3)
        self.assertNotIn("open_items", boat[1])
        self.assertTrue(out["folders"][0]["notes"][0]["pinned"])

    def test_search_without_accents_and_case(self) -> None:
        out = self.call(action="search", query="kotel")
        self.assertEqual([n["note_id"] for n in out["notes"]], [SEASON])
        self.assertEqual(out["notes"][0]["line"], "- [ ] Új kötél (8 mm)")
        self.assertEqual(out["notes"][0]["folder"], "Hajó (Minta)")
        # every word must be there; the folder's name counts
        self.assertEqual(self.call(action="search", query="hajo kikotodij")["count"], 1)
        self.assertEqual(self.call(action="search", query="tej kenyer")["count"], 0)
        self.assertFalse(self.call(action="search", query="  ")["success"])

    def test_read_a_note_with_its_items(self) -> None:
        out = self.call(action="read", note_id=SEASON)
        self.assertEqual((out["title"], out["folder"], out["kind"]), ("Szezon előtt", "Hajó (Minta)", "notes"))
        self.assertEqual(out["items"][2], {"line": 2, "text": "Új kötél (8 mm)", "checked": False})
        self.assertEqual(out["items"][1]["checked"], True)
        fee = self.call(action="read", note_id=FEE)
        self.assertEqual(fee["text"], "Kikötődíj: március 31.\n---\nnem front matter vonal")
        ideas = self.call(action="read", note_id=IDEAS)
        self.assertIn("title: nem front matter", ideas["text"])
        self.assertEqual(self.call(action="read", note_id=str(uuid.uuid4()))["error"], "no_such_note")
        self.assertEqual(self.call(action="read", note_id="../x")["error"], "invalid_note_id")

    def test_no_mirror(self) -> None:
        tool = notes_tool.Notes(self.tmp / "none", self.events)
        out = json.loads(tool.handle({"action": "folders"}))
        self.assertEqual(out["error"], "notes_unavailable")

    # --- writing

    def test_create(self) -> None:
        out = self.call(action="create", title="Bolt", text="szombat", items=["tej", " ", "kenyér"])
        self.assertTrue(out["success"])
        self.assertEqual(uuid.UUID(out["note_id"]).version, 7)
        self.assertEqual(out["folder"], "Notes (default)")
        (ev,) = self.written()
        self.assertEqual((ev["v"], ev["op"], ev["note_id"], ev["folder_id"]), (1, "create", out["note_id"], None))
        self.assertEqual(ev["body"], "szombat\n- [ ] tej\n- [ ] kenyér")
        self.assertEqual(len(ev["id"]), 32)
        out = self.call(action="create", text="Tej", folder_id=SHOP.upper())
        self.assertEqual(out["folder"], "Bevásárlás")
        self.assertEqual(self.written()[1]["folder_id"], SHOP)
        self.assertEqual(self.call(action="create", text="x", folder_id=str(uuid.uuid4()))["error"], "no_such_folder")
        self.assertEqual(self.call(action="create", text=" \n")["error"], "empty")
        self.assertEqual(self.call(action="create", text="x" * (notes_tool.TEXT_MAX + 1))["error"], "too_long")
        self.assertEqual(self.call(action="create", items="tej")["error"], "invalid_items")
        self.assertEqual(len(self.written()), 2)

    def test_append_to_a_note_or_one_just_made(self) -> None:
        out = self.call(action="append", note_id=SEASON, items=["festék"], text="Ár: 20e")
        self.assertTrue(out["success"])
        ev = self.written()[-1]
        self.assertEqual((ev["op"], ev["note_id"], ev["text"], ev["items"]), ("append", SEASON, "Ár: 20e", ["festék"]))
        self.assertEqual(self.call(action="append", note_id=str(uuid.uuid4()), text="x")["error"], "no_such_note")
        made = self.call(action="create", text="új")["note_id"]  # not in the mirror yet
        self.assertTrue(self.call(action="append", note_id=made, items=["még"])["success"])
        self.assertEqual(self.call(action="append", note_id=SEASON)["error"], "empty")

    def test_check_an_item_by_its_text(self) -> None:
        out = self.call(action="check", note_id=SEASON, item="vitorla javitas")
        self.assertEqual((out["item"], out["checked"]), ("Vitorla javítás", True))
        ev = self.written()[-1]
        self.assertEqual((ev["op"], ev["item"], ev["line"], ev["checked"]), ("check", "Vitorla javítás", 0, True))
        # untick; a part of one item's text is enough
        self.call(action="check", note_id=SEASON, item="olaj", checked=False)
        self.assertEqual((self.written()[-1]["line"], self.written()[-1]["checked"]), (1, False))
        out = self.call(action="check", note_id=SEASON, item="kötél")  # two items say it
        self.assertEqual(out["error"], "no_such_item")
        self.assertIn("kötélfék", out["message"])
        self.assertEqual(self.call(action="check", note_id=SEASON)["error"], "item_required")
        self.assertEqual(self.call(action="check", note_id=SEASON, item="x", checked="yes")["error"], "invalid_checked")

    def test_check_a_task(self) -> None:
        out = self.call(action="check", note_id=MILK)
        self.assertEqual(out["task_done"], True)
        ev = self.written()[-1]
        self.assertEqual((ev["op"], ev["note_id"], ev["checked"]), ("check", MILK, True))
        self.assertNotIn("item", ev)

    def test_move(self) -> None:
        out = self.call(action="move", note_id=IDEAS, folder_id=BOAT)
        self.assertEqual((out["folder"], out["moved"]), ("Hajó (Minta)", True))
        self.assertEqual(self.written()[-1], {**self.written()[-1], "op": "move", "folder_id": BOAT})
        out = self.call(action="move", note_id=FEE, folder_id=BOAT)
        self.assertFalse(out["moved"])
        self.assertEqual(len(self.written()), 1)
        self.assertEqual(self.call(action="move", note_id=FEE)["error"], "folder_required")

    def test_what_the_tool_cannot_do(self) -> None:
        for action in ("delete", "rewrite", "create_folder", None):
            self.assertEqual(self.call(action=action, note_id=FEE)["error"], "unknown_action")
        self.assertNotIn("delete", notes_tool.NOTES_SCHEMA["parameters"]["properties"]["action"]["enum"])
        self.assertEqual(self.written(), [])

    def test_events_are_readable_by_the_backend(self) -> None:
        self.call(action="create", text="x" * 12_000)  # longer than a card's line
        mode = os.stat(self.events).st_mode & 0o777
        self.assertEqual(mode, 0o644)
        with self.assertRaises(ValueError):
            store.append_event({"x": "y" * 9000}, self.tmp / "cards.jsonl")  # cards keep 8 KB


if __name__ == "__main__":
    unittest.main(verbosity=1)
