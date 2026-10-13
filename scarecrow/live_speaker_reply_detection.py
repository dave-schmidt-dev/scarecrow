"""Runtime seam for splitting roster detections around short replies."""

from __future__ import annotations

import numpy as np

from .live_speaker_changes import active_ops, speech_seconds, unit
from .live_speaker_labels import append_ops, fold, journal_transaction, read_ops
from .live_speaker_reply_split import (
    at_words_for,
    candidate_groups,
    reply_parts,
    word_span,
)
from .live_speaker_roster import active_members, member_resolver, placeholder_id
from .live_speaker_roster_detection import (
    VECTOR_CACHE_SIZE,
    CachedVector,
    current_bindings,
    hidden_entries,
    is_removed,
)
from .live_speaker_split import sub_entry_ids


def emit_roster_reply_split(
    detector, session, entry_id, source, audio, rate, words, embedder
) -> bool:
    """Split roster evidence around directly embedded, short reply groups."""
    rs = session.roster
    cached = rs.vectors.get(entry_id) if rs is not None else None
    if (
        rs is None
        or cached is None
        or not cached.reliable
        or not detector._current(session)
    ):
        return False
    duration = len(audio) / rate
    groups = candidate_groups(words, duration)
    vectors = {}
    for start, end in groups:
        if not detector._current(session):
            return False
        first, last = word_span(words[start]), word_span(words[end - 1])
        if first is None or last is None:
            return False
        begin, finish = first[0], last[1]
        pcm = audio[int(begin * rate) : int(finish * rate)]
        if speech_seconds(pcm, rate) < 0.3:
            continue
        vector = unit(embedder.embed(pcm, rate))
        with detector._lock:
            detector.embeddings += 1
        if vector is not None:
            vectors[(start, end)] = vector
    if not vectors or not detector._current(session):
        return False
    clusters = rs.clusters.get(source, [])
    matches = reply_parts(vectors, cached.cluster, clusters)
    selected, n_words = [], len(words)
    for group, _cluster in matches:
        if len(at_words_for([*selected, group], n_words)) <= 3:
            selected.append(group)
    at_words = at_words_for(selected, n_words)
    if not selected or not at_words:
        return False

    entries = list(session.entry_sources.items())
    with journal_transaction(session.session_dir) as tx:
        ops = read_ops(session.session_dir)[0]
        active = active_ops(ops)
        members = active_members(active)
        if not members or is_removed(hidden_entries(active), entry_id):
            return False
        if not detector._current(session):
            return False
        folded = fold(ops, entries)
        line_owner = folded.assignments.get(entry_id)
        line_cluster = next((c for c in clusters if c.key == cached.cluster), None)
        if line_owner is None or line_cluster is None or entry_id in folded.splits:
            return False
        bindings = current_bindings(active, member_resolver(active, members))

        def owner(cluster):
            bound = bindings.get((source, cluster.key))
            if bound:
                return bound[0]
            if cluster.placeholder:
                return placeholder_id(source, int(cluster.key.rsplit(":", 1)[1]))
            if cluster.pin:
                return folded.assignments.get(cluster.pin, line_owner)
            return next(
                (
                    folded.assignments[str(op.get("entry_id", ""))]
                    for op in reversed(active)
                    if op.get("op") == "detect"
                    and op.get("cluster") == cluster.key
                    and str(op.get("entry_id", "")) in folded.assignments
                ),
                line_owner,
            )

        owners = {cluster.key: owner(cluster) for cluster in clusters}
        confidence = next(
            (
                float(op.get("confidence", 0.0))
                for op in reversed(active)
                if op.get("op") == "detect"
                and op.get("entry_id") == entry_id
                and op.get("cluster") == cached.cluster
            ),
            0.0,
        )
        chosen = {group: cluster for group, cluster in matches if group in selected}
        bounds = [0, *at_words, n_words]
        child_ids = sub_entry_ids(entry_id, at_words)
        operations = [{"op": "split", "entry_id": entry_id, "at_words": at_words}]
        child_cache = []
        for index, child_id in enumerate(child_ids):
            span = (bounds[index], bounds[index + 1])
            cluster = chosen.get(span, line_cluster)
            vector = vectors.get(span, cached.vector)
            score = (
                float(np.dot(vector, unit(cluster.centroid)))
                if span in chosen
                else confidence
            )
            operations.append(
                {
                    "op": "detect",
                    "entry_id": child_id,
                    "speaker_id": owners.get(cluster.key, line_owner),
                    "confidence": round(min(1.0, max(0.0, score)), 4),
                    "cluster": cluster.key,
                }
            )
            child_cache.append((child_id, cluster.key, vector))
        try:
            written = append_ops(
                session.session_dir, operations, entries=entries, transaction=tx
            )
        except ValueError:
            return False
        if len(written) != len(operations):
            return False
    session.job_ids = child_ids
    session.covered.discard(entry_id)
    session.covered.update(child_ids)
    rs.vectors.pop(entry_id, None)
    for child_id, cluster_key, vector in child_cache:
        rs.vectors[child_id] = CachedVector(source, cluster_key, vector, False)
    while len(rs.vectors) > VECTOR_CACHE_SIZE:
        rs.vectors.popitem(last=False)
    return True
