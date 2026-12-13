"""Magic PR Detection-Mode labels and Always Review label resolution (OP-192).

Supports Macroscope-parity ad-hoc review labels and per-PR Detection Mode
overrides:

- Canonical OpenRabbit magic labels:
  ``openrabbit-budget``, ``openrabbit-balanced``, ``openrabbit-precise``,
  ``openrabbit-ultra``.
- Macroscope compatibility magic labels:
  ``macroscope-budget``, ``macroscope-balanced``, ``macroscope-precise``,
  ``macroscope-ultra``.
- Repository-configured ``always_review_labels`` (from
  :attr:`configs.schema.ReviewSettings.always_review_labels`).

Precedence when determining a pull request's effective :data:`DetectionMode`:

1. When handling a ``pull_request.labeled`` event whose newly added label is a
   valid magic label, that newly added label's mode wins immediately.
2. Otherwise, if one or more magic labels are currently attached to the PR,
   ``openrabbit-*`` labels take priority over ``macroscope-*`` aliases, and
   multiple magic labels within the same namespace break ties deterministically
   toward the highest-precision mode (``ultra > precise > balanced > budget``).
3. Otherwise, the repository's configured ``settings.detection_mode`` is used.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from configs.schema import DetectionMode, ReviewSettings
from configs.settings import Settings

MagicLabelNamespace = Literal["openrabbit", "macroscope"]
MagicModeSource = Literal["added_magic_label", "pr_magic_label", "settings_default"]
LabelTriggerKind = Literal["magic_label", "always_review_label"]

OPENRABBIT_MAGIC_LABELS: Mapping[str, DetectionMode] = {
    "openrabbit-budget": "budget",
    "openrabbit-balanced": "balanced",
    "openrabbit-precise": "precise",
    "openrabbit-ultra": "ultra",
}

MACROSCOPE_COMPAT_MAGIC_LABELS: Mapping[str, DetectionMode] = {
    "macroscope-budget": "budget",
    "macroscope-balanced": "balanced",
    "macroscope-precise": "precise",
    "macroscope-ultra": "ultra",
}

ALL_MAGIC_DETECTION_LABELS: Mapping[str, DetectionMode] = {
    **MACROSCOPE_COMPAT_MAGIC_LABELS,
    **OPENRABBIT_MAGIC_LABELS,
}

_DETECTION_MODE_PRECISION_RANK: Mapping[DetectionMode, int] = {
    "budget": 1,
    "balanced": 2,
    "precise": 3,
    "ultra": 4,
}


@dataclass(frozen=True)
class MagicLabelResolution:
    """Resolved Detection Mode and ad-hoc trigger status from PR labels."""

    detection_mode: DetectionMode
    mode_source: MagicModeSource
    matched_magic_label: str | None = None
    matched_namespace: MagicLabelNamespace | None = None
    triggered_by_added_label: bool = False
    trigger_kind: LabelTriggerKind | None = None
    has_always_review_label_on_pr: bool = False
    active_magic_labels: tuple[str, ...] = ()
    ambiguous_magic_labels: tuple[str, ...] = ()


def parse_magic_detection_label(
    label_name: str | None,
    *,
    include_macroscope_compat: bool = True,
) -> tuple[DetectionMode, MagicLabelNamespace] | None:
    """Parse ``label_name`` as a Magic Detection Mode label, returning ``(mode, namespace)``."""
    if not label_name:
        return None
    normalized = label_name.strip().casefold()
    if not normalized:
        return None
    if normalized in OPENRABBIT_MAGIC_LABELS:
        return (OPENRABBIT_MAGIC_LABELS[normalized], "openrabbit")
    if include_macroscope_compat and normalized in MACROSCOPE_COMPAT_MAGIC_LABELS:
        return (MACROSCOPE_COMPAT_MAGIC_LABELS[normalized], "macroscope")
    return None


def is_always_review_label(
    label_name: str | None,
    always_review_labels: Sequence[str],
) -> bool:
    """Return ``True`` when ``label_name`` matches any configured Always Review label."""
    if not label_name:
        return False
    normalized = label_name.strip().casefold()
    if not normalized:
        return False
    configured = {item.strip().casefold() for item in always_review_labels if item.strip()}
    return normalized in configured


def _collect_trimmed_pr_labels(
    pull_request: Any,
    *,
    added_label: str | None = None,
) -> list[str]:
    raw_items = getattr(pull_request, "labels", None) or []
    ordered: list[str] = []
    seen_lower: set[str] = set()

    for item in raw_items:
        name = str(getattr(item, "name", item) or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key not in seen_lower:
            seen_lower.add(key)
            ordered.append(name)

    if added_label and added_label.strip():
        clean_added = added_label.strip()
        key = clean_added.casefold()
        if key not in seen_lower:
            seen_lower.add(key)
            ordered.append(clean_added)

    return ordered


def resolve_magic_and_always_review_labels(
    pull_request: Any,
    settings: ReviewSettings,
    *,
    added_label: str | None = None,
    include_macroscope_compat: bool = True,
) -> MagicLabelResolution:
    """Resolve the active Detection Mode and ad-hoc label trigger state for ``pull_request``."""
    all_labels = _collect_trimmed_pr_labels(pull_request, added_label=added_label)
    always_set = {item.strip().casefold() for item in settings.always_review_labels if item.strip()}
    has_always_on_pr = any(lbl.casefold() in always_set for lbl in all_labels)

    active_magic: list[tuple[str, DetectionMode, MagicLabelNamespace]] = []
    for lbl in all_labels:
        parsed = parse_magic_detection_label(
            lbl,
            include_macroscope_compat=include_macroscope_compat,
        )
        if parsed is not None:
            active_magic.append((lbl, parsed[0], parsed[1]))

    active_magic_names = tuple(item[0] for item in active_magic)
    ambiguous = active_magic_names if len(active_magic_names) > 1 else ()

    clean_added = added_label.strip() if added_label and added_label.strip() else None
    parsed_added = parse_magic_detection_label(
        clean_added,
        include_macroscope_compat=include_macroscope_compat,
    )
    added_is_always = is_always_review_label(clean_added, settings.always_review_labels)

    trigger_kind: LabelTriggerKind | None = None
    if parsed_added is not None:
        trigger_kind = "magic_label"
    elif added_is_always:
        trigger_kind = "always_review_label"

    if parsed_added is not None and clean_added is not None:
        return MagicLabelResolution(
            detection_mode=parsed_added[0],
            mode_source="added_magic_label",
            matched_magic_label=clean_added,
            matched_namespace=parsed_added[1],
            triggered_by_added_label=True,
            trigger_kind=trigger_kind,
            has_always_review_label_on_pr=has_always_on_pr,
            active_magic_labels=active_magic_names,
            ambiguous_magic_labels=ambiguous,
        )

    if active_magic:
        best_label, best_mode, best_ns = max(
            active_magic,
            key=lambda entry: (
                1 if entry[2] == "openrabbit" else 0,
                _DETECTION_MODE_PRECISION_RANK[entry[1]],
            ),
        )
        return MagicLabelResolution(
            detection_mode=best_mode,
            mode_source="pr_magic_label",
            matched_magic_label=best_label,
            matched_namespace=best_ns,
            triggered_by_added_label=trigger_kind is not None,
            trigger_kind=trigger_kind,
            has_always_review_label_on_pr=has_always_on_pr,
            active_magic_labels=active_magic_names,
            ambiguous_magic_labels=ambiguous,
        )

    return MagicLabelResolution(
        detection_mode=settings.detection_mode,
        mode_source="settings_default",
        matched_magic_label=None,
        matched_namespace=None,
        triggered_by_added_label=trigger_kind is not None,
        trigger_kind=trigger_kind,
        has_always_review_label_on_pr=has_always_on_pr,
        active_magic_labels=(),
        ambiguous_magic_labels=(),
    )


def apply_magic_label_to_settings(
    settings: Settings,
    resolution: MagicLabelResolution,
) -> Settings:
    """Return ``settings`` with ``review.detection_mode`` updated to ``resolution.detection_mode``."""
    if resolution.detection_mode == settings.review.detection_mode:
        return settings
    updated_review = settings.review.model_copy(
        update={"detection_mode": resolution.detection_mode}
    )
    updated_settings = settings.model_copy(update={"review": updated_review})
    updated_settings._config_dir = settings._config_dir
    updated_settings._workspace_root = settings._workspace_root
    return updated_settings


__all__ = [
    "ALL_MAGIC_DETECTION_LABELS",
    "MACROSCOPE_COMPAT_MAGIC_LABELS",
    "OPENRABBIT_MAGIC_LABELS",
    "LabelTriggerKind",
    "MagicLabelNamespace",
    "MagicLabelResolution",
    "MagicModeSource",
    "apply_magic_label_to_settings",
    "is_always_review_label",
    "parse_magic_detection_label",
    "resolve_magic_and_always_review_labels",
]
