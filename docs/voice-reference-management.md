# Voice reference management

Mac Settings > Voices includes People for managing preferred names and aliases,
previewing and undoing profile merges, and controlling future suggestions.
Select a person to review the evidence behind future suggestions.

## What is active

The local voice library is `~/recordings/known_speakers.json`. It stores speaker
embeddings, not playable audio. Adding references does not fine-tune the speaker
model. The embedding model remains `pyannote/wespeaker-voxceleb-resnet34-LM`.

The schema-1 matcher normalizes embeddings and takes the highest cosine score
across each person's references. The default high and low thresholds are 0.70
and 0.55. These scores are not probabilities. Different live recognition paths
can impose additional requirements. More references can improve coverage but
can also increase wrong-person matches, so count alone is not a quality measure.

Each person can save up to 10 voice clips. Each new clip must contain at least
10 seconds of speech. Previously saved profiles and their recovery history
remain readable, including profiles already above the limit. Managed enrollment
requires room for another clip before it can add one.

Legacy library edits use `SpeakerLibrary.commit` to reload and save under the
library lock. Managed edits use `ReferenceLifecycle` to coordinate the library,
identity records and private recovery data. Both reject stale replacements.

Schema-2 migration and qualification are separate features. Do not describe the
schema-1 excerpt imports as schema-2 qualified references or migrate implicitly.
See the README's schema-2 contract.

## Duration and provenance

Distinguish three quantities:

- **Stored reference count:** number of embedding vectors for a person.
- **Exact excerpt duration:** measured source audio used to create a reference,
  with source identity, timestamps and extraction provenance retained.
- **Legacy cluster duration:** cumulative speaking time attached to an older
  cluster embedding. It does not establish a clean contiguous excerpt duration
  or show that every second contributed equally to that vector.

Keep clean speech from separate calls where possible. Ten clips is a storage
limit. Recognition quality depends on the speaker, recording conditions and
performance on separate calls. Exclude overlapping speakers, silence and
duplicate excerpts when assessing coverage. Older aggregate durations cannot
establish how much clean speech an individual clip contains.

NIST evaluates one and three segments at several durations. WeSpeaker also
notes the effect of excerpt length. The 10-clip policy is a Scarecrow product
choice. [NIST evaluation, section 2.3](https://www.nist.gov/system/files/documents/2024/06/11/NIST_2024_Speaker_Recognition_Evaluation_Plan.pdf), [WeSpeaker guidance](https://github.com/wenet-e2e/wespeaker/blob/master/docs/pretrained.md).

## Local maintenance imports

MacWhisper labels and Scarecrow corrections can identify source excerpts. They
do not automatically synchronize with the library. The imports performed so
far were explicit local maintenance operations, not a shipped MacWhisper import
feature. A named speaker alone does not prove every labeled turn is correct.

1. Preserve source recordings and labels. Select exact source/channel/time ranges
   and exclude overlap or uncertain attribution. Merge adjacent fragments only
   when the intervening audio belongs to that same speaker.
2. Reserve evaluation calls or separated episodes before choosing references
   or inspecting their scores. Never enroll evaluation excerpts accidentally.
3. Decode locally, check sample boundaries and audio quality, and extract finite
   256-dimensional embeddings with the compatible cached model. Retain only
   necessary provenance and vectors. Avoid copying sensitive audio/transcripts.
4. Compare the existing and proposed libraries on the same test excerpts. Check
   correct suggestions, rejections and wrong-person matches. Flag reference
   conflicts for review instead of silently relabeling or importing them.
5. Preserve existing references unless removal is explicitly intended. Back up
   the current library privately, guard against concurrent changes, commit
   through its canonical owner, and verify the saved result and retained entries.

A full recording from a different call is a stronger evaluation than nearby
clips. If an existing legacy cluster came from the evaluation call, disclose
that overlap: the test is not independent of the existing library. A small
known-speaker test also cannot establish unknown-speaker rejection performance.

Offline checks establish import and matching behavior on those fixtures. They
do not establish live diarization accuracy, overlap handling or recognition in
a fresh meeting. Fresh-call verification remains outstanding for this rollout.
The present collection still needs additional reviewed coverage for two people.
That reflects the selection performed, not all available labeled speech.

Personal inventory, exact recording provenance and validation receipts remain
in local ignored records. Do not publish voiceprints or sensitive call details
in source documentation. Label Studio corrections remain useful evaluation
data. No further manual labeling is required unless an ambiguity needs review.

## Manage references in Mac Settings

Open **Settings > Voices & People**, find the person, and choose **Voice Clips…**.
Choose **Play** to hear the saved passage. If the exact clip is unavailable but its source recording is still in the library, **Open Recording** opens that transcript.
An older reference is a record of speech associated with this person before
Scarecrow verified exact samples. The stored identity and any known source
recording remain available. The older library can use its stored speaker vector
for suggestions. Managed enrollment needs an exact passage for a new clip.

Scarecrow finds corrected passages linked to saved people. It suggests examples
from three separate recordings for the enrollment
sample, a same-speaker comparison and a different-speaker comparison. Each turn
is named with validated recording metadata and its time range. Identity comes
only from the explicit saved-person link; a transcript name or recording title
never chooses the speaker. If a part is missing, the page says which recording
or link is needed instead of showing unfiltered lists or selecting an arbitrary
first passage.

For a passage whose speaker you recognize, open **Set the speaker for a passage**. Choose the saved person explicitly, review the exact recording
and time range, then confirm. This saves the speaker link for future comparisons. A stale or renamed turn is
refused and the evidence list reloads.

Once all three parts are present, compare the correct suggestions, wrong-person
suggestions and rejections before and after the proposed addition. The preview
explains conflicts and missing evidence. Older references retain the model
name and vector size. Their exact checkpoint cannot be verified. The counts
describe the selected test recordings. Apply only the preview you reviewed.

Preview the affected references before removing one or deleting a person.
Undo restores recoverable evidence after reopening the app. Permanent forgetting
is available from deleted profiles and discards that recovery data. These actions preserve the source recording and its
historical transcript labels. Copies in independently maintained backups have
their own retention policy.

After a managed edit, the legacy `scarecrow speakers rebuild` command refuses
to replace the library from diarization sidecars. Those sidecars can still
contain a forgotten assignment and can lack the exact excerpts added in Settings.
