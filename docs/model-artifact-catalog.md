# Provisional model artifact metadata catalog

Status: `provisional_metadata_incomplete`; schema version 1. Main-selected artifact: **None**. Every repository and the local derivative have `acquisition_ready=false`. This reversible metadata candidate is neither an accepted acquisition manifest nor a configured model/default. Canonical Task 16.0 functional acceptance remains pending, including Task 12.2 acceptance. Main alone owns binding, integration, and accepted-phase decisions.

## Evidence and pinned sources

The JSON transcribes the supplied verified publisher fixtures, preserving all 22 listed files exactly. Each repository's `source` applies to all its metadata and file rows. The top-level `access_date` applies to every repository: **2026-10-02**. No new source fetch or asset read was performed for this candidate.

| Repository | Pinned originating metadata source | Access date | Listed files |
| --- | --- | --- | --- |
| `nvidia/parakeet-tdt-0.6b-v2` | [Revision `ae9ad07059c7c739ffaf932226a8fe64ae2620b0`](https://huggingface.co/api/models/nvidia/parakeet-tdt-0.6b-v2/revision/ae9ad07059c7c739ffaf932226a8fe64ae2620b0?blobs=true) | 2026-10-02 | 4 |
| `mlx-community/parakeet-tdt-0.6b-v2` | [Revision `8ae155301e23d820d82aa60d24817c900e69e487`](https://huggingface.co/api/models/mlx-community/parakeet-tdt-0.6b-v2/revision/8ae155301e23d820d82aa60d24817c900e69e487?blobs=true) | 2026-10-02 | 7 |
| `mlx-community/parakeet-tdt-1.1b` | [Revision `a48da3b2e1aa436c4077acb978bb3a2b65fd1b45`](https://huggingface.co/api/models/mlx-community/parakeet-tdt-1.1b/revision/a48da3b2e1aa436c4077acb978bb3a2b65fd1b45?blobs=true) | 2026-10-02 | 7 |
| `google/gemma-4-26B-A4B-it-qat-q4_0-gguf` | [Revision `d1c082be9cf3c8a514acf63b8761f4b41935842e`](https://huggingface.co/api/models/google/gemma-4-26B-A4B-it-qat-q4_0-gguf/revision/d1c082be9cf3c8a514acf63b8761f4b41935842e?blobs=true) | 2026-10-02 | 4 |

Scope and unresolved local-derivative facts come from Main's supplied metadata binding dated 2026-10-02, citing `/Users/dave/Documents/Projects/scarecrow/.logs/parallel-slices-2026-10-02/models.task16.0.research-preparation.json` with source SHA256 `8907ec6b53069393d48124fe63562093ba1b74bf82f61cef569dee4cf974e654`. That receipt was supplied as evidence context, not read or changed here. Public publisher URLs above do not establish the local derivative's identity or provenance.

## File classification and limits

These classifications describe candidate purpose only. They do not qualify a minimal runtime subset. They inherit the corresponding pinned source URL and access date above. File objects remain exact publisher records in JSON.

| Repository | Documentation / repository metadata | Artifact candidates |
| --- | --- | --- |
| `nvidia/parakeet-tdt-0.6b-v2` | `.eval_results/open_asr_leaderboard.yaml`, `.gitattributes`, `README.md` | `parakeet-tdt-0.6b-v2.nemo` |
| `mlx-community/parakeet-tdt-0.6b-v2` | `.gitattributes`, `README.md` | `config.json`, `model.safetensors`, `tokenizer.model`, `tokenizer.vocab`, `vocab.txt` |
| `mlx-community/parakeet-tdt-1.1b` | `.gitattributes`, `README.md` | `config.json`, `model.safetensors`, `tokenizer.model`, `tokenizer.vocab`, `vocab.txt` |
| `google/gemma-4-26B-A4B-it-qat-q4_0-gguf` | `.gitattributes`, `README.md` | `gemma-4-26B-it-mmproj.gguf`, `gemma-4-26B_q4_0-it.gguf` |

`git_blob_id` is a distinct SHA1 Git identity, never a substitute for `publisher_lfs_sha256`. Missing publisher SHA256 values remain null and incomplete. The observed `private=false`, `gated=false`, and `disabled=false` establish only anonymous metadata access on the cited date, not file delivery or license acceptance. License identifiers are copied metadata. `license_accepted=false` records no acceptance, and `delivery_access="unknown"` records no delivery qualification.

Both MLX `conversion_source_revision` values remain null. The NVIDIA publisher revision does not establish the conversion's source revision. All `required_file_subset` values remain null and runtime compatibility remains unknown. The repaired GGUF remains a separate **LOCAL** derivative with null identity, public revision, size, hashes, and provenance, and `equivalence="unverified"`. No public artifact is asserted equivalent.

## Unresolved admission blockers

- Main-selected artifact and accepted revision pins.
- Minimal runtime-required MLX file subset qualification.
- SHA256 for Git-backed small files.
- NVIDIA source revision used for conversion.
- Installed runtime compatibility.
- Local repaired GGUF identity and provenance.
- Delivery access and license acceptance checks.
- Task 12.2 acceptance.

Metadata disagreements fail closed. Missing facts are never inferred. Task 16.1 real-artifact admission must reject this incomplete catalog until the complete exact catalog receives Main acceptance. Main may separately bind fixture-only downloader behavior without accepting this catalog. No fictional fixture artifact is inserted among public rows. This candidate authorizes no acquisition, model swap, loading, license acceptance, credentials access, or private processing/live capture.

## Canonical content digest

`content_sha256`: `521f3977efb890137e55dfff02fd6aa7812e0aed85f6f3861efb2c874b90fc95`

Compute SHA256 over UTF-8 JSON with `sort_keys=True`, `separators=(",", ":")`, and `ensure_ascii=False`, omitting only top-level `content_sha256`. This digest identifies metadata content; it is neither an artifact hash nor evidence of Main acceptance.
