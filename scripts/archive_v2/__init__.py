"""Archive stream format 2.

The package stores immutable delivered files and derives queryable records from
them. It does not implement the legacy archive reader or writer.
"""

from .store import ArchiveStore, ArchiveV2Error

__all__ = ["ArchiveStore", "ArchiveV2Error"]
