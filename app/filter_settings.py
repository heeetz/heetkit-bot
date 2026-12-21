"""Desktop editing of the existing line-based global message filters."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from app.errors import UserError
from typing import Annotated
from pydantic import ConfigDict, Field, StrictStr
from app.settings_models import SettingsModel, parse
from app.runtime_paths import DEFAULT_FILTERS, FILTER_NAMES, RuntimePaths
from app.services.filter_manager import FilterManager, FilterRule, compile_filter_pattern


FILTER_KEYS = ("words", "phrases", "patterns")


class FilterValidationError(UserError):
    def __init__(self, rule_category: str, rule_index: int, code: str, **params: str) -> None:
        super().__init__(code, **params)
        self.category = rule_category
        self.index = rule_index


def _entries(path: Path, *, patterns: bool) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line in source:
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            error = None
            if "\ufffd" in value:
                error = UserError("filter_settings.invalid_utf8")
            elif patterns:
                try:
                    compile_filter_pattern(value)
                except re.error as reason:
                    error = UserError("filter_settings.invalid_regex", reason=str(reason))
            entries.append({"value": value, "valid": error is None, **({"error_code": error.code, "error_params": error.params} if error else {"error": None})})
    return entries


def get_filter_settings(
    manager: FilterManager,
    directory: Path | None = None,
    defaults_directory: Path = DEFAULT_FILTERS,
) -> dict[str, object]:
    """Describe local lines, including invalid ones, and their source defaults."""
    directory = directory or RuntimePaths.default().filters
    result: dict[str, object] = {}
    active_words, active_phrases, active_patterns = manager.snapshot()
    current = (active_words, active_phrases, [rule.pattern for rule in active_patterns])
    for key, filename, active in zip(FILTER_KEYS, FILTER_NAMES, current):
        patterns = key == "patterns"
        try:
            default_entries = _entries(defaults_directory / filename, patterns=patterns)
            defaults = [str(entry["value"]) for entry in default_entries if entry["valid"]]
        except OSError:
            defaults = []
        try:
            entries = _entries(directory / filename, patterns=patterns)
            load_error = None
            if entries and not any(entry["valid"] for entry in entries):
                visible = {entry["value"] for entry in entries}
                entries.extend(
                    {"value": value, "valid": True, "error": None}
                    for value in active
                    if value not in visible
                )
                load_error = "filter_settings.no_valid_rules"
        except OSError:
            # The startup loader keeps prior rules for this case. Show those rules
            # instead of presenting an empty list that could imply no protection.
            entries = [{"value": value, "valid": True, "error": None} for value in active]
            load_error = "filter_settings.could_not_read_local_file"
        for entry in entries:
            entry["origin"] = "default" if entry["value"] in defaults else "local"
        result[key] = {"rules": entries, "defaults": defaults, "load_error": None, "load_error_code": load_error, "load_error_params": {}}
    return result


class FilterSettingsModel(SettingsModel):
    model_config = ConfigDict(extra="forbid")
    words: Annotated[list[StrictStr], Field(strict=True)]
    phrases: Annotated[list[StrictStr], Field(strict=True)]
    patterns: Annotated[list[StrictStr], Field(strict=True)]


def validate_filter_input(payload: object) -> tuple[list[str], list[str], list[FilterRule]]:
    payload = parse(FilterSettingsModel, payload).model_dump()
    parsed: list[list[str]] = []
    for key in FILTER_KEYS:
        values = payload[key]
        rules: list[str] = []
        for index, raw in enumerate(values, 1):
            value = raw.strip()
            if not value or value.startswith("#"):
                continue  # Exactly as the existing file loader treats these lines.
            if "\n" in value or "\r" in value or "\ufffd" in value:
                raise FilterValidationError(key, index - 1, "filter_settings.rule_contains_invalid_text", category=key.capitalize(), index=str(index))
            if key == "patterns":
                try:
                    compile_filter_pattern(value)
                except re.error as error:
                    raise FilterValidationError(
                        key, index - 1, "filter_settings.invalid_regex_in_pattern", index=str(index), reason=str(error)
                    ) from error
            if key == "patterns" or value not in rules:
                rules.append(value)
        parsed.append(rules)
    words, phrases, patterns = parsed
    return words, phrases, [FilterRule(pattern=value) for value in patterns]


def apply_filter_settings(
    manager: FilterManager,
    parsed: tuple[list[str], list[str], list[FilterRule]],
) -> None:
    words, phrases, patterns = parsed
    manager.replace_blocked_words(words)
    manager.replace_blocked_phrases(phrases)
    manager.replace_blocked_patterns(patterns)


def evaluate_filter_settings(
    manager: FilterManager,
    text: object,
    source: object,
    payload: object = None,
) -> dict[str, object]:
    """Test effective filters or validated drafts without changing live state."""
    if not isinstance(text, str):
        raise UserError("filter_settings.sample_text_must_be_text")
    if source not in ("active", "draft"):
        raise UserError("filter_settings.choose_active_draft_filters")
    if source == "draft":
        parsed = validate_filter_input(payload)
        manager = FilterManager()
        apply_filter_settings(manager, parsed)
    elif payload is not None:
        raise UserError("filter_settings.active_filter_tests_do_not_accept")
    result = manager.evaluate_message(text)
    return {
        "ok": True,
        "source": source,
        "decision": "ALLOW" if result.allowed else "BLOCK",
        "category": result.category,
        "rule": result.rule,
        "timed_out": result.timed_out,
    }


def save_filter_settings(
    manager: FilterManager,
    parsed: tuple[list[str], list[str], list[FilterRule]],
    directory: Path | None = None,
) -> None:
    """Write validated rules to the existing local files, then apply them."""
    directory = directory or RuntimePaths.default().filters
    directory.mkdir(parents=True, exist_ok=True)
    values = (parsed[0], parsed[1], [rule.pattern for rule in parsed[2]])
    staged: list[tuple[Path, Path]] = []
    backups: list[tuple[Path | None, Path]] = []
    replaced: list[tuple[Path | None, Path]] = []
    kept: set[Path | None] = set()
    try:
        for filename, rules in zip(FILTER_NAMES, values):
            destination = directory / filename
            try:
                existing = _entries(destination, patterns=filename == "blocked_patterns.txt")
                if all(entry["valid"] for entry in existing) and [
                    entry["value"] for entry in existing
                ] == rules:
                    continue  # Keep comments and formatting in untouched files.
            except OSError:
                pass
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=directory, delete=False
            ) as output:
                temporary = Path(output.name)
                staged.append((temporary, destination))
                output.write("".join(f"{rule}\n" for rule in rules))
                output.flush()
                os.fsync(output.fileno())
        # Prepare rollback copies before replacing any file. A failed save must
        # not leave a mixture of old and new moderation rules on disk.
        for _, destination in staged:
            if destination.exists():
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
                    backup = Path(output.name)
                    backups.append((backup, destination))
                    with destination.open("rb") as source:
                        shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
            else:
                backups.append((None, destination))
        for temporary, destination in staged:
            temporary.replace(destination)
            replaced.append(backups[len(replaced)])
    except OSError:
        # Restore every file independently; a backup whose restore failed stays on disk.
        for backup, destination in reversed(replaced):
            try:
                if backup is None:
                    destination.unlink(missing_ok=True)
                else:
                    backup.replace(destination)
            except OSError:
                kept.add(backup)
        raise
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)
        for backup, _ in backups:
            if backup is not None and backup not in kept:
                backup.unlink(missing_ok=True)
    apply_filter_settings(manager, parsed)
