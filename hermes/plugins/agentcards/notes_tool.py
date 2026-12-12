"""agentcards – the ``notes`` tool (Delve J2, D-71): the user's notes, as the agent sees them.

The notes live in the Delve app and the backend (delve-backend J1). The backend mirrors the
live ones into ``DELVE_NOTES_DIR`` (``/var/lib/delve-notes``, 2750 ``delve:agent``):
``folders.md`` (every folder with its id, kind and notes) and ``notes/<id>.md`` (a front
matter, then the text; ``- [ ]`` / ``- [x]`` lines are checklist items). This tool reads
them - ``folders``, ``search``, ``read`` - and writes what the agent does as one JSON line
in ``notes.jsonl`` beside the card events (``~agent/.hermes/cards/``, which the backend
reads through its read-only mount): ``create``, ``append``, ``check``, ``move``. The backend
applies each line once, as "agent"; the mirror shows it a few seconds later.

What it cannot do, on purpose: delete a note, change what is written in one, make or
delete a folder. Every write is an addition or can be undone in the app. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import secrets
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any

try:  # inside the plugin package
    from . import store
except ImportError:  # tests: the directory is on sys.path
    import store  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

EVENT_VERSION = 1
TITLE_MAX = 200
TEXT_MAX = 16_000  # characters; a line stays under the backend's 64 KB
ITEMS_MAX = 50
ITEM_MAX = 500
LINE_MAX = 64 * 1024
LIST_MAX = 40  # notes per folder in `folders`
SEARCH_MAX = 10
READ_MAX = 12_000  # characters of a note's text in `read`
RECENT_S = 120  # a note this tool made is known before the mirror has it

FOLDERS_FILE = "folders.md"
NOTES_SUBDIR = "notes"

_ITEM = re.compile(r"^(\s*)- \[( |x|X)\] (.*)$")
_HEAD = re.compile(r"^## (.*) \((notes|checklist)(, default)?\) - folder_id ([0-9a-f-]{36})$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

NOTES_SCHEMA = {
    "name": "notes",
    "description": (
        "The user's NOTES - their own notes in the Delve app, synced with their phone. "
        "Read: 'folders' (every folder with its notes), 'search' (words in titles and texts, "
        "accents and case aside; give 'query'), 'read' (one note's whole text: 'note_id'). "
        "Write, only when the user asks ('írd fel', 'jegyezd fel', 'tedd a listára', 'pipáld "
        "ki'): 'create' (a new note: 'text' and/or 'items', optional 'title'; 'folder_id' from "
        "'folders', none = the default folder 'Notes'; in a checklist folder every note is a "
        "task, so make one note per task), 'append' (add 'text' and/or checklist 'items' at "
        "the end of 'note_id'), 'check' (tick - or with checked=false untick - the checklist "
        "item 'item' of 'note_id'; without 'item': the task itself, in a checklist folder), "
        "'move' ('note_id' into 'folder_id'). You cannot delete notes, change what is written "
        "in them, or create or delete folders: tell the user to do that in the app. Look a "
        "note up with 'search' or 'folders' before saying it does not exist. A change "
        "reaches the phone within seconds."),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["folders", "search", "read", "create", "append", "check",
                                "move"]},
            "query": {"type": "string", "description": "search: the words to look for"},
            "note_id": {"type": "string", "description": "the note (from folders or search)"},
            "folder_id": {"type": "string", "description": "the folder (from folders)"},
            "title": {"type": "string", "description": "create: a short title (optional)"},
            "text": {"type": "string", "description": "create / append: plain text"},
            "items": {"type": "array", "items": {"type": "string"},
                      "description": "create / append: checklist items, one each"},
            "item": {"type": "string",
                     "description": "check: the item's text (as in read)"},
            "checked": {"type": "boolean", "description": "check: false to untick"},
        },
        "required": ["action"],
    },
}


class NotesToolError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _ok(**kw: Any) -> str:
    return json.dumps({"success": True, **kw}, ensure_ascii=False)


def _fail(code: str, **kw: Any) -> str:
    return json.dumps({"success": False, "error": code, **kw}, ensure_ascii=False)


def fold(text: str) -> str:
    """For matching: no accents, no case, single spaces ("Háló" = "halo")."""
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(bare.casefold().split())


def uuid7() -> str:
    """A time-ordered id (version 7), as the app makes them."""
    value = (int(time.time() * 1000) & ((1 << 48) - 1)) << 80 | secrets.randbits(80)
    value = (value & ~(0xF << 76)) | (0x7 << 76)
    value = (value & ~(0x3 << 62)) | (0x2 << 62)
    return str(uuid.UUID(int=value))


def default_notes_dir() -> Path:
    return Path(os.environ.get("DELVE_NOTES_DIR") or "/var/lib/delve-notes")


def default_events_path() -> Path:
    return store.default_events_path().with_name("notes.jsonl")


# --- the mirror ---------------------------------------------------------------------------


def parse_note(text: str) -> dict[str, Any]:
    """`notes/<id>.md`: the front matter's keys, and the text as `body`."""
    meta: dict[str, Any] = {}
    body = text
    if text.startswith("---\n"):
        head, sep, rest = text[4:].partition("\n---\n")
        if sep:
            for line in head.split("\n"):
                key, colon, value = line.partition(":")
                if colon:
                    meta[key.strip()] = value.strip()
            body = rest
    meta["body"] = body.removesuffix("\n")
    meta["done"] = meta.get("done") == "yes"
    meta["pinned"] = meta.get("pinned") == "yes"
    return meta


def parse_folders(text: str) -> list[dict[str, Any]]:
    """The folders of `folders.md`, in its order."""
    out = []
    for line in text.split("\n"):
        m = _HEAD.match(line)
        if m:
            out.append({"folder_id": m.group(4), "name": m.group(1), "kind": m.group(2),
                        "default": bool(m.group(3))})
    return out


def items_of(body: str) -> list[dict[str, Any]]:
    """The checklist items of a text, with their line and whether they are ticked."""
    return [{"line": i, "text": m.group(3), "checked": m.group(2) != " "}
            for i, ln in enumerate(body.split("\n")) if (m := _ITEM.match(ln))]


def label(note: dict[str, Any]) -> str:
    if note.get("title"):
        return note["title"]
    for ln in note.get("body", "").split("\n"):
        if ln.strip():
            m = _ITEM.match(ln)
            return (m.group(3) if m else ln.strip())[:80]
    return "(empty)"


def find_item(body: str, item: str) -> dict[str, Any] | None:
    """The one item whose text is `item` (accents and case aside), else the one that
    contains it; None when there is none or more than one."""
    want = fold(item)
    items = items_of(body)
    exact = [i for i in items if fold(i["text"]) == want]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    partial = [i for i in items if want and want in fold(i["text"])]
    return partial[0] if len(partial) == 1 else None


class Notes:
    """The tool. `notes_dir` and `events_path` are the tests'."""

    def __init__(self, notes_dir: Path | None = None, events_path: Path | None = None) -> None:
        self.notes_dir = notes_dir or default_notes_dir()
        self.events_path = events_path or default_events_path()
        self._recent: dict[str, tuple[float, str]] = {}  # note_id -> (time, folder_id)

    # reading

    def _folders(self) -> list[dict[str, Any]]:
        try:
            text = (self.notes_dir / FOLDERS_FILE).read_text(encoding="utf-8")
        except OSError as exc:
            raise NotesToolError(
                "notes_unavailable", "the notes are not readable here (no mirror yet?)") from exc
        return parse_folders(text)

    def _notes(self) -> list[dict[str, Any]]:
        out = []
        try:
            paths = sorted((self.notes_dir / NOTES_SUBDIR).glob("*.md"))
        except OSError:
            return out
        for path in paths:
            try:
                note = parse_note(path.read_text(encoding="utf-8"))
            except OSError:
                continue
            note.setdefault("id", path.stem)
            out.append(note)
        return out

    def _note(self, note_id: str) -> dict[str, Any] | None:
        if not _UUID.match(note_id or ""):
            raise NotesToolError("invalid_note_id", "note_id: a note's id from folders or search")
        try:
            text = (self.notes_dir / NOTES_SUBDIR / f"{note_id.lower()}.md").read_text(
                encoding="utf-8")
        except OSError:
            return None
        return parse_note(text)

    def _known(self, note_id: str) -> dict[str, Any]:
        note = self._note(note_id)
        if note is not None:
            return note
        made = self._recent.get(note_id.lower())
        if made and time.time() - made[0] < RECENT_S:
            return {"id": note_id, "folder_id": made[1], "body": "", "recent": True}
        raise NotesToolError("no_such_note", "no live note has that id; look it up with search")

    def _folder(self, folder_id: str | None) -> dict[str, Any] | None:
        if not folder_id:
            return None
        for f in self._folders():
            if f["folder_id"] == folder_id.lower():
                return f
        raise NotesToolError("no_such_folder", "no such folder; folders lists them "
                             "(creating folders is for the user, in the app)")

    def folders(self, _args: dict[str, Any]) -> str:
        folders = self._folders()
        by_folder: dict[str, list[dict[str, Any]]] = {}
        for n in sorted(self._notes(), key=lambda n: n.get("updated", ""), reverse=True):
            by_folder.setdefault(n.get("folder_id", ""), []).append(n)
        out = []
        for f in folders:
            own = by_folder.get(f["folder_id"], [])
            notes = [{"note_id": n["id"], "title": label(n), "pinned": n["pinned"],
                      "updated": n.get("updated"),
                      **({"done": n["done"]} if f["kind"] == "checklist" else {}),
                      **({"open_items": sum(not i["checked"] for i in items_of(n["body"]))}
                         if f["kind"] == "notes" and items_of(n["body"]) else {})}
                     for n in own[:LIST_MAX]]
            out.append({**f, "count": len(own), "notes": notes,
                        **({"more": len(own) - LIST_MAX} if len(own) > LIST_MAX else {})})
        return _ok(folders=out)

    def search(self, args: dict[str, Any]) -> str:
        query = str(args.get("query") or "").strip()
        words = fold(query).split()
        if not words:
            raise NotesToolError("query_required", "search needs 'query'")
        names = {f["folder_id"]: f["name"] for f in self._folders()}
        hits = []
        for n in self._notes():
            folder = names.get(n.get("folder_id", ""), "")
            hay = fold(" ".join([n.get("title", ""), n["body"], folder]))
            if not all(w in hay for w in words):
                continue
            line = next((ln.strip() for ln in n["body"].split("\n")
                         if any(w in fold(ln) for w in words)), "")
            score = sum(w in fold(n.get("title", "")) for w in words)
            hits.append((score, n.get("updated", ""), {
                "note_id": n["id"], "title": label(n), "folder": folder,
                "folder_id": n.get("folder_id"), "line": line[:200], "updated": n.get("updated"),
                "done": n["done"]}))
        hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
        return _ok(query=query, count=len(hits), notes=[h[2] for h in hits[:SEARCH_MAX]])

    def read(self, args: dict[str, Any]) -> str:
        note_id = str(args.get("note_id") or "")
        note = self._note(note_id)
        if note is None:
            raise NotesToolError("no_such_note", "no live note has that id")
        body = note["body"]
        return _ok(note_id=note.get("id", note_id), title=note.get("title", ""),
                   folder=note.get("folder"), folder_id=note.get("folder_id"),
                   kind=note.get("kind"), done=note["done"], pinned=note["pinned"],
                   updated=note.get("updated"), by=note.get("by"),
                   text=body[:READ_MAX], cut=len(body) > READ_MAX, items=items_of(body))

    # writing

    def _write(self, op: str, note_id: str, **fields: Any) -> dict[str, Any]:
        ev = {"v": EVENT_VERSION, "id": uuid.uuid4().hex,
              "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "op": op, "note_id": note_id, **fields}
        store.append_event(ev, self.events_path, max_line=LINE_MAX)
        logger.info("notes: %s %s", op, note_id)
        return ev

    @staticmethod
    def _text(args: dict[str, Any]) -> str:
        text = args.get("text") or ""
        if not isinstance(text, str):
            raise NotesToolError("invalid_text", "text: a string")
        if len(text) > TEXT_MAX:
            raise NotesToolError("too_long", f"text: at most {TEXT_MAX} characters")
        return text.strip("\n")

    @staticmethod
    def _items(args: dict[str, Any]) -> list[str]:
        items = args.get("items") or []
        if not isinstance(items, list) or len(items) > ITEMS_MAX:
            raise NotesToolError("invalid_items", f"items: a list of at most {ITEMS_MAX} strings")
        out = []
        for item in items:
            if not isinstance(item, str):
                raise NotesToolError("invalid_items", "items: strings")
            clean = " ".join(item.split())[:ITEM_MAX]
            if clean:
                out.append(clean)
        return out

    def create(self, args: dict[str, Any]) -> str:
        folder = self._folder(args.get("folder_id"))
        title = " ".join(str(args.get("title") or "").split())[:TITLE_MAX]
        text, items = self._text(args), self._items(args)
        if not (text.strip() or items or title):
            raise NotesToolError("empty", "create needs text, items or a title")
        body = "\n".join(p for p in (text, "\n".join(f"- [ ] {i}" for i in items)) if p)
        note_id = uuid7()
        self._write("create", note_id, folder_id=folder["folder_id"] if folder else None,
                    title=title, body=body)
        self._recent[note_id] = (time.time(), folder["folder_id"] if folder else "")
        return _ok(note_id=note_id, folder=folder["name"] if folder else "Notes (default)",
                   note="It reaches the phone and the notes files within seconds.")

    def append(self, args: dict[str, Any]) -> str:
        note_id = str(args.get("note_id") or "")
        self._known(note_id)
        text, items = self._text(args), self._items(args)
        if not (text.strip() or items):
            raise NotesToolError("empty", "append needs text or items")
        self._write("append", note_id.lower(), text=text, items=items)
        return _ok(note_id=note_id, appended_items=len(items), appended_text=bool(text.strip()))

    def check(self, args: dict[str, Any]) -> str:
        note_id = str(args.get("note_id") or "")
        note = self._known(note_id)
        checked = args.get("checked", True)
        if not isinstance(checked, bool):
            raise NotesToolError("invalid_checked", "checked: true or false")
        item = args.get("item")
        if item is None or not str(item).strip():
            if note.get("kind") not in (None, "checklist"):
                raise NotesToolError(
                    "item_required", "this note is not a task; give the item to tick")
            self._write("check", note_id.lower(), checked=checked)
            return _ok(note_id=note_id, task_done=checked)
        found = find_item(note["body"], str(item))
        if found is None:
            open_items = [i["text"] for i in items_of(note["body"])][:30]
            raise NotesToolError("no_such_item", f"no single item matches; the items: {open_items}")
        self._write("check", note_id.lower(), item=found["text"], line=found["line"],
                    checked=checked)
        return _ok(note_id=note_id, item=found["text"], checked=checked)

    def move(self, args: dict[str, Any]) -> str:
        note_id = str(args.get("note_id") or "")
        note = self._known(note_id)
        folder = self._folder(args.get("folder_id"))
        if folder is None:
            raise NotesToolError("folder_required", "move needs folder_id (from folders)")
        if note.get("folder_id") == folder["folder_id"]:
            return _ok(note_id=note_id, folder=folder["name"], moved=False)
        self._write("move", note_id.lower(), folder_id=folder["folder_id"])
        return _ok(note_id=note_id, folder=folder["name"], moved=True)

    def handle(self, args: dict[str, Any], **_kw: Any) -> str:
        args = dict(args or {})
        action = args.pop("action", None)
        fn = {"folders": self.folders, "search": self.search, "read": self.read,
              "create": self.create, "append": self.append, "check": self.check,
              "move": self.move}.get(action or "")
        if fn is None:
            return _fail("unknown_action")
        try:
            return fn(args)
        except NotesToolError as exc:
            return _fail(exc.code, message=str(exc)[:600])
        except (OSError, ValueError) as exc:
            logger.exception("notes %s failed", action)
            return _fail("store_failed", message=f"{type(exc).__name__}: {exc}"[:300])
        except Exception as exc:  # noqa: BLE001 - a tool must answer, not crash the turn
            logger.exception("notes %s failed", action)
            return _fail("internal_error", message=f"{type(exc).__name__}: {exc}"[:300])
