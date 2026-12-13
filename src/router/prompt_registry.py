"""Durable, versioned prompt template registry with environment labels.

Stores named prompt templates with immutable integer versions (``v1``, ``v2``,
...), SHA-256 content digests for audit provenance, and mutable environment
labels (such as ``production`` or ``staging``) for zero-deploy promotion and
instant rollback. Variable substitution runs in a single regex pass so values
supplied by callers are never recursively re-expanded as template syntax.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from router.schemas import ChatMessage, RoutingStrategyName

PROMPT_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
LABEL_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,31}$"
TAG_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,31}$"
PRODUCTION_LABEL = "production"
MAX_TEMPLATE_MESSAGES = 64
MAX_PROMPT_TAGS = 16
MAX_VARIABLES = 64
MAX_VARIABLE_VALUE_CHARS = 32_768

_PROMPT_ID_RE = re.compile(PROMPT_ID_PATTERN)
_LABEL_RE = re.compile(LABEL_PATTERN)
_TAG_RE = re.compile(TAG_PATTERN)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

TemplateRole = Literal["system", "user", "assistant"]


class PromptRegistryError(Exception):
    """Base error for prompt registry operations."""


class InvalidPromptError(PromptRegistryError):
    """Raised when a prompt id, label, tag, template, or setting is invalid."""

    def __init__(self, message: str, *, param: str | None = None) -> None:
        super().__init__(message)
        self.param = param


class PromptAlreadyExistsError(PromptRegistryError):
    """Raised when creating a prompt whose id already exists."""


class PromptNotFoundError(PromptRegistryError):
    """Raised when a prompt id, version, or label does not exist."""


class PromptVariableError(PromptRegistryError):
    """Raised when rendering variables are missing or contain unknown keys."""

    def __init__(
        self,
        message: str,
        *,
        missing: tuple[str, ...] = (),
        unknown: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.missing = missing
        self.unknown = unknown


@dataclass(frozen=True, slots=True)
class PromptTemplateMessage:
    """One message inside a versioned prompt template."""

    role: TemplateRole
    content: str


@dataclass(frozen=True, slots=True)
class PromptVersion:
    """One immutable published version of a prompt."""

    prompt_id: str
    version: int
    messages: tuple[PromptTemplateMessage, ...]
    variables: tuple[str, ...]
    defaults: Mapping[str, str]
    model: str | None
    strategy: RoutingStrategyName | None
    max_tokens: int | None
    temperature: float | None
    digest: str
    changelog: str | None
    created_by: str | None
    created_at: int


@dataclass(frozen=True, slots=True)
class PromptSummary:
    """Prompt metadata, active labels, and latest version number."""

    id: str
    description: str | None
    tags: tuple[str, ...]
    latest_version: int
    labels: Mapping[str, int]
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class RenderedPrompt:
    """Concrete messages and resolved defaults produced from a prompt version."""

    prompt_id: str
    version: int
    label: str | None
    digest: str
    messages: tuple[ChatMessage, ...]
    model: str | None
    strategy: RoutingStrategyName | None
    max_tokens: int | None
    temperature: float | None


def extract_variables(messages: Sequence[PromptTemplateMessage]) -> tuple[str, ...]:
    """Return sorted unique ``{{variable}}`` names declared across ``messages``."""
    found: set[str] = set()
    for message in messages:
        for match in _PLACEHOLDER_RE.finditer(message.content):
            found.add(match.group(1))
    return tuple(sorted(found))


def compute_prompt_digest(
    messages: Sequence[PromptTemplateMessage],
    defaults: Mapping[str, str],
    model: str | None,
    strategy: RoutingStrategyName | None,
    max_tokens: int | None,
    temperature: float | None,
) -> str:
    """Return a deterministic SHA-256 hex digest of a prompt version's content."""
    payload = {
        "messages": [{"role": msg.role, "content": msg.content} for msg in messages],
        "defaults": dict(sorted(defaults.items())),
        "model": model,
        "strategy": strategy.value if strategy is not None else None,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _check_prompt_id(prompt_id: str) -> str:
    if not _PROMPT_ID_RE.match(prompt_id):
        raise InvalidPromptError(
            "prompt id must be 1-64 lowercase alphanumerics, dots, underscores, or hyphens, "
            "starting with a letter or digit",
            param="id",
        )
    return prompt_id


def _check_label(label: str) -> str:
    if not _LABEL_RE.match(label):
        raise InvalidPromptError(
            "label must be 1-32 lowercase alphanumerics, dots, underscores, or hyphens, "
            "starting with a letter or digit",
            param="label",
        )
    return label


def _check_tags(tags: Sequence[str] | None) -> tuple[str, ...]:
    if not tags:
        return ()
    if len(tags) > MAX_PROMPT_TAGS:
        raise InvalidPromptError(f"at most {MAX_PROMPT_TAGS} tags are allowed", param="tags")
    cleaned: list[str] = []
    for tag in tags:
        if not _TAG_RE.match(tag):
            raise InvalidPromptError(
                f"invalid tag '{tag}': must match {TAG_PATTERN}",
                param="tags",
            )
        if tag not in cleaned:
            cleaned.append(tag)
    return tuple(cleaned)


def _check_messages(
    messages: Sequence[PromptTemplateMessage],
) -> tuple[PromptTemplateMessage, ...]:
    if not messages:
        raise InvalidPromptError("prompt must include at least one message", param="messages")
    if len(messages) > MAX_TEMPLATE_MESSAGES:
        raise InvalidPromptError(
            f"prompt accepts at most {MAX_TEMPLATE_MESSAGES} messages", param="messages"
        )
    return tuple(messages)


def _check_defaults(
    variables: tuple[str, ...], defaults: Mapping[str, str] | None
) -> dict[str, str]:
    if len(variables) > MAX_VARIABLES:
        raise InvalidPromptError(
            f"prompt accepts at most {MAX_VARIABLES} distinct variables", param="messages"
        )
    if not defaults:
        return {}
    declared = set(variables)
    unknown = sorted(set(defaults) - declared)
    if unknown:
        raise InvalidPromptError(
            f"defaults name undeclared variables: {', '.join(unknown)}",
            param="defaults",
        )
    cleaned: dict[str, str] = {}
    for key, value in defaults.items():
        if len(value) > MAX_VARIABLE_VALUE_CHARS:
            raise InvalidPromptError(
                f"default for '{key}' exceeds {MAX_VARIABLE_VALUE_CHARS} characters",
                param="defaults",
            )
        cleaned[key] = value
    return cleaned


class PromptRegistry:
    """Thread-safe SQLite store for versioned prompt templates and labels."""

    def __init__(self, db_path: str | Path) -> None:
        """Open (and initialize if needed) the SQLite prompt registry.

        Args:
            db_path: Path to the SQLite database file.
        """
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prompts (
                    id TEXT PRIMARY KEY,
                    description TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    latest_version INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS prompt_versions (
                    prompt_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    messages_json TEXT NOT NULL,
                    variables_json TEXT NOT NULL,
                    defaults_json TEXT NOT NULL,
                    model TEXT,
                    strategy TEXT,
                    max_tokens INTEGER,
                    temperature REAL,
                    digest TEXT NOT NULL,
                    changelog TEXT,
                    created_by TEXT,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (prompt_id, version),
                    FOREIGN KEY (prompt_id) REFERENCES prompts(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS prompt_labels (
                    prompt_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (prompt_id, label),
                    FOREIGN KEY (prompt_id, version)
                        REFERENCES prompt_versions(prompt_id, version)
                        ON DELETE CASCADE
                );
                """
            )

    def create_prompt(
        self,
        prompt_id: str,
        messages: Sequence[PromptTemplateMessage],
        *,
        description: str | None = None,
        tags: Sequence[str] | None = None,
        defaults: Mapping[str, str] | None = None,
        model: str | None = None,
        strategy: RoutingStrategyName | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        labels: Sequence[str] | None = None,
        changelog: str | None = None,
        created_by: str | None = None,
    ) -> tuple[PromptSummary, PromptVersion]:
        """Create a new prompt with its initial immutable ``v1`` version."""
        pid = _check_prompt_id(prompt_id)
        checked_messages = _check_messages(messages)
        checked_tags = _check_tags(tags)
        checked_labels = [_check_label(lbl) for lbl in dict.fromkeys(labels or ())]
        variables = extract_variables(checked_messages)
        checked_defaults = _check_defaults(variables, defaults)
        digest = compute_prompt_digest(
            checked_messages, checked_defaults, model, strategy, max_tokens, temperature
        )
        now = int(time.time())

        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT 1 FROM prompts WHERE id = ?", (pid,)).fetchone()
            if existing is not None:
                raise PromptAlreadyExistsError(
                    f"prompt '{pid}' already exists; publish a new version via "
                    f"POST /v1/prompts/{pid}/versions"
                )
            conn.execute(
                """
                INSERT INTO prompts (
                    id, description, tags_json, latest_version, created_at, updated_at
                )
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (pid, description, json.dumps(list(checked_tags)), now, now),
            )
            self._insert_version_row(
                conn,
                prompt_id=pid,
                version=1,
                messages=checked_messages,
                variables=variables,
                defaults=checked_defaults,
                model=model,
                strategy=strategy,
                max_tokens=max_tokens,
                temperature=temperature,
                digest=digest,
                changelog=changelog,
                created_by=created_by,
                created_at=now,
            )
            for label in checked_labels:
                conn.execute(
                    """
                    INSERT INTO prompt_labels (prompt_id, label, version, updated_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    (pid, label, now),
                )
            summary = self._load_summary(conn, pid)
            version_obj = self._load_version(conn, pid, 1)
            return summary, version_obj

    def publish_version(
        self,
        prompt_id: str,
        messages: Sequence[PromptTemplateMessage],
        *,
        defaults: Mapping[str, str] | None = None,
        model: str | None = None,
        strategy: RoutingStrategyName | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        labels: Sequence[str] | None = None,
        changelog: str | None = None,
        created_by: str | None = None,
    ) -> tuple[PromptSummary, PromptVersion]:
        """Publish the next immutable version for an existing prompt."""
        pid = _check_prompt_id(prompt_id)
        checked_messages = _check_messages(messages)
        checked_labels = [_check_label(lbl) for lbl in dict.fromkeys(labels or ())]
        variables = extract_variables(checked_messages)
        checked_defaults = _check_defaults(variables, defaults)
        digest = compute_prompt_digest(
            checked_messages, checked_defaults, model, strategy, max_tokens, temperature
        )
        now = int(time.time())

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT latest_version FROM prompts WHERE id = ?", (pid,)
            ).fetchone()
            if row is None:
                raise PromptNotFoundError(f"prompt '{pid}' does not exist")
            next_version = int(row["latest_version"]) + 1
            self._insert_version_row(
                conn,
                prompt_id=pid,
                version=next_version,
                messages=checked_messages,
                variables=variables,
                defaults=checked_defaults,
                model=model,
                strategy=strategy,
                max_tokens=max_tokens,
                temperature=temperature,
                digest=digest,
                changelog=changelog,
                created_by=created_by,
                created_at=now,
            )
            conn.execute(
                "UPDATE prompts SET latest_version = ?, updated_at = ? WHERE id = ?",
                (next_version, now, pid),
            )
            for label in checked_labels:
                conn.execute(
                    """
                    INSERT INTO prompt_labels (prompt_id, label, version, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(prompt_id, label)
                    DO UPDATE SET version = excluded.version, updated_at = excluded.updated_at
                    """,
                    (pid, label, next_version, now),
                )
            summary = self._load_summary(conn, pid)
            version_obj = self._load_version(conn, pid, next_version)
            return summary, version_obj

    def set_label(self, prompt_id: str, label: str, version: int) -> PromptSummary:
        """Pin ``label`` (such as ``production``) to an existing immutable version."""
        pid = _check_prompt_id(prompt_id)
        lbl = _check_label(label)
        if version < 1:
            raise InvalidPromptError("version must be >= 1", param="version")
        now = int(time.time())

        with self._lock, self._connect() as conn:
            if conn.execute("SELECT 1 FROM prompts WHERE id = ?", (pid,)).fetchone() is None:
                raise PromptNotFoundError(f"prompt '{pid}' does not exist")
            v_row = conn.execute(
                "SELECT 1 FROM prompt_versions WHERE prompt_id = ? AND version = ?",
                (pid, version),
            ).fetchone()
            if v_row is None:
                raise PromptNotFoundError(
                    f"prompt '{pid}' has no version {version}"
                )
            conn.execute(
                """
                INSERT INTO prompt_labels (prompt_id, label, version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(prompt_id, label)
                DO UPDATE SET version = excluded.version, updated_at = excluded.updated_at
                """,
                (pid, lbl, version, now),
            )
            conn.execute("UPDATE prompts SET updated_at = ? WHERE id = ?", (now, pid))
            return self._load_summary(conn, pid)

    def delete_label(self, prompt_id: str, label: str) -> PromptSummary:
        """Remove an environment label from a prompt."""
        pid = _check_prompt_id(prompt_id)
        lbl = _check_label(label)
        now = int(time.time())

        with self._lock, self._connect() as conn:
            if conn.execute("SELECT 1 FROM prompts WHERE id = ?", (pid,)).fetchone() is None:
                raise PromptNotFoundError(f"prompt '{pid}' does not exist")
            cursor = conn.execute(
                "DELETE FROM prompt_labels WHERE prompt_id = ? AND label = ?",
                (pid, lbl),
            )
            if cursor.rowcount == 0:
                raise PromptNotFoundError(f"prompt '{pid}' has no label '{lbl}'")
            conn.execute("UPDATE prompts SET updated_at = ? WHERE id = ?", (now, pid))
            return self._load_summary(conn, pid)

    def delete_prompt(self, prompt_id: str) -> None:
        """Delete a prompt along with all of its versions and labels."""
        pid = _check_prompt_id(prompt_id)
        with self._lock, self._connect() as conn:
            cursor = conn.execute("DELETE FROM prompts WHERE id = ?", (pid,))
            if cursor.rowcount == 0:
                raise PromptNotFoundError(f"prompt '{pid}' does not exist")

    def list_prompts(
        self,
        *,
        tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PromptSummary], int]:
        """List prompts ordered by most recently updated, optionally filtered by tag."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM prompts ORDER BY updated_at DESC, id ASC"
            ).fetchall()
            summaries = [self._load_summary(conn, str(row["id"])) for row in rows]
        if tag is not None:
            summaries = [summary for summary in summaries if tag in summary.tags]
        total = len(summaries)
        return summaries[offset : offset + limit], total

    def get_prompt(self, prompt_id: str) -> tuple[PromptSummary, list[PromptVersion]]:
        """Return a prompt's metadata, labels, and all published versions (newest first)."""
        pid = _check_prompt_id(prompt_id)
        with self._lock, self._connect() as conn:
            summary = self._load_summary(conn, pid)
            rows = conn.execute(
                """
                SELECT version FROM prompt_versions
                WHERE prompt_id = ?
                ORDER BY version DESC
                """,
                (pid,),
            ).fetchall()
            versions = [self._load_version(conn, pid, int(row["version"])) for row in rows]
            return summary, versions

    def get_version(self, prompt_id: str, version: int) -> PromptVersion:
        """Return one exact immutable version of ``prompt_id``."""
        pid = _check_prompt_id(prompt_id)
        with self._lock, self._connect() as conn:
            return self._load_version(conn, pid, version)

    def resolve(
        self,
        prompt_id: str,
        *,
        version: int | None = None,
        label: str | None = None,
    ) -> tuple[PromptVersion, str | None]:
        """Resolve a prompt reference to an immutable version and the label used (if any).

        When neither ``version`` nor ``label`` is supplied, resolves the
        ``production`` label if pinned, otherwise the latest published version.
        """
        pid = _check_prompt_id(prompt_id)
        if version is not None and label is not None:
            raise InvalidPromptError(
                "specify at most one of version and label", param="prompt_version"
            )
        with self._lock, self._connect() as conn:
            summary = self._load_summary(conn, pid)
            if version is not None:
                return self._load_version(conn, pid, version), None
            if label is not None:
                lbl = _check_label(label)
                pinned = summary.labels.get(lbl)
                if pinned is None:
                    raise PromptNotFoundError(f"prompt '{pid}' has no label '{lbl}'")
                return self._load_version(conn, pid, pinned), lbl
            if PRODUCTION_LABEL in summary.labels:
                return (
                    self._load_version(conn, pid, summary.labels[PRODUCTION_LABEL]),
                    PRODUCTION_LABEL,
                )
            return self._load_version(conn, pid, summary.latest_version), None

    def render(
        self,
        prompt_id: str,
        variables: Mapping[str, str] | None = None,
        *,
        version: int | None = None,
        label: str | None = None,
        extra_messages: Sequence[ChatMessage] = (),
    ) -> RenderedPrompt:
        """Render a prompt version with strict single-pass variable substitution."""
        prompt_version, resolved_label = self.resolve(prompt_id, version=version, label=label)
        supplied = dict(variables or {})
        declared = set(prompt_version.variables)
        unknown = tuple(sorted(set(supplied) - declared))
        if unknown:
            raise PromptVariableError(
                f"prompt '{prompt_version.prompt_id}' v{prompt_version.version} received "
                f"unknown variables: {', '.join(unknown)}",
                unknown=unknown,
            )
        for key, value in supplied.items():
            if len(value) > MAX_VARIABLE_VALUE_CHARS:
                raise InvalidPromptError(
                    f"variable '{key}' exceeds {MAX_VARIABLE_VALUE_CHARS} characters",
                    param="prompt_variables",
                )
        merged = {**prompt_version.defaults, **supplied}
        missing = tuple(sorted(declared - set(merged)))
        if missing:
            raise PromptVariableError(
                f"prompt '{prompt_version.prompt_id}' v{prompt_version.version} is missing "
                f"required variables: {', '.join(missing)}",
                missing=missing,
            )
        # Single-pass replacement guarantees substituted values containing ``{{...}}``
        # are never re-interpreted as placeholders.
        rendered_messages = [
            ChatMessage(
                role=message.role,
                content=_PLACEHOLDER_RE.sub(
                    lambda match: merged[match.group(1)], message.content
                ),
            )
            for message in prompt_version.messages
        ]
        rendered_messages.extend(extra_messages)
        return RenderedPrompt(
            prompt_id=prompt_version.prompt_id,
            version=prompt_version.version,
            label=resolved_label,
            digest=prompt_version.digest,
            messages=tuple(rendered_messages),
            model=prompt_version.model,
            strategy=prompt_version.strategy,
            max_tokens=prompt_version.max_tokens,
            temperature=prompt_version.temperature,
        )

    @staticmethod
    def _insert_version_row(
        conn: sqlite3.Connection,
        *,
        prompt_id: str,
        version: int,
        messages: Sequence[PromptTemplateMessage],
        variables: tuple[str, ...],
        defaults: Mapping[str, str],
        model: str | None,
        strategy: RoutingStrategyName | None,
        max_tokens: int | None,
        temperature: float | None,
        digest: str,
        changelog: str | None,
        created_by: str | None,
        created_at: int,
    ) -> None:
        conn.execute(
            """
            INSERT INTO prompt_versions (
                prompt_id, version, messages_json, variables_json, defaults_json,
                model, strategy, max_tokens, temperature, digest,
                changelog, created_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                prompt_id,
                version,
                json.dumps([{"role": m.role, "content": m.content} for m in messages]),
                json.dumps(list(variables)),
                json.dumps(dict(defaults)),
                model,
                strategy.value if strategy is not None else None,
                max_tokens,
                temperature,
                digest,
                changelog,
                created_by,
                created_at,
            ),
        )

    @staticmethod
    def _load_summary(conn: sqlite3.Connection, prompt_id: str) -> PromptSummary:
        row = conn.execute(
            """
            SELECT id, description, tags_json, latest_version, created_at, updated_at
            FROM prompts WHERE id = ?
            """,
            (prompt_id,),
        ).fetchone()
        if row is None:
            raise PromptNotFoundError(f"prompt '{prompt_id}' does not exist")
        label_rows = conn.execute(
            "SELECT label, version FROM prompt_labels WHERE prompt_id = ? ORDER BY label ASC",
            (prompt_id,),
        ).fetchall()
        labels = {str(item["label"]): int(item["version"]) for item in label_rows}
        tags = tuple(str(item) for item in json.loads(str(row["tags_json"])))
        return PromptSummary(
            id=str(row["id"]),
            description=row["description"],
            tags=tags,
            latest_version=int(row["latest_version"]),
            labels=labels,
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _load_version(conn: sqlite3.Connection, prompt_id: str, version: int) -> PromptVersion:
        row = conn.execute(
            """
            SELECT prompt_id, version, messages_json, variables_json, defaults_json,
                   model, strategy, max_tokens, temperature, digest,
                   changelog, created_by, created_at
            FROM prompt_versions
            WHERE prompt_id = ? AND version = ?
            """,
            (prompt_id, version),
        ).fetchone()
        if row is None:
            raise PromptNotFoundError(f"prompt '{prompt_id}' version {version} does not exist")
        raw_messages = json.loads(str(row["messages_json"]))
        messages = tuple(
            PromptTemplateMessage(role=item["role"], content=item["content"])
            for item in raw_messages
        )
        variables = tuple(str(v) for v in json.loads(str(row["variables_json"])))
        defaults = {str(k): str(v) for k, v in json.loads(str(row["defaults_json"])).items()}
        raw_strategy = row["strategy"]
        strategy = RoutingStrategyName(raw_strategy) if raw_strategy is not None else None
        return PromptVersion(
            prompt_id=str(row["prompt_id"]),
            version=int(row["version"]),
            messages=messages,
            variables=variables,
            defaults=defaults,
            model=row["model"],
            strategy=strategy,
            max_tokens=row["max_tokens"],
            temperature=row["temperature"],
            digest=str(row["digest"]),
            changelog=row["changelog"],
            created_by=row["created_by"],
            created_at=int(row["created_at"]),
        )
