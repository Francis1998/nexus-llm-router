"""Durable routing audit log."""

import json
from collections.abc import Mapping
from pathlib import Path

from router.schemas import AuditRecord


class AuditLog:
    """Append-only JSONL audit log for routing decisions and other audited events."""

    def __init__(self, path: str) -> None:
        """Initialize the audit log.

        Args:
            path: JSONL file path.
        """
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, record: AuditRecord) -> None:
        """Append one audit record.

        Args:
            record: Audit record to persist.
        """
        with self._path.open("a", encoding="utf-8") as audit_file:
            audit_file.write(record.model_dump_json())
            audit_file.write("\n")

    def append_event(self, event: Mapping[str, object]) -> None:
        """Append one non-routing audit event, such as a budget alert.

        Such lines carry a ``record_type`` (for example ``budget_alert``) so
        readers can tell them from routing records, which have none.

        Args:
            event: JSON-serializable event fields.
        """
        with self._path.open("a", encoding="utf-8") as audit_file:
            audit_file.write(json.dumps(dict(event), allow_nan=False))
            audit_file.write("\n")
