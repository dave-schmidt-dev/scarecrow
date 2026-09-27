"""
Coerce and resolve --knob / the deprecated --streak / --sweep aliases to a scalar Config
field sweep.
"""

from __future__ import annotations

import argparse
import os
from dataclasses import fields

_SUPPORTED_KNOB_TYPES = (bool, int, float, str)


def _coerce_knob_value(field_name: str, raw_value: str):
    """Coerce a ``--knob`` CLI string to Config field *field_name*'s declared type.

    Generalizes the sweep (Task A0.2, PM-4) from a hardcoded
    ``VAD_LOW_FLOOR_STREAK``-only int coercion to ANY scalar
    ``scarecrow.config.Config`` field, via ``dataclasses.fields``
    introspection of the field's annotated type rather than a
    field-specific parser duplicated here.

    Deliberately restricted to ``bool``/``int``/``float``/``str`` --
    ``Config`` also has ``Path``/``Path | None``/``float | None`` fields
    (e.g. ``DEFAULT_RECORDINGS_DIR``, ``OBSIDIAN_VAULT_DIR``,
    ``SUMMARIZER_MLX_KV_BITS``) that aren't meaningful sweep knobs for this
    harness; rejecting them here, by declared type, keeps the error at
    argument-resolution time instead of a confusing failure deeper in the
    replay loop.

    Every failure path raises ``ValueError`` with an actionable message --
    never a bare ``TypeError`` -- and always BEFORE any
    corpus/replay/decode work runs (the gate's "no TypeError at gated
    drain" requirement: invalid ``--knob`` input must be rejected here, at
    resolution, not deep inside ``_soft_drain_mic``/``_boundary_drain_*``).

    Args:
        field_name: A ``scarecrow.config.Config`` dataclass field name,
            e.g. ``"VAD_LOW_FLOOR_STREAK"``.
        raw_value: The CLI string to coerce, e.g. ``"0.001"``.

    Returns:
        The coerced value, typed per the field's annotation (e.g. ``0.001``
        as ``float``, not the string ``"0.001"``).

    Raises:
        ValueError: *field_name* isn't a ``Config`` field, the field's
            declared type isn't one of ``bool``/``int``/``float``/``str``,
            or *raw_value* can't be parsed as that type.
    """
    from scarecrow.config import Config

    fields_by_name = {f.name: f for f in fields(Config)}
    matched = fields_by_name.get(field_name)
    if matched is None:
        valid = ", ".join(sorted(fields_by_name))
        raise ValueError(
            f"--knob: {field_name!r} is not a scarecrow.config.Config "
            f"field. Valid fields: {valid}"
        )

    field_type = matched.type
    if field_type not in _SUPPORTED_KNOB_TYPES:
        raise ValueError(
            f"--knob: {field_name!r} is typed {field_type!r}, which --knob "
            "doesn't support -- only bool/int/float/str Config fields can "
            "be swept"
        )

    if field_type is bool:
        normalized = raw_value.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
        raise ValueError(
            f"--knob {field_name}={raw_value!r}: not a valid boolean "
            "(use true/false, 1/0, yes/no, or on/off)"
        )
    if field_type is int:
        try:
            return int(raw_value)
        except ValueError:
            raise ValueError(
                f"--knob {field_name}={raw_value!r}: not a valid integer"
            ) from None
    if field_type is float:
        try:
            return float(raw_value)
        except ValueError:
            raise ValueError(
                f"--knob {field_name}={raw_value!r}: not a valid float"
            ) from None
    return raw_value  # field_type is str


def _resolve_fresh_config_for_field(field_name: str, raw_value: str):
    """Build a FRESH ``Config()`` with *field_name* resolved to *raw_value*.

    Generalizes ``_resolve_fresh_config_for_streak`` (Task A0.2, PM-4) from
    a hardcoded ``SCARECROW_VAD_LOW_FLOOR_STREAK``-only override to any
    scalar ``Config`` field: sets ``f"SCARECROW_{field_name}"`` in
    ``os.environ``, then constructs a brand-new ``Config()`` -- never
    reuses or mutates an existing instance, matching the C.5/PM-6 "fresh
    pipeline per run" requirement -- and asserts the resolved value
    actually round-trips. This is the runtime analog of
    ``tests/test_efficacy_vad_streak_variation.py``'s hermetic PM-6 check:
    that one proves two fresh ``Config()``s resolve differently in
    isolation; this one proves the SAME thing holds for the actual value
    each knob value in a real sweep run will use.

    *raw_value* is coerced (via ``_coerce_knob_value``) BEFORE the env var
    is even set, so a malformed value fails loudly here -- not silently as
    a stale default a broken/unsupported env override left in place (e.g.
    a field whose ``SCARECROW_<FIELD>`` name doesn't actually match its
    real env var): the round-trip assert below still catches that case, just
    as it always did for the streak-only version.

    Returns:
        ``(cfg, coerced_value)`` -- *coerced_value* is the typed value
        (e.g. ``0.001`` as ``float``), useful for sweep-table keys.
    """
    coerced_value = _coerce_knob_value(field_name, raw_value)

    env_name = f"SCARECROW_{field_name}"
    os.environ[env_name] = raw_value
    from scarecrow.config import Config

    cfg = Config()
    actual = getattr(cfg, field_name)
    if actual != coerced_value:
        raise AssertionError(
            f"fresh Config() resolved {field_name}={actual!r}, expected "
            f"{coerced_value!r} -- {env_name} env override missing or "
            "broken in scarecrow/config.py"
        )
    return cfg, coerced_value


def _parse_knob_arg(raw: str) -> tuple[str, list[str]]:
    """Parse a ``--knob FIELD=v1,v2,...`` CLI argument.

    Args:
        raw: e.g. ``"VAD_LOW_FLOOR_STREAK=1,2,3"`` or
            ``"PDF_RENDER_TIMEOUT_SECONDS=0.001"``.

    Returns:
        ``(field_name, [value_strings])`` -- values are left as raw
        strings; type coercion happens later, per-value, in
        ``_coerce_knob_value`` (single source of truth for the
        field-name-to-type lookup).

    Raises:
        argparse.ArgumentTypeError: malformed ``FIELD=v1,v2`` syntax
            (missing ``=``, empty field name, or empty value list) --
            rejected at argument-PARSING time, before any Config/replay
            work runs.
    """
    if "=" not in raw:
        raise argparse.ArgumentTypeError(
            f"--knob {raw!r}: expected FIELD=v1,v2,... (e.g. "
            "VAD_LOW_FLOOR_STREAK=1,2,3)"
        )
    field_name, _, values_part = raw.partition("=")
    field_name = field_name.strip()
    values = [v.strip() for v in values_part.split(",") if v.strip()]
    if not field_name or not values:
        raise argparse.ArgumentTypeError(
            f"--knob {raw!r}: expected FIELD=v1,v2,... with a non-empty "
            "field name and at least one value"
        )
    return field_name, values


def _resolve_knob_selection(
    *,
    knob: tuple[str, list[str]] | None,
    streak: list[int] | None,
    sweep: bool,
    default_streak: int,
) -> tuple[str, list[str]]:
    """Resolve ``--knob`` / the deprecated ``--streak``/``--sweep`` aliases
    to a single ``(field_name, [raw value strings])`` pair.

    Thin, side-effect-free precedence resolution -- factored out of
    ``main()`` so it's unit-testable without constructing an
    ``argparse.Namespace`` or running the full CLI.

    Precedence: ``sweep`` > ``streak`` > ``knob`` > the
    ``VAD_LOW_FLOOR_STREAK`` default. argparse's mutually-exclusive group
    (see ``main()``) already guarantees at most one of ``knob``/``streak``/
    ``sweep`` is set on a real CLI invocation, so this ordering only
    matters for a caller (e.g. a test) that violates that invariant.
    """
    if sweep:
        return "VAD_LOW_FLOOR_STREAK", ["1", "2", "3"]
    if streak:
        return "VAD_LOW_FLOOR_STREAK", [str(s) for s in streak]
    if knob:
        return knob
    return "VAD_LOW_FLOOR_STREAK", [str(default_streak)]
