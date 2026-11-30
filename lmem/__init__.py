"""lmem: layered agent memory with offline dreaming.

Layers: transcripts (ground truth) -> notes (predictions) -> wiki (representation)
-> MEMORY.md (injected, budgeted). Dreaming verifies, fills gaps, integrates, promotes.
"""

__version__ = "0.3.0"

from .store import Note, Store, project_id_for  # noqa: E402,F401
