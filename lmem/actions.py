"""What a person can do to their memory from the outside (lmem ui, or code).

The user is the authority on their own memory, but the rule "only dreaming writes the injected
layer" still holds: these actions change notes only. Notes the user rejects are queued in
state["user_invalidated"], and the next dream strips them from the wiki and MEMORY.md.

Every action is appended to actions.jsonl and committed to the store's git history, so the
note's trail in the UI shows who changed what, when and why.
"""

from __future__ import annotations

import json
import time

from .store import Note, Store, new_note_id, now_iso

ACTIVE = ("verified", "unverified")
INVALID = ("wrong", "stale", "superseded")


class ActionError(ValueError):
    pass


def _get(store: Store, note_id: str) -> Note:
    n = store.get_note(note_id)
    if n is None:
        raise ActionError(f"no note {note_id!r}")
    return n


def _log(store: Store, entry: dict) -> None:
    entry = {"ts": now_iso(), "t": time.time(), **entry}  # t: exact time, orders actions against dreams
    with store._lock, (store.root / "actions.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _commit(store: Store, message: str) -> None:
    from .dream import _git_commit  # local import: dream imports a lot
    _git_commit(store.root, message)


def _queue_removal(store: Store, note_id: str) -> None:
    store.update_state(lambda s: s.setdefault("user_invalidated", []).append(note_id)
                       if note_id not in s.get("user_invalidated", []) else None)


def confirm(store: Store, note_id: str, reason: str = "") -> Note:
    """The user vouches for a note: verified, high confidence."""
    n = _get(store, note_id)
    if n.status != "unverified":
        raise ActionError(f"only unverified notes can be confirmed (this one is {n.status})")
    n.status, n.last_verified, n.uncertain_count = "verified", now_iso(), 0
    n.confidence = max(n.confidence, 0.9)
    n.verify_note = "confirmed by user" + (f": {reason}" if reason else "")
    store.save_note(n)
    _log(store, {"action": "confirm", "id": n.id, "reason": reason})
    _commit(store, f"user: confirm {n.id}" + (f": {reason}" if reason else ""))
    return n


def mark_wrong(store: Store, note_id: str, reason: str = "") -> Note:
    """The user rejects a note. It stays on disk for the record; the next dream removes it from
    the wiki and MEMORY.md and will not re-verify it."""
    n = _get(store, note_id)
    if n.status not in ACTIVE:
        raise ActionError(f"note is already {n.status}")
    n.status, n.last_verified = "wrong", now_iso()
    n.verify_note = "marked wrong by user" + (f": {reason}" if reason else "")
    store.save_note(n)
    _queue_removal(store, n.id)
    _log(store, {"action": "mark_wrong", "id": n.id, "reason": reason})
    _commit(store, f"user: mark {n.id} wrong" + (f": {reason}" if reason else ""))
    return n


def correct(store: Store, note_id: str, claim: str, reason: str = "") -> Note:
    """Replace a note's claim with the user's own wording. Returns the new (verified) note."""
    claim = claim.strip()
    if not claim:
        raise ActionError("the corrected text is empty")
    old = _get(store, note_id)
    if old.status not in ACTIVE:
        raise ActionError(f"note is already {old.status}")
    new = Note(id=new_note_id(), claim=claim, confidence=0.95, volatility=old.volatility, status="verified",
               last_verified=now_iso(), verify_note="written by user" + (f": {reason}" if reason else ""),
               tags=old.tags, supersedes=old.id)
    store.save_note(new)
    old.status, old.last_verified = "superseded", now_iso()
    old.verify_note = f"corrected by user -> superseded by {new.id}" + (f": {reason}" if reason else "")
    store.save_note(old)
    _queue_removal(store, old.id)
    _log(store, {"action": "correct", "id": old.id, "new_id": new.id, "reason": reason})
    _commit(store, f"user: correct {old.id} -> {new.id}" + (f": {reason}" if reason else ""))
    return new


def recheck(store: Store, note_id: str, reason: str = "") -> Note:
    """Hand a rejected or expired note back to dreaming: it becomes unverified and is checked
    against the transcript again at the next dream. Also the way to undo a mistaken rejection."""
    n = _get(store, note_id)
    if n.status not in INVALID:
        raise ActionError(f"only wrong, stale or superseded notes can be re-checked (this one is {n.status})")
    n.status, n.uncertain_count = "unverified", 0
    n.verify_note = "sent back for re-check by user" + (f": {reason}" if reason else "")
    store.save_note(n)
    store.update_state(lambda s: s.__setitem__("user_invalidated",
                                               [x for x in s.get("user_invalidated", []) if x != n.id]))
    _log(store, {"action": "recheck", "id": n.id, "reason": reason})
    _commit(store, f"user: re-check {n.id}" + (f": {reason}" if reason else ""))
    return n


def read_log(store: Store) -> list[dict]:
    p = store.root / "actions.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


ACTIONS = {"confirm": confirm, "wrong": mark_wrong, "correct": correct, "recheck": recheck}
