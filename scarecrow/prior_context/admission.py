"""Post-stop admission integration: the frozen prior-context block.

The block is built once, when the summary admission is frozen, and appended
to the admitted ``context`` (the permanent-context channel), so targeted
edits, task refinement and recovery reuse exactly the same text. A recording
with no confirmed link (or whose links all fail to load) admits a byte-
identical request to one made without this feature.

Admission runs while this recording's trash-fence permit is held, so every
earlier recording is read with a short lock timeout under one overall
deadline; a linked recording that is trashed, locked, moving or missing is
dropped whole and listed in the evidence. Nothing here raises.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .block import EMPTY, PriorBlock, build_block, poststop_budget
from .identity import recording_key
from .library import is_available
from .signature import signature_for
from .text import tokens, top_keywords
from .title import recording_title

log = logging.getLogger(__name__)

#: Overall budget for reading every linked recording during admission.
ADMISSION_DEADLINE = 3.0
#: Per-recording lock wait, well under the store's 10 s default.
LOCK_TIMEOUT = 1.0
MAX_TERMS = 60


@dataclass(frozen=True)
class AdmissionBlock:
    """The block to append plus its admission evidence."""

    block: PriorBlock = EMPTY
    unavailable_keys: tuple[str, ...] = ()
    budget_chars: int = 0
    linked: bool = False
    sources: tuple[dict, ...] = ()
    rich_text: str = ""

    @property
    def text(self) -> str:
        """The rendered block text (empty when nothing is used)."""
        return self.block.text

    def evidence(self) -> dict | None:
        """Evidence for used or budget-dropped links, else ``None``."""
        if not self.block.text and not self.block.dropped_keys:
            return None
        return {
            "schema": 1,
            **self.block.evidence(),
            "unavailable_link_keys": list(self.unavailable_keys),
            "budget_chars": self.budget_chars,
        }


def window_tokens(job, context_budget: int | None) -> int | None:
    """The admitted window, else the model's maximum window, else ``None``."""
    if context_budget:
        return context_budget
    try:
        from scarecrow.summarizer.context_window import context_cap

        return context_cap(Path(job.selection.asset.path))
    except Exception:
        return None


def current_terms(store, session_dir: Path) -> tuple[str, ...]:
    """Content words of the recording being summarized (excerpt choice)."""
    try:
        recording_id = Path(session_dir).name
        revision = store.load_document(recording_id).revision
        snapshot = store.snapshot_for_job(recording_id, revision).to_dict()
    except Exception:
        log.info("Prior-context terms unavailable for excerpt choice")
        return ()
    texts = [recording_title(session_dir)]
    texts += [
        str(a.get("text") or "")
        for a in snapshot.get("annotations", []) or []
        if str(a.get("tag", "")).upper() == "CONTEXT"
    ]
    texts += [
        str(e.get("text") or "") for e in snapshot.get("effective_transcript", [])
    ]
    return tuple(dict.fromkeys(tokens(texts[0]) + top_keywords(texts[1:], MAX_TERMS)))


def admission_block(
    store,
    session_dir: Path,
    job,
    context_budget: int | None,
    *,
    deadline_s: float = ADMISSION_DEADLINE,
    clock: Callable[[], float] = time.monotonic,
    max_chars: int | None = None,
) -> AdmissionBlock:
    """Build the prior-context block for one post-stop admission.

    Args:
        store: The library's ``RecordingDocumentStore``.
        session_dir: The recording being admitted.
        job: Its frozen ``SummaryJob`` (for chars-per-token and the model).
        context_budget: The requested window, or ``None`` when derived later.
        deadline_s: Overall budget for reading linked recordings.
        clock: Monotonic clock (tests inject one).
        max_chars: Optional configured budget override, within the hard ceiling.

    Returns:
        The block and evidence; an empty block when nothing is linked.
    """
    from scarecrow.prior_context.connections import resolve_effective_connections

    deadline = clock() + deadline_s
    effective = resolve_effective_connections(
        store, session_dir, deadline=deadline, clock=clock
    )
    links = effective.confirmed
    if not links:
        return AdmissionBlock()
    try:
        cpt = job.generation.chars_per_token
    except AttributeError:
        cpt = 4
    if max_chars is None:
        from scarecrow.config import config

        max_chars = config.PRIOR_CONTEXT_POSTSTOP_MAX_CHARS
    budget = poststop_budget(window_tokens(job, context_budget), cpt, max_chars)
    sources = []
    unavailable = list(effective.unavailable_keys)
    for link in links:
        if clock() >= deadline:
            unavailable.append(link.target_key)
            continue
        path = link.resolved_path
        if (
            path is None
            or not path.is_dir()
            or path.is_symlink()
            or recording_key(path) != link.target_key
            or not is_available(store, path)
        ):
            unavailable.append(link.target_key)
            continue
        remaining = deadline - clock()
        if remaining <= 0:
            unavailable.append(link.target_key)
            continue
        signature = signature_for(
            store, path, lock_timeout=min(LOCK_TIMEOUT, remaining)
        )
        if (
            signature is None
            or signature.recording_key != link.target_key
            or clock() >= deadline
        ):
            unavailable.append(link.target_key)
            continue
        sources.append(signature.source())
    terms = current_terms(store, session_dir) if sources and clock() < deadline else ()
    block = build_block(sources, terms=terms, max_chars=budget)
    if unavailable:
        log.info("Prior-context: %d linked recording(s) unavailable", len(unavailable))
    from scarecrow.rich_transcript.connected_sources import freeze_connected_sources

    frozen = freeze_connected_sources(
        store,
        links,
        block.used_keys,
        terms,
        deadline=deadline,
        budget_chars=budget,
        clock=clock,
    )
    rich_text = block.text
    if frozen:
        import json

        from scarecrow.rich_transcript.connected_sources import model_row

        used = {source["reference"]["recording_key"] for source in frozen}
        cost = len(json.dumps(list(map(model_row, frozen)), ensure_ascii=False))
        # Unproved earlier hints remain useful and explicitly uncited. Charge
        # them and the source rows to the same original prior-context budget.
        rich_text = build_block(
            [
                source
                for source in sources
                if source.key in block.used_keys and source.key not in used
            ],
            terms=terms,
            max_chars=max(0, budget - cost),
        ).text
    return AdmissionBlock(
        block,
        tuple(dict.fromkeys(unavailable)),
        budget,
        linked=True,
        sources=frozen,
        rich_text=rich_text,
    )


def admit_with_prior_context(
    store,
    recording_id: str,
    session_dir: Path,
    job,
    *,
    admission_id_factory: Callable[[], str],
    context_budget: int | None,
    context: str | None,
    task_guidance,
    live_draft,
    template,
):
    """Freeze generation inputs together with prior-context text and evidence."""
    rich_context = context
    prior = admission_block(store, session_dir, job, context_budget)
    if prior.text:
        context = f"{context}\n\n{prior.text}" if context else prior.text
    if prior.sources and prior.rich_text:
        rich_context = (
            f"{rich_context}\n\n{prior.rich_text}" if rich_context else prior.rich_text
        )
    revision = store.load_document(recording_id).revision
    from scarecrow.summarizer.generation import admit_generation

    return admit_generation(
        store,
        recording_id,
        revision,
        job,
        admission_id=admission_id_factory(),
        context_budget=context_budget,
        context=context,
        task_guidance=task_guidance,
        live_draft=live_draft,
        template=template,
        prior_context=prior.evidence(),
        connected_sources=prior.sources,
        rich_context=rich_context,
    )
