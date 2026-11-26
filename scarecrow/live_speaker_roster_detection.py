"""Roster-mode speaker classification for the live detector.

While the journal holds an active ``roster`` op the speaker set is closed (see
``live_speaker_roster``). Detection then skips the split probe, the human gate,
the provisional pool, promotion and ``ls:unknown``, and clusters each source
into voices instead:

* A vector joins its source's nearest cluster at ``ROSTER_JOIN`` cosine (0.45)
  or more; a cluster's centroid adapts to vectors at ``ROSTER_CHANGE`` (0.50)
  or more. Roster mode does not reuse the open-set bars (0.55 / 0.70): two
  lines of one voice have a median cosine of 0.66-0.74 and a 25th percentile
  of 0.53-0.69, so a 0.55 join opens duplicate clusters of one voice, those
  fill the capacity, and a real voice never gets a cluster of its own, while a
  0.70 change bar almost never adapts a centroid.
  A source holds at most one member cluster per pool member: the members whose
  home is that source or ``any``, or the whole roster when none match. At
  capacity, a vector below ``ROSTER_NEW_VOICE`` opens an unbound placeholder
  (up to ``MAX_PLACEHOLDERS``); other vectors are forced into the nearest cluster.
* A new cluster gets an auto ``bind`` to the best library match among the
  pool members no cluster of the source holds yet (library evidence is
  optional and may be empty), else the next such member in roster order.
* Every entry gets a ``detect`` with its cluster key and either the bound member
  or that cluster's ``ls:voice:<source>:<n>`` placeholder id. A line with fewer
  than 3 words or under 1.5 s of speech inherits the previous same-source entry's
  cluster instead of joining or creating by vector. So does a top-two cluster
  margin under 0.05, but only when the best cluster reaches the join bar.

Bindings are never cached: each transaction re-derives them from the reconciled
journal (latest human bind, else latest auto bind, superseded member ids mapped
by name), so a roster edit rebuilds them. A regular cluster whose member left
the roster is rebound; an originally-placeholder cluster stays unbound if its
human-picked member leaves. Clusters learn labels only from human provenance
(``LiveSpeakerState.human_entries``): a line-only human ``assign`` seeds a
pinned cluster from that line's cached vector; auto binds and detects never
teach a cluster anything. A removed line (an active ``exclude``, split children
included) teaches nothing: it seeds no pin, and one that reaches the detector
already removed is skipped, so it neither opens a cluster nor moves a centroid.

The detector is the only writer of cluster state. :func:`roster_pick` only reads
it, to turn a member pick into a voice-wide human ``bind`` (decision 3). A line
that inherited its cluster has no vector evidence for it, so a pick on it stays
line-only and never seeds a pinned cluster. :func:`roster_pick` gates a
voice-wide human bind on the picked line's cosine to its cluster reaching
``rs.join``, so the lower ``ROSTER_JOIN`` lets more picks relabel a whole voice.
"""

from __future__ import annotations

import re
from collections import Counter, OrderedDict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import numpy as np

from .live_speaker_changes import active_ops, speech_seconds, unit
from .live_speaker_labels import (
    append_op,
    append_ops,
    fold,
    journal_transaction,
    read_ops,
)
from .live_speaker_roster import (
    active_members,
    effective_bindings,
    member_resolver,
    placeholder_id,
)
from .live_speaker_split import split_parent

VECTOR_CACHE_SIZE = 2000
MIN_WORDS = 3
MIN_SPEECH_SECONDS = 1.5
MIN_MARGIN = 0.05
ROSTER_JOIN = 0.45  # cosine to join a cluster; the open-set 0.55 starves capacity
ROSTER_CHANGE = 0.50  # cosine at which a cluster's centroid adapts
ROSTER_NEW_VOICE = 0.30  # below this at capacity, open an unmatched placeholder
MAX_PLACEHOLDERS = 8
_KEY = re.compile(r"^c:(?:mic|sys):(\d+)$")


class CachedVector(NamedTuple):
    """One roster-mode entry: its source, cluster key, vector and trust."""

    source: str
    cluster: str
    vector: np.ndarray
    reliable: bool  # False for inherited lines: no vector chose their cluster


@dataclass
class RosterCluster:
    """One voice of a source; ``pin`` is the seed entry of a pinned cluster."""

    key: str
    centroid: np.ndarray
    count: int = 1
    pin: str | None = None
    placeholder: bool = False


@dataclass
class RosterState:
    """Per-session roster-mode state: clusters, vector cache, inheritance."""

    join: float
    change: float
    clusters: dict[str, list[RosterCluster]] = field(default_factory=dict)
    vectors: OrderedDict[str, CachedVector] = field(default_factory=OrderedDict)
    last_cluster: dict[str, str] = field(default_factory=dict)
    issued: dict[str, int] = field(default_factory=dict)
    scanned: bool = False


def is_short(words: Sequence | None, audio: np.ndarray, rate: int) -> bool:
    """True when a line is too short to trust its voice vector."""
    few_words = words is not None and len(words) < MIN_WORDS
    return few_words or speech_seconds(audio, rate) < MIN_SPEECH_SECONDS


def pool_for(members: Sequence[Mapping[str, str]], source: str):
    """Members a source can hold: home matches, else the whole roster."""
    return [m for m in members if m["home"] in (source, "any")] or list(members)


def current_bindings(active, resolve) -> dict[tuple[str, str], tuple[str, str]]:
    """``(source, cluster) -> (member, by)`` as the fold resolves the binds."""
    found = effective_bindings(active, resolve)
    return {key: (member, by) for key, (member, by, _) in found.items()}


def hidden_entries(active) -> frozenset[str]:
    """Entry ids targeted by a non-undone ``exclude`` (``active`` is undo-resolved)."""
    return frozenset(
        str(op.get("entry_id")) for op in active if op.get("op") == "exclude"
    )


def is_removed(hidden: frozenset[str], entry_id: str) -> bool:
    """True for an excluded entry or a split child of one."""
    return entry_id in hidden or split_parent(entry_id) in hidden


def _choose_member(pool, load: Counter, vector, library) -> str:
    """Best library match among unbound pool members, else the first unbound."""
    free = [m for m in pool if not load[m["id"]]]
    if not free:  # over capacity: least loaded keeps every member in play
        low = min(load[m["id"]] for m in pool)
        free = [m for m in pool if load[m["id"]] == low]
    if library is not None:
        names = {m["name"].casefold(): m["id"] for m in free}
        try:
            matches = library.match(vector)
            from .speaker_identity_projection import project_speaker_matches

            path = getattr(library, "_path", None)
            matches = project_speaker_matches(
                matches,
                recordings_root=path.parent if path is not None else None,
            )
        except Exception:
            matches = []
        for match in matches:  # best score first
            if match.tier == "none":
                continue
            name_key = str(match.name).casefold()
            if name_key in names:
                return names[name_key]
            member_key = str(getattr(match, "member_id", "")).casefold()
            if member_key in names:
                return names[member_key]
    return free[0]["id"]


def _auto_bind(source: str, key: str, member: str) -> dict[str, object]:
    return {
        "op": "bind",
        "source": source,
        "cluster": key,
        "member": member,
        "by": "auto",
    }


def _sync_pins(rs: RosterState, ops, active, entries) -> dict[str, str]:
    """Seed or drop pinned clusters from human provenance; ``key -> member``.

    A pinned cluster lives exactly while its seed line is a human entry (a
    line-only ``assign``), so undoing the assign removes it. It is seeded from
    the line's cached vector when that vector is reliable, and its member is the
    seed line's folded speaker. An excluded seed line drops its pin; undoing
    the exclude seeds it again.
    """
    assigned = {str(op["entry_id"]) for op in active if op.get("op") == "assign"}
    if not assigned and not any(c.pin for cs in rs.clusters.values() for c in cs):
        return {}
    state = fold(ops, entries)
    human = (assigned & state.human_entries) - set(state.excluded)
    for clusters in rs.clusters.values():
        clusters[:] = [c for c in clusters if c.pin is None or c.pin in human]
    have = {c.pin for cs in rs.clusters.values() for c in cs if c.pin}
    for entry_id, _ in entries:
        cached = rs.vectors.get(entry_id)
        if entry_id in human and entry_id not in have and cached and cached.reliable:
            rs.clusters.setdefault(cached.source, []).append(
                RosterCluster(
                    f"{cached.source}:pin:{entry_id}",
                    cached.vector.copy(),
                    pin=entry_id,
                )
            )
    return {
        c.key: state.assignments[c.pin]
        for clusters in rs.clusters.values()
        for c in clusters
        if c.pin
    }


def _seed_issued(rs: RosterState, ops) -> None:
    """Never reuse a cluster key the journal already names."""
    for op in ops:
        found = _KEY.match(str(op.get("cluster", "")))
        if found and op.get("source", "") in ("mic", "sys"):
            source = str(op["source"])
            rs.issued[source] = max(rs.issued.get(source, 0), int(found.group(1)))
    rs.scanned = True


def _load(source: str, clusters, bindings) -> Counter:
    """How many of ``source``'s regular clusters each member is bound to."""
    return Counter(
        bindings[(source, c.key)][0]
        for c in clusters
        if c.pin is None and (source, c.key) in bindings
    )


def _plan(
    rs: RosterState,
    source: str,
    vector,
    short: bool,
    capacity: int,
    bound_clusters: set[str],
):
    """Return target and whether a new placeholder should open."""
    clusters = rs.clusters.setdefault(source, [])
    sims = [float(np.dot(c.centroid, vector)) for c in clusters]
    ranked = sorted(range(len(sims)), key=sims.__getitem__, reverse=True)
    margin = sims[ranked[0]] - sims[ranked[1]] if len(sims) > 1 else float("inf")
    previous = next((c for c in clusters if c.key == rs.last_cluster.get(source)), None)
    ambiguous = margin < MIN_MARGIN and sims[ranked[0]] >= rs.join
    if previous is not None and (short or ambiguous):
        return previous, sims[clusters.index(previous)], False, True, False
    member_clusters = sum(
        1
        for c in clusters
        if c.pin is None and (not c.placeholder or c.key in bound_clusters)
    )
    placeholder_count = sum(c.placeholder for c in clusters)
    if ranked and sims[ranked[0]] >= rs.join:
        best = sims[ranked[0]]
        return clusters[ranked[0]], best, best >= rs.change, False, False
    if member_clusters < capacity:
        return None, 1.0, False, False, False
    if (
        ranked
        and sims[ranked[0]] < ROSTER_NEW_VOICE
        and placeholder_count < MAX_PLACEHOLDERS
    ):
        return None, 1.0, False, False, True
    if ranked:
        best = sims[ranked[0]]
        return clusters[ranked[0]], best, best >= rs.change, False, False
    return None, 1.0, False, False, False


def plan_roster_detect(
    rs: RosterState,
    ops: Sequence[Mapping[str, object]],
    entries: list[tuple[str, str]],
    entry_id: str,
    source: str,
    vector: np.ndarray,
    *,
    short: bool,
    library,
) -> tuple[bool, list[dict[str, object]]]:
    """Plan one closed-roster detection on a caller-owned state clone.

    This planner performs no I/O. Its state argument is private to the caller;
    pass a deep copy so failed admission cannot publish partial cluster changes.
    The operation list may include earlier staged operations from the same
    atomic batch.
    """
    active = active_ops(ops)
    members = active_members(active)
    if not members:
        return False, []
    if is_removed(hidden_entries(active), entry_id):
        return True, []  # a removed line is no evidence: no cluster, no centroid
    if not rs.scanned:
        _seed_issued(rs, ops)
    bindings = current_bindings(active, member_resolver(active, members))
    pins = _sync_pins(rs, ops, active, entries)
    planned: list[dict[str, object]] = []

    def write(op: dict[str, object]) -> None:
        planned.append(op)

    for home, found in rs.clusters.items():  # member voices of a member who left
        load = _load(home, found, bindings)
        for cluster in (c for c in found if c.pin is None and not c.placeholder):
            if (home, cluster.key) not in bindings:
                pool = pool_for(members, home)
                member = _choose_member(pool, load, cluster.centroid, library)
                write(_auto_bind(home, cluster.key, member))
                bindings[(home, cluster.key)] = (member, "auto")
                load[member] += 1

    pool = pool_for(members, source)
    bound_clusters = {
        cluster for bound_source, cluster in bindings if bound_source == source
    }
    target, confidence, adapt, inherited, open_placeholder = _plan(
        rs, source, vector, short, len(pool), bound_clusters
    )
    if target is None:
        key = f"c:{source}:{rs.issued.get(source, 0) + 1}"
        if open_placeholder:
            owner = placeholder_id(source, rs.issued.get(source, 0) + 1)
        else:
            load = _load(source, rs.clusters[source], bindings)
            owner = _choose_member(pool, load, vector, library)
            write(_auto_bind(source, key, owner))
    else:
        key = target.key
        bound = bindings.get((source, key))
        if bound:
            owner = bound[0]
        elif target.placeholder:
            owner = placeholder_id(source, int(target.key.rsplit(":", 1)[1]))
        else:
            owner = pins.get(key, pool[0]["id"])
    write(
        {
            "op": "detect",
            "entry_id": entry_id,
            "speaker_id": owner,
            "confidence": round(min(1.0, max(0.0, confidence)), 4),
            "cluster": key,
        }
    )
    if target is None:
        rs.clusters[source].append(
            RosterCluster(key, vector.copy(), placeholder=open_placeholder)
        )
        rs.issued[source] = rs.issued.get(source, 0) + 1
    elif (
        adapt and (merged := unit(target.centroid * target.count + vector)) is not None
    ):
        target.centroid, target.count = merged, target.count + 1
    rs.last_cluster[source] = key
    rs.vectors[entry_id] = CachedVector(source, key, vector, not inherited)
    rs.vectors.move_to_end(entry_id)
    while len(rs.vectors) > VECTOR_CACHE_SIZE:
        rs.vectors.popitem(last=False)
    return True, planned


def publish_roster_state(target: RosterState, staged: RosterState) -> None:
    """Commit staged roster contents while keeping existing state handles live."""
    for source, existing in list(target.clusters.items()):
        planned = staged.clusters.get(source)
        if planned is None:
            existing.clear()
            del target.clusters[source]
            continue
        by_key = {cluster.key: cluster for cluster in existing}
        published = []
        for cluster in planned:
            prior = by_key.get(cluster.key)
            if prior is None:
                published.append(cluster)
                continue
            prior.centroid = cluster.centroid
            prior.count = cluster.count
            prior.pin = cluster.pin
            prior.placeholder = cluster.placeholder
            published.append(prior)
        existing[:] = published
    for source, planned in staged.clusters.items():
        if source not in target.clusters:
            target.clusters[source] = planned
    target.vectors.clear()
    target.vectors.update(staged.vectors)
    target.last_cluster.clear()
    target.last_cluster.update(staged.last_cluster)
    target.issued.clear()
    target.issued.update(staged.issued)
    target.scanned = staged.scanned


def emit_roster_detect(
    rs: RosterState,
    session_dir: Path,
    entries: list[tuple[str, str]],
    entry_id: str,
    source: str,
    vector: np.ndarray,
    *,
    short: bool,
    library,
) -> bool:
    """Journal one entry's bind (when it opens a cluster) and ``detect``.

    Returns False, writing nothing, when no roster is active so the caller can
    take the open-set path; a line that is already excluded writes nothing
    either. In-memory state changes only after the journal accepted every op;
    journal errors propagate to the caller.
    """
    with journal_transaction(session_dir) as tx:
        ops = read_ops(session_dir)[0]
        staged = deepcopy(rs)
        handled, planned = plan_roster_detect(
            staged,
            ops,
            entries,
            entry_id,
            source,
            vector,
            short=short,
            library=library,
        )
        if not handled:
            return False
        if not planned:
            return True
        written = append_ops(session_dir, planned, entries=entries, transaction=tx)
        if len(written) != len(planned):
            return False
        publish_roster_state(rs, staged)
    return True


def _roster_state(coordinator, session_dir) -> RosterState | None:
    """The live detector's roster state for ``session_dir``, if one is running."""
    sink = getattr(getattr(coordinator, "capture", None), "live_turn_sink", None)
    getter = getattr(getattr(sink, "detector", None), "roster_state", None)
    return getter(session_dir) if callable(getter) else None


def roster_pick(
    coordinator,
    session_dir: Path,
    operation: Mapping[str, object],
    entries,
    transaction,
) -> dict[str, object] | None:
    """Voice-wide human ``bind`` for a member pick on a matching line.

    Called inside the caller's journal transaction for an ``assign`` with
    ``scope: turn``. When the picked line's cached vector sits within the join
    cosine of its cluster centroid, journals ``bind {source, cluster, member,
    by: human, entry_id}`` (relabeling every earlier and later line of that
    voice) and returns it. A voice an auto bind holds on the picked member is
    displaced to the member the picked voice held; the fold derives that swap
    from the bind (``effective_bindings``), so undoing the pick restores both.
    Returns ``None`` (the caller journals the line-only
    ``assign``; the detector then seeds a pinned cluster) when no roster is
    active, the detector or the line's vector is unavailable, the line inherited
    its cluster (short or ambiguous, so no vector placed it), or the vector
    does not match its cluster.
    """
    if operation.get("op") != "assign" or operation.get("scope") != "turn":
        return None
    rs = _roster_state(coordinator, session_dir)
    cached = rs.vectors.get(str(operation.get("entry_id"))) if rs else None
    if rs is None or cached is None or not cached.reliable:
        return None
    active = active_ops(read_ops(session_dir)[0])
    members = active_members(active)
    member = operation.get("speaker_id")
    if member not in {m["id"] for m in members}:
        return None
    cluster = next(
        (c for c in rs.clusters.get(cached.source, ()) if c.key == cached.cluster),
        None,
    )
    if cluster is None or float(np.dot(cluster.centroid, cached.vector)) < rs.join:
        return None
    human = {
        "op": "bind",
        "source": cached.source,
        "cluster": cluster.key,
        "member": member,
        "by": "human",
        "entry_id": operation["entry_id"],
    }
    return append_op(session_dir, human, entries=entries, transaction=transaction)
