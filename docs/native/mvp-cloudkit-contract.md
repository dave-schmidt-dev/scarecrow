# Scarecrow native MVP CloudKit contract

This freezes the unsigned Mac/iOS MVP contract for the CloudKit Development
environment. It documents code and fake-backed tests only; it performs no
CloudKit or Apple-side mutation.

## Records and names

The default private database and default zone are used. There is exactly one
chunk. Record names are deterministic:

- manifest: `manifest-<sessionID>`
- chunk: `chunk-<sessionID>-<first 16 characters of manifest_digest>-0`

`SessionManifest` has exactly these fields:

| Field | CloudKit type |
| --- | --- |
| `session_id` | String |
| `manifest_digest` | String |
| `manifest` | Asset |
| `chunk_count` | Int64 (1) |
| `total_bytes` | Int64 |
| `v` | Int64 (1) |

`SessionChunk` has exactly these fields:

| Field | CloudKit type |
| --- | --- |
| `session_id` | String |
| `n` | Int64 (0) |
| `sha256` | String |
| `manifest_digest` | String |
| `bytes` | Asset |

The chunk is saved before the manifest.

## Canonical manifest asset

The `manifest` asset is canonical UTF-8 JSON with sorted keys and contains:
version (`v`), session ID, chunk record name, chunk SHA-256 and byte count,
sample rate 16000, channel count 1, PCM encoding
`wav-lpcm-16000-mono-int16-le`, and creation timestamp.

The chunk name contains the manifest digest while the final manifest contains
the chunk name. To avoid an impossible hash fixed point, `manifest_digest` is
defined as SHA-256 of the same canonical identity fields except the derived
`chunk_record_name`. The derived name is then inserted into the final canonical
asset. Decoding validates both the digest and deterministic name.

## Operational boundaries

- A WAV must be closed before byte counting, hashing, or `CKAsset` creation.
- No custom zone, retry policy, background transfer, schema migration,
  entitlements, signing, Production, TestFlight, or physical-device claim is
  part of this contract.
- App lanes surface progress and place finite timeouts around potentially
  waiting operations.
