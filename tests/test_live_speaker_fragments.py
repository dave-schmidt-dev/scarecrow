"""Short-fragment voices: a second voice that only speaks briefly is not lost.

LIVE-SPEAKER-UNCONFIRMED retest shape: a dominant voice plus a second voice
whose short fragments score about 0.33 against each other and well under 0.55
against the main voice, so no pair ever met the strict provisional bar.
All model-free: vectors are synthetic and the embedder is scripted.
"""

import queue

import numpy as np

from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
from scarecrow.live_speaker_labels import fold, read_ops
from scarecrow.live_speaker_provisional import (
    FRAGMENT_MATCH_THRESHOLD,
    MAX_LOOSE_PARENTS,
    PROVISIONAL_MATCH_THRESHOLD,
    ProvisionalPool,
)
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detector,
    tone,
    wait_for,
)

DIM = 256


def basis(n):
    vec = np.zeros(DIM)
    vec[n] = 1.0
    return vec


def blend(main, shared, unique):
    """Unit vector: ``main`` on axis 0, ``shared`` on axis 5, the rest unique."""
    vec = np.zeros(DIM)
    vec[0], vec[5] = main, shared
    vec[10 + unique] = np.sqrt(1.0 - main**2 - shared**2)
    return vec


def second_voice(i):
    """Fragments of one voice: cosine ~0.34 to each other, 0.2 to the main voice."""
    return blend(0.2, 0.55, i)


def main_voice():
    return basis(0)


def fresh(tmp_path):
    state = _Session(tmp_path, queue.Queue())
    det = LiveSpeakerDetector(library_loader=lambda: None)
    det._session = state
    return det, state


def feed(det, state, entry, vector, *, short=True):
    det._emit_detect(state, entry, "mic", vector, short=short)


def folded(tmp_path, state):
    entries = [(e, s) for e, s in state.entry_sources.items()]
    return fold(read_ops(tmp_path)[0], entries)


def confirm_main(det, state):
    for n in range(3):
        feed(det, state, f"main{n}", main_voice(), short=False)
    assert len(state.clusters["mic"]) == 1


def test_synthetic_vectors_match_the_retest_shape():
    sims = [
        float(second_voice(i) @ second_voice(j)) for i in range(4) for j in range(i)
    ]
    assert all(FRAGMENT_MATCH_THRESHOLD < s < 0.40 for s in sims)
    assert all(
        float(second_voice(i) @ main_voice()) < PROVISIONAL_MATCH_THRESHOLD
        for i in range(4)
    )


def test_second_voice_fragments_form_one_provisional_speaker_main_unchanged(tmp_path):
    det, state = fresh(tmp_path)
    confirm_main(det, state)
    frag = 0
    for n in range(3, 13):  # the main voice keeps talking around the fragments
        feed(det, state, f"main{n}", main_voice(), short=False)
        if n % 2 == 0 or n == 3:
            frag += 1
            feed(det, state, f"frag{frag}", second_voice(frag))
    result = folded(tmp_path, state)
    main_ids = {result.assignments[f"main{n}"] for n in range(13)}
    assert len(main_ids) == 1
    main_id = main_ids.pop()
    assert result.speakers[main_id]["provisional"] is False
    frags = [f"frag{k}" for k in range(1, frag + 1)]
    ids = {result.assignments[f] for f in frags}
    assert len(ids) == 1, (
        "every fragment (including the first, by backfill) shares one voice"
    )
    voice_id = ids.pop()
    assert voice_id != main_id and not voice_id.startswith("ls:unknown:")
    assert result.speakers[voice_id]["provisional"] is True
    assert result.speakers[voice_id]["name"].startswith("Speaker ")
    # Many parents in, still provisional: no confirmed cluster was built from
    # weak evidence, and the pool voice keeps absorbing later fragments.
    assert len(state.clusters["mic"]) == 1
    assert len(state.provisional.sources["mic"]) == 1
    assert state.provisional.sources["mic"][0].loose
    feed(det, state, "frag_late", second_voice(7))
    assert folded(tmp_path, state).assignments["frag_late"] == voice_id


def test_same_fragments_of_normal_length_still_need_the_strict_bar(tmp_path):
    det, state = fresh(tmp_path)
    confirm_main(det, state)
    for i in range(5):
        feed(det, state, f"frag{i}", second_voice(i), short=False)
    result = folded(tmp_path, state)
    assert all(
        result.assignments[f"frag{i}"].startswith("ls:unknown:") for i in range(5)
    )


def test_one_off_and_noise_fragments_are_not_promoted(tmp_path):
    det, state = fresh(tmp_path)
    confirm_main(det, state)
    feed(det, state, "one_off", second_voice(0))
    rng = np.random.default_rng(7)
    for i in range(8):  # unrelated noise: mutual cosine near 0, far under 0.30
        noise = rng.normal(size=DIM)
        feed(det, state, f"noise{i}", noise / np.linalg.norm(noise))
    result = folded(tmp_path, state)
    for entry in ["one_off", *[f"noise{i}" for i in range(8)]]:
        assert result.assignments[entry].startswith("ls:unknown:")
    assert not any(s["provisional"] for s in result.speakers.values())
    assert not any(v.loose or v.stable for v in state.provisional.sources["mic"])


def test_fragment_closer_to_the_main_voice_is_not_split_off(tmp_path):
    """Short main-voice fragments (0.5 to main) must not found a second voice."""
    det, state = fresh(tmp_path)
    confirm_main(det, state)
    for i in range(5):
        feed(det, state, f"edge{i}", blend(0.5, 0.45, i))
    result = folded(tmp_path, state)
    assert all(
        result.assignments[f"edge{i}"].startswith("ls:unknown:") for i in range(5)
    )
    assert not any(s["provisional"] for s in result.speakers.values())


def test_loose_join_does_not_unconfirm_a_strong_voice():
    pool = ProvisionalPool()
    for parent in "abc":
        pool.observe("mic", parent, f"{parent}1", basis(1), 0.55)
    voice = pool.sources["mic"][0]
    assert voice.confirmed
    weak = 0.4 * basis(1) + np.sqrt(1 - 0.4**2) * basis(2)
    joined, _, confirmed, _ = pool.observe(
        "mic", "d", "d1", weak, 0.55, short=True, confirmed_score=0.0
    )
    assert joined is voice and confirmed and not voice.loose


def test_loose_voice_caps_parent_growth():
    pool = ProvisionalPool()
    for i in range(MAX_LOOSE_PARENTS + 6):
        pool.observe(
            "mic",
            f"p{i}",
            f"p{i}",
            second_voice(i),
            0.55,
            short=True,
            confirmed_score=0.0,
        )
    voice = pool.sources["mic"][0]
    assert len(pool.sources["mic"]) == 1
    assert voice.loose and len(voice.parents) == MAX_LOOSE_PARENTS


def test_pipeline_marks_short_turns_and_leaves_long_turns_strict(tmp_path):
    """Through ``_process``: a missing ``short`` hand-off would fail here."""
    vectors = [main_voice()] * 3 + [second_voice(i) for i in range(4)]
    det = detector(FakeEmbedder(vectors))
    det.begin(tmp_path)
    active = det._session
    for index in range(len(vectors)):
        # tone(1.2) holds under 1.5 s of speech, so these are short fragments.
        pcm = tone(2.0) if index < 3 else tone(1.2)
        assert det.submit(f"turn_{index}", "mic", pcm, RATE)
        wait_for(
            lambda i=index: (
                det.embeddings >= i + 1 and active.jobs.empty() and det._in_flight == 0
            )
        )
    det.end()
    result = fold(
        read_ops(tmp_path)[0], [(f"turn_{i}", "mic") for i in range(len(vectors))]
    )
    main_id = result.assignments["turn_0"]
    assert {result.assignments[f"turn_{i}"] for i in range(3)} == {main_id}
    voice_id = result.assignments["turn_3"]
    assert voice_id != main_id and not voice_id.startswith("ls:unknown:")
    assert {result.assignments[f"turn_{i}"] for i in range(3, 7)} == {voice_id}
    assert result.speakers[voice_id]["provisional"] is True


def test_pipeline_long_turns_with_weak_scores_stay_unidentified(tmp_path):
    vectors = [main_voice()] * 3 + [second_voice(i) for i in range(4)]
    det = detector(FakeEmbedder(vectors))
    det.begin(tmp_path)
    active = det._session
    for index in range(len(vectors)):
        assert det.submit(f"turn_{index}", "mic", tone(2.0), RATE)
        wait_for(
            lambda i=index: (
                det.embeddings >= i + 1 and active.jobs.empty() and det._in_flight == 0
            )
        )
    det.end()
    result = fold(
        read_ops(tmp_path)[0], [(f"turn_{i}", "mic") for i in range(len(vectors))]
    )
    assert all(
        result.assignments[f"turn_{i}"].startswith("ls:unknown:") for i in range(3, 7)
    )
