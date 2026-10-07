"""Excerpt embeddings share the 3.1 canonical buffer and carry exact provenance."""

import pytest

from scarecrow.diarizer.excerpt_embeddings import (
    ExcerptEmbeddingError,
    build_provenance,
    embed_excerpt,
)
from scarecrow.voice_clip_transport import PCMPageAssembler, PCMPageProducer
from scarecrow.voice_inference_supervisor import VoiceInferenceSupervisor
from tests._voice_inference_support import SOURCE_DIGEST, make_pcm, make_pin


@pytest.fixture(scope="module")
def sup():
    s = VoiceInferenceSupervisor(make_pin(), job_deadline_s=10)
    yield s
    s.stop()


def test_playback_and_embedding_share_identical_buffer_digest(sup):
    pcm = make_pcm(frames=40000, channels=2, rate=16000)  # multi-page
    producer = PCMPageProducer(pcm)
    assembler = PCMPageAssembler(producer.manifest)
    offset = 0
    while offset < pcm.metadata.total_bytes:
        page = producer.page(offset)
        assembler.accept(page)
        offset += len(page.data)
    played = assembler.finish()  # what native playback verifies and schedules
    emb = embed_excerpt(sup, played, source_digest=SOURCE_DIGEST, timeout_s=20)
    prov = emb.provenance
    assert played.metadata.sha256 == pcm.metadata.sha256 == prov.artifact_sha256
    assert (prov.source_start_frame, prov.frame_count) == (100, 40000)
    assert (prov.sample_rate, prov.channels) == (16000, 2)
    assert prov.extraction_kind == "excerpt" and prov.source_digest == SOURCE_DIGEST
    assert prov.model_id == "synthetic-model" and prov.model_revision == "rev-1"


def test_embedding_is_deterministic_for_same_buffer(sup):
    pcm = make_pcm()
    a = embed_excerpt(sup, pcm, source_digest=SOURCE_DIGEST, timeout_s=20)
    b = embed_excerpt(sup, pcm, source_digest=SOURCE_DIGEST, timeout_s=20)
    assert a == b


def test_different_span_changes_provenance_and_vector(sup):
    a = embed_excerpt(sup, make_pcm(seed=1), source_digest=SOURCE_DIGEST, timeout_s=20)
    b = embed_excerpt(
        sup, make_pcm(seed=2, start=999), source_digest=SOURCE_DIGEST, timeout_s=20
    )
    assert a.vector != b.vector
    assert a.provenance.source_start_frame != b.provenance.source_start_frame


def test_centroid_or_other_extraction_is_refused(sup):
    for kind in ("centroid", "cluster_centroid", ""):
        with pytest.raises(ExcerptEmbeddingError):
            build_provenance(
                make_pcm(), sup, source_digest=SOURCE_DIGEST, extraction_kind=kind
            )


def test_worker_failure_raises_not_partial():
    bad = VoiceInferenceSupervisor(make_pin(identity=["x", "y", "z"]))
    try:
        with pytest.raises(ExcerptEmbeddingError, match="load_failed"):
            embed_excerpt(bad, make_pcm(), source_digest=SOURCE_DIGEST, timeout_s=20)
    finally:
        bad.stop()
