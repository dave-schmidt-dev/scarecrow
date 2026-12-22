# Changelog

All notable changes to this project are documented here.
This file follows Keep a Changelog 1.1.0 and Semantic Versioning 2.0.0.

## [Unreleased]

### Added

- The runtime can look up the organization and role you gave a person in an earlier recording (newest first, within 2 seconds) through a read-only `recall_organization` live speaker op. Organization stays per recording and is never stored in the voice library. Cached prior-context signatures move to schema 2 and are rebuilt on next use, so a person from older recordings is found once those recordings are re-read.
- While recording, one click on the name badge of a recognized speaker who is not a participant adds them to Participants and shows a short "Speaker added to participants" toast. One click works whether or not Participants already has people. A remembered organization for that name is applied too. Edit speaker moves to the line's right-click menu for that badge.
- Mac 0.15.0 adds a Transcription choice in Settings > Models: Parakeet 1.1B (default) or Cohere Nano Q4 (about 366 MB). Scarecrow does not download it: install it from Terminal with `~/.venvs/speech/bin/python -m speech_stack.model_assets install cohere-transcribe-2.0-nano-q4`, then choose Recheck. Until the speech daemon reports the files installed, the card shows the state (not installed, partly installed, invalid, or speech worker update required) with that command as selectable text, and Cohere cannot be selected. Details lists the measured word error rates (30.34% and 14.40%) and median short-turn times (81 ms and 76 ms). A change applies to the next recording.
- Each recording and file import now keeps the transcription model chosen when it started. Live transcription, recovery after a failure, gap fill and import resume all use that model. A recording without a record is treated as Parakeet 1.1B.
- A failed or mismatched Cohere reply is never retried with Parakeet. Capture continues, the missed audio is recovered after Stop with the same model, and selecting Cohere is refused with a named recovery step (update the speech worker or install the model files) when it cannot run. If a Cohere load fails although the files looked installed, Settings shows the failure code and the install command and does not change your selection. While recording, Active names the recording's model and your saved choice is labelled Next recording.
- A saved recording's page shows its agenda, read-only: each item's final state, approximate time and the transcript lines behind it. Click a line to find it in the transcript. Lines deleted since are marked and no longer count.
- Attach documents and images to a saved recording with the plus button or by dragging them onto Attachments. Scarecrow copies each file into the recording. Click one to open it, or right-click for Show in Finder. Removing one moves it to the Trash. No model reads them.

### Changed

- The microphone audio kept from before echo cancellation is now compressed to verified lossless FLAC after processing, like the main audio. It takes about 70% less space, and speaker names and playback stay the same.

### Fixed

- A recording that was interrupted and then recovered shows in the library, plays, and has its audio compressed. A leftover marker for its turn journal was read as unfinished audio, which hid it.
- The microphone keeps recording after Scarecrow restarts a stalled echo-cancelled stream. It delivered silence for the rest of the recording, with no warning.
- Reports, automatic or requested, now run when no Summarizer is saved in Models, on the model that summarized that recording. They always failed with "The local summary model is unavailable" on that setup. A recording without a finished summary still needs a saved Summarizer.
- Quitting while Scarecrow is still closing a recording or finishing model work no longer cuts that work off after one second. The background worker waits up to 30 seconds.
- The organization role in Participants shows its full value at narrow window widths.
- Recordings open and play when the recordings folder is created after Scarecrow starts.
- The Mic and System gain menus on the Capture page open from anywhere on their label. They opened only from a small stray chevron drawn over the first letter, which is gone.
- A saved recording's page shows its connected recordings. The section never started loading, so confirmed links did not appear.
- Adding people to Participants during a recording no longer repeats live-summary points that were already shown (in Key points, Action items or Open questions). The Participants list and the recording name are no longer summarized as notes, and a real note that repeats a shown point is not shown twice.
- `scripts/setup.py` replaces a `vendor/speech-stack` link whose checkout has moved, instead of keeping the dead link (which stopped the recorder with "No module named 'speech_stack'").
- Record no longer waits for a Transcription model save that is still writing, and a damaged or deeply nested preference file keeps your last good choice.
- A transcription batch queued before Stop keeps its own model and receives its own result after the next Start, even if the next recording uses a different model.
- A speech worker that cannot serve Cohere (unknown model, failed worker, or a reply from a different model or revision) no longer uses up recovery attempts. Missed audio is recovered once the worker is restored.
- A Transcription model save reply shows the newest selection even when another save landed first, a damaged recording model record (including deeply nested JSON) is reported as invalid instead of stopping recovery, a very short audio reply no longer hides a failed Cohere file check, and Active shows a model only for the recording in progress, not for a file import being processed.
- Settings > Models refreshes after a recording starts or stops even if a request was in flight, and a reply with a wrong-typed field (for example a numeric install command) is rejected instead of hiding the command.
- References no longer show an internal error while a recording's transcript is still growing.

- An iPhone retry can no longer send a recording to a different Mac. The phone can recover if preparation stops before the first send. If it cannot confirm a previous upload's destination, the recording stays on the phone with Share Audio available.
- After verifying the Mac's receipt, the phone saves delivery status in the outbox and recording library before removing the transfer copy. An interrupted cleanup can finish on retry.
- On the Mac, phone-import holds require explicit Resume, which can recover a failed start.
- Checking a failed file import no longer publishes it. Resume rechecks free space and can reuse a verified transcript.
- The Mac reads the phone import index fewer times and avoids hashing unchanged audio on repeated scans. It rechecks the index before using the results.
- A late Start can no longer undo a cancelled summary. After a lost reply, the Mac can check the original request and refresh the recording when completion is confirmed.
- After Stop, equivalent terminal requests reuse their result. Shutdown has its own response and still shuts down. Discard returns `INVALID_STATE` without closing capture again.

### Security

- Upgraded `filelock` from 4.2.1 to 4.5.3, which clears 29 OSV advisories.
- The unfixed `diskcache` advisory (PYSEC-2026-2447) is documented as an accepted risk: llama.cpp's prompt cache is never enabled, and a test now fails if code starts to use it.

## [0.6.0] - 2026-12-09

### Fixed

- Stop no longer fails or quarantines a recording when renaming its folder fails. The typed Name is kept, Stop finishes with a warning, and the rename is retried at the next launch.
- Start no longer fails when its Name note cannot be saved. A Name typed before Start is now saved as an ordinary Name note.
- A recording whose system audio failed to start, or stopped early, can now be recovered. A missing microphone segment still blocks recovery, and a missing system segment without a start record shows a warning that names it.
- One malformed live summary, speaker or transcript update no longer disconnects the Mac app. The app shows a notice for that feature and reloads it.
- The Mac app ignores runtime state older than what it already shows, so a late reply can no longer switch Paused back to Recording.
- A failed read-only request, such as status or a list, no longer puts the recorder into the error state. Capture errors now carry a specific error code.
- Undoing a speaker assignment refreshes the summary it made stale, also after several undos in a row.
- Editing an agenda recomputes its coverage, and a citation is dropped when the item's text changed.
- Debug retention cleanup holds the recording's lock, so it cannot race a correction or rename.
- An oversized enrichment entry is skipped instead of failing the export. A failed reconcile is retried with backoff, also after a restart.
- New notes require a UUID. Repeating a note operation reports it as already applied, and editing a deleted note returns a stale error.
- Report status uses one regeneration check, and speaker publication counts as complete only when its gate was saved.
- Reconnecting the Mac app while an earlier connection is still starting no longer stops the new recorder or fails its pending requests.
- The Mac app shows the latest Name note as the recording's Name, keeps notes saved with older ID formats, and refreshes notes when an edit is refused as stale. Recordings whose folder name does not start with a timestamp appear in the Library again.
- Recording names are checked by one module, with a strict rule for new folders and a permissive rule for existing ones.
- A Name typed before Start containing spaces or punctuation (for example "CB Ricki Call") no longer interrupts the recording on Start. The folder starts under its timestamp and takes the Name at Stop, as an in-recording Name does. One-word Names now follow the same path, so their recordings appear in the Library.

### Changed

- Default post-call summaries now use local Qwen4-35B-A3B Q8_0, with all three shards validated and hashed as one selected asset. Qwen4 runs in an authenticated loopback llama-server 1.1.1+ owned by Scarecrow. Explicit legacy GGUF selections keep their prior runtime and sampling settings; live summaries retain the benchmark-selected Gemma 4 12B.
- Mac 0.13.0 labels post-call summarization as Qwen4 and uses the prepared local Qwen4 runtime.
- The README now opens with what Scarecrow does, its pre-1.0 status and the not-yet-public `speech-stack` dependency. Maintainer process moved under Development, and links to local-only files were removed.
- Renumbered the package and its past releases to 0.x (4.1.0 is now 0.5.0, 4.0.1 is 0.4.1, 4.0.0 is 0.4.0, 3.0.0 is 0.3.0, 2.0.0 is 0.2.0). Scarecrow is pre-1.0 and its interfaces may still change.
- Replaced real names, course codes and recording names in examples, help text and tests with placeholders. Benchmark result reports are now local only, `.env` files are ignored, and a gitleaks secret scan runs before each commit.
- Aligned mlx and mlx-metal to 0.32.4 to match the shared speech stack. This also moves mlx-vlm to 0.8.0, transformers to 5.24.1 and tokenizers to 0.23.3.
- The "Line removed" notice with Undo hides itself 15 seconds after the latest removal. The line stays removed.

- Without a participant list, live detection now names a saved voice from a weaker match (0.55 instead of 0.70) once the voice has several lines and that person leads every other saved person by at least 0.10. Close or single-line matches stay suggestions.

- Echo cancellation and live transcription polling run at the highest scheduling priority macOS allows an app, so builds and other heavy work are less likely to make a recording drop live audio. Each drop warning is now also logged with its time.

- Mac 0.12.0 gives each person one Voice Clips menu and opens the source transcript when available. New clips require at least 10 seconds of speech, with a limit of 10 per person. Existing clips and their recovery history are preserved.

- Mac 0.11.0 Settings has a category sidebar on wide windows and a compact selector on smaller windows. Appearance, Recording defaults, Models, Voices & People, Device & transfer, Recordings and Access stay reachable, the last task is remembered, unsent voice drafts survive task changes, and Models readiness grows in the page instead of a fixed inner scroll. Voices no longer says "No saved voices yet" while People lists a saved person.

- Voice profiles find confirmed passages by speaker and show their recording and time. Older references are grouped separately. People can preview a merge from the source profile and undo it afterward.

### Security

- Updated dependencies with moderate or low advisories found by the 2026-12-01 OSV scan: mako, multidict, opentelemetry-api, pygments, pytest, setuptools, torch, torchvision.
- Dependency patches for known advisories: aiohttp 3.14.4, anyio 4.14.2, brotli 1.2.1, brotlicffi 1.2.1.0, certifi 2026.10.18, filelock 4.0.9, fsspec 2026.6.0, lightning and pytorch-lightning 2.6.6, mako 1.3.12, msgpack 1.2.1, pillow 12.3.0, transformers 5.12.1, urllib3 2.7.0, virtualenv 21.14.10, weasyprint 70.0. Only `uv.lock` changed.

### Fixed

- Post-call Qwen4 summaries now save successfully when the model uses its configured presence penalty. The local server also honors the configured zero minimum token probability.

- The speaker decision card now shows a speaker's own words and plays just those words, even when the speaker never talks at the start of a transcript line. Before, a speaker who only spoke mid-line got no text and no audio. When nothing matches, the card now says so and suggests Skip instead of showing nothing.
- Tests drop inherited GIT_* variables, so fixture repos built during the pre-push hook no longer act on the real repository.
- Choosing a saved voice name on part of a split line no longer fails with "This turn's source changed; refresh saved voice names."

- The "Line removed" notice no longer stays on screen after a recording ends.
- The speaker decision box starts with a confident voice match instead of the participant list's position-order guess.
- The live summary no longer shows raw speaker codes such as `[S:ls:mic]` after participants are added mid-call, and no longer doubles a name ("Dave Dave").
- Mac updates unregister the previous app before moving it so its backup does not compete with the installed copy at launch.
- Mac 0.8.2 lets you move a recording received from your iPhone to Trash directly from the Mac Library, even if processing was interrupted.
- iOS 0.4.1 automatically checks the paired Mac for results even when another recording is waiting for retry.

### Added

- Mac 0.14.0 adds an Agenda pane in Capture. Type, paste or import a Markdown or text topic list before or during a recording, mark priority items and an optional meeting end time, and check items off by hand or let the live-summary model mark items Mentioned or Discussed with approximate time and cited transcript lines. When priority items remain open in the final five minutes before the planned end or after a spoken closing phrase, Scarecrow shows a wrap-up warning and sends a macOS notification if Scarecrow is not frontmost.
- A Copy Summary button on the recording page copies the summary as Markdown, next to Copy Transcript.
- Mac 0.10.0 adds per-person voice reference management in Settings > Voices.
- Plain-microphone debug logs show why a speech batch ended and how long it waited.

- Mac Settings > Voices adds alias search, preferred speaker names, merge preview and undo, and per-person control of future suggestions.
- Mac 0.9.0 adds recording-wide speaker assignment with a preview and one-step undo, opt-in local Markdown meeting reports, and a file picker for verifying a local summarizer model.

- iOS 0.4.0 adds participant management and manual assignments to verified transcript lines. Generate a draft from transcript excerpts with the on-device Apple Intelligence model. Both features store their results on the phone.

- Mac 0.8.0 and iOS 0.3.0 deliver paired recording results. Play a saved iPhone transcript line from the original WAV when its timestamp can be verified. The saved recording also shows the paired Mac’s summary and recording-local speaker labels as results become available.

- Mac 0.7.0 adds audio import and transcript playback. Import a WAV, M4A or MP3 from the Mac recordings library for transcription, speaker identification and a summary.
- Play audio from an open recording, skip 15 seconds, or click a transcript timestamp with a verified audio location.
- Mac 0.7.1 adds one-click transcript copying in recording details. Export can also copy formatted text or open the system share picker directly.
- iOS 0.2.0 adds saved-audio transcription recovery and shows microphone interruptions, recording gaps, and audio route changes during capture. Physical marker qualification remains pending owner execution.

### Fixed

- A pending Trash move appears in the recordings list and on the affected recording’s detail page.

- Double-click the Mac header to expand or restore the window using the system title-bar preference.

- Saved calls with echo cancellation can play their verified microphone and system audio.
- Recording detail and Copy Transcript use resolved speaker names, including corrections to individual turns.
- After a full quit, Recordings opens at the list. Opening a recording still restores its reading position.

- Mac 0.8.1 can play a verified copy when a saved recording has conflicting WAV and FLAC files. Recording detail offers a retry when verification fails. Both files are preserved.
- Mac microphone transcription now sends the raw microphone prefix before switching to echo-cancelled audio at Start or Resume. Restart diagnostics record whether callbacks contain only zeros.
- Change history opens immediately and shows the latest edit first, even on long transcripts.
- Stop hands timed-out speech work to saved audio when its exact range is durable. Gap replay saves each 30-second slice and its retry state, resumes after relaunch, and yields when a new capture starts. Summary generation waits until archived slices finish. Truly unarchived speech gets an explicit incomplete-audio notice; missing range capacity and oversized recovered text keep the summary blocked. Recovered speech appears once in time order in Recordings and summary input, while the original transcript journal stays unchanged.

## [0.5.0] - 2026-11-20

### Added

- Each library card now shows the recording’s length next to its status.
- For a finished recording without a title, choose “Suggest title” in Recordings to generate one the same way Scarecrow does after recording. Titles you typed are never replaced.

### Changed

- Wide windows show the recording transcript and summary side by side. Following a link highlights both ends. Narrow windows keep the tabs.
- After Publish, the processing list shows audio compression running, then done or skipped with a reason.

### Fixed

- A quiet Mac no longer shows a false “Capture failure: sys delivered no frames” message while the echo-cancelled microphone is healthy.
- Plain-microphone recordings now recognize pauses over background hum, so the first lines arrive without the 30-second wait.

## [0.4.1] - 2026-11-19

### Fixed

- Audio repaired in the background now shows as available in the library right away.
- A failed input switch now restores the backup microphone recording on the original device.
- When an automatic title is skipped, the log records a safe reason code and never includes transcript text.
- Scarecrow now resumes audio compression interrupted by a crash shortly after startup.
- The cleanup tool leaves short recordings with half-written files in place and says why.
- If the microphone fails to resume, the recording stays paused and shows the device error so you can reconnect it and try again.
- Local-model connection tests no longer spend their request deadlines looking up the test server’s owner on a busy Mac.
- Compression now leaves a recording alone while a temporary file is beside its audio or in its state folder.

## [0.4.0] - 2026-11-19

### Fixed
- Automatic titles and on-demand reports now run on recordings longer than about an hour. Admission refused any recording whose frozen snapshot passed 1 MiB, and word timings put most long calls and classes past that (11 of 97 recordings, including the most recent long call). The snapshot limit is now 6 MiB, and the whole frozen job must fit the 8 MiB limit it is read back with. The prompt-based context check still bounds what the model receives; the largest recording on file builds a 45k-token prompt against the 131,072 ceiling.
- Automatic titles are no longer refused at their first step for recordings longer than a few minutes. The title step asks the runtime for a recording snapshot, and that reply carried the whole transcript, so any ordinary call exceeded the 120 KB message limit and the title was silently skipped. The reply now carries only the snapshot's identity. A title now runs on the model that summarized that recording when no summarizer is saved in Models, and reports and summary regeneration still need one saved and verified.
- Live summary items no longer begin with a copied speaker name ("DrBoateng Week 8 begins…") when a recording has only one named speaker.
- Settings cards stack in independent columns, so a short card no longer leaves a large gap beside a tall one.
- Settings explains Suggest catalog references, Suggest connected recordings and automatic titles in info popovers, and the two microphone speaker settings share one section with a single Save.
- Processing steps are open while work runs, fold while a speaker or summary decision waits, and reopen once it is answered.
- Bluetooth microphone capture uses the microphone clock's verified sample rate instead of forcing the system-output rate. Selecting Bluetooth no longer raises a warning by itself; actual silence and capture failures remain visible.
- Collapsed processing status keeps activity and elapsed time visible after speaker confirmation, including the gap before the next stage starts.
- Silent startup with a working microphone no longer raises an echo-cancellation warning before system audio frames arrive; established stream failures remain visible.
- Post-call speaker decisions reuse confirmed recording names as clickable choices, with Add another and the same choices in two-person corrections. Skip no longer appears as the default speaker name.
- Name and Context can be prepared before recording, alongside Participants. Saved precall details attach to the next call, survive failed starts, and expire when Scarecrow quits.
- Removed redundant project-specific module and function line-count budgets; the shared per-file size checker remains the single size policy.
- Speaker confirmation stays open until answered, so listening and Skip remain available after five minutes. Completed speaker stages clear obsolete prompts instead of leaving buttons that report an unknown request.
- Skipped speakers stay skipped after reconnect or processing recovery, without saving the unaccepted name or treating Skip as approval.
- Speaker confirmation now plays each available quoted line, with labeled speaker excerpts for older recordings. Processing status is inline and collapsible, and confirmation controls remain reachable in narrow windows.
- Summary review no longer expires after five minutes; it waits until you are ready, with durable reconnect/restart recovery and working Skip/Discard controls.
- Expired human-review prompts no longer replay or accept late answers. Saved summaries and tasks have a clear completion notice and an Open in Recordings action.
- Post-recording processing preserves unnamed live sections, saved manual splits, and speaker confirmation status through review and archive reload.
- Unchanged summaries stay current when speaker evidence is published after Stop. Interrupted publication can resume from its saved proof without generating another summary; changed inputs and invalid proofs remain rejected.
- Malformed or unavailable speaker journals stop new summary preparation without replacing saved speaker decisions or earlier summary versions.
- Connecting a class to an earlier class also includes its confirmed predecessors, without asking separately about every week. Inherited connections can be removed and undone without creating extra direct links.
- Ordinary recording starts no longer show a series-name setup panel; optional series controls live in Context.
- Finished processing clears expired speaker prompts, and summary validation failures report the summary stage instead of appearing to wait for a speaker answer.
- Post-recording summaries no longer fail after speaker review when an unchanged microphone name includes automatic speaker metadata.
- Summaries generated from live speaker splits remain current until their source content or speaker names change.
- Saved recordings open correctly when speech recognition supplies a zero-duration word timestamp; transcript text and original timing remain intact.
- Post-recording summary processing accepts live speaker splits without requiring saved manual-split offsets, preserving speaker provenance and leaving original transcripts intact.
- Automatic microphone adjustment during calls no longer raises “Needs action”; genuine audio warnings remain visible.
- Live capture no longer shows an earlier-meeting prompt when no meaningful match exists.

### Changed
- Pause now suspends audio capture and releases the microphone, while Mute keeps the stream running. Bluetooth microphones keep the microphone held while paused to prevent profile switches. When switching input devices while paused, the microphone indicator may light briefly as the new stream initializes. If nothing is playing when you resume, the recording uses the plain microphone until system audio starts. After 10 seconds of silence it shows the same system-audio message a quiet start does.
- Project docs rewritten in plain English with no token growth.
- Voiceprint storage now allows 64 references per person, so additional calls can be enrolled without replacing references at five. Matching thresholds are unchanged; the storage ceiling is not an accuracy recommendation.
- All nine oversized Swift files now meet the global 800-line ceiling. Nearby protocol, speech capture, outbox persistence, and their Mac, shared, and iOS tests are split by role. Existing test identities, assertions, public declarations, Codable fields, signing bytes, and wire formats are preserved. The nine Swift exceptions were removed; source-contract checks scan each complete split family.
- A recording that stops normally and finishes post-processing successfully (a skipped summary still counts) now has each raw WAV audio track re-encoded to lossless FLAC, verified sample-exact against the original before the WAV is deleted, with the result recorded in `audio_compaction.json`. Phone imports, echo-cancellation support assets, interrupted, recovered or reprocessed recordings, and recordings made before this change stay WAV. Start stays busy roughly 12 to 15 seconds longer per hour of audio per track while the FLAC is encoded and verified.
- New recordings keep only audio, the transcript and the selected summary at the top of their folder, with working files in a hidden `.scarecrow` folder; existing recordings are unchanged until converted with the migration command.

### Added
- The Processing header shows an animated scarecrow threshing an endless row of wheat while work runs; Reduce Motion shows a single still of the strike.
- `scripts/debug_retention.py` reports and, with `--apply`, removes two kinds of leftovers from recordings older than seven days: audio copies under `legacy_derivatives/legacy-*` that are byte-identical to the recording's own audio, and the live transcript display cache. It is a dry run by default and never touches the audio registry. Quit the app before `--apply`.
- `--tuck-legacy` on the session-layout migration command moves allowlisted leftover root outputs into `.scarecrow/legacy_outputs/`; the Mac catalog and summary review still find them there.
- Saved transcript entries can be split between two named people, with Undo and automatic summary refresh. Mixed speech remains excluded from voiceprint enrollment, including after Undo.
- Speaker assignment offers clickable saved voice names and qualified matches for the selected turn. Changed voice evidence requires a refresh before assignment.
- Remembered recording series can include context from three earlier completed calls. Prior-call discovery explains missing matches and offers manual browsing.
- Saved speaker corrections and speaker undo automatically refresh the summary. Rapid corrections are combined, superseded generations are cancelled, and failures preserve the correction and previous summary with a retry message.
- A separate default microphone speaker setting supplies a name before voice recognition is available. It applies only to new recordings, keeps System speakers independent, and preserves explicit speaker corrections.
- Post-recording gap recovery and microphone speaker detection now use the gain captured with each audio span. Original audio remains unchanged; older recordings keep their original levels.
- The speaker naming panel now shows how long the speaker talked, on which source (Mic or System), and up to three of their transcript lines, with playback beside each available line.
- `scripts/capture_status.py` reads live capture state during a recording without touching it: mic device, levels, mute and gain, call-mode compensation, alerts and the last transcript lines. Capture also warns when an unmuted mic stays near-silent for 30 seconds while other audio plays.
- Generated summaries can retain exact source links for facts, tasks and quotes, with quiet navigation in both directions. Connected items name the earlier recording and exact summary version; changed or deleted transcript ranges stay explicit, and human edits do not silently inherit generated links. Unsupported generations remain useful without claiming source proof.
- Optional local catalog references: add names, aliases and exact metadata in Recording defaults, then accept, reject or undo suggestions beside the live summary or in recording details. Settings default off and apply to future recordings. Markdown, text and JSON exports can include accepted current references with verified source identity; no model, discovery or URL fetching is used.
- Transcript lines offer Remove line through keyboard or hover controls with the existing verified seal, Undo and approved summary-regeneration behavior. Connected-recording suggestions, links and settings now use the real capability-gated native bridge.
- Recovered speech appears in a separate read-only “Recovered after Stop” section in recording details. Document pages verify one sidecar identity; Markdown, text and JSON export identity and receipts bind the exact readable sidecar bytes used for rendering, including malformed or stale bytes that yield no recovered text. Missing and unavailable files remain distinct. Canonical transcript edits and subtitles are unchanged.
- Approved Mac work motifs now appear in the Process panel, preview loading, annotation and voice work, library refresh/search and summary-request verification. Sidebar icons, connection loading and summary regeneration use the same approved assets. Reduce Motion and inactive states use still frames.
- A verified inline transcript seal now regenerates and selects a summary through the existing archive owner. Human or provenance-unknown summaries stay selected and offer explicit regeneration; progress, failure, cancellation and retry are shown in the recording detail view.
- Connected earlier recordings: a recording can be linked to earlier ones it continues, and summary prompts carry a short, fenced block of those recordings' decisions and open tasks (post-stop within 8,000 characters or 10% of the window, live defaults to 2,400 within a 12 KiB ceiling). Both limits have bounded environment settings; admission evidence records the actual rendered size. Links are kept per recording in `prior_context.json`, survive renames, and a recording with no usable link summarizes exactly as before. Live link decisions and removals carry the suggested recording's stable identity, so a delayed action cannot be applied to a newer capture. The runtime now advertises and handles the `prior_context` archive command; the Mac controls use the negotiated runtime capability and fence delayed responses by connection and recording identity.
- Recordings can play Mic and System together. A Mixed button sits beside Mic and System and uses the same scrubber. It is offered only when the recording has one Mic file and one System file whose saved timing lines them up to within 20 ms throughout. Otherwise the button is disabled and its tooltip says why: a split recording, a gap, drift, missing timing, or audio that changed afterwards. Recordings made before this release cannot play Mixed. Accuracy on real devices is not yet confirmed.
- Microphone and system audio are now stamped on one shared host clock as they are captured, and each finished recording saves where its mic and system audio files sit on that clock (`archive_alignment.json`), including the points where a dropped write or a pause makes the file and the clock part ways. Mixed playback in the Recordings library is built on it. Saved audio positions now count as fully timed, so the post-stop speaker check can use them. Older recordings have no such file and read exactly as before. Accuracy on real devices is not yet confirmed.
- The roster replay gate (`scripts/roster_replay_gate.py`) now reports how many lines a person vouched for, per voice and on the microphone, even for an older recording whose audio cannot be located. That run still ends as blocked, but its ground truth can be compared with earlier hand counts.
- After a recording stops, stretches of audio that live transcription dropped (listed in `stt_gaps.json`) are transcribed again from the saved audio, including a stretch that crosses a segment change. The text goes into its own file, `stt_gap_fills.jsonl`, and Markdown, text and JSON exports show it in time order marked `[recovered]`. The transcript file is never rewritten, so summaries, edits and subtitles are unchanged. The job is bounded (32 stretches, 120 s of audio each, a four-minute deadline), records each stretch's failure, honours Skip and Discard, and never fails processing. Details: `docs/stt-gap-fills.md`.
- Groundwork for highlights and comments on part of a transcript line: `scarecrow/transcript_spans.py` anchors a text range to a line's original text and works out where it lands after the line is corrected, reporting whether it is unchanged, moved, partly changed or gone. Nothing in the app uses it yet and no stored data or wire format changes.
- A stopped recording's transcript turns can now be mapped back to exact audio sample ranges across segment rotations (`scarecrow/turn_audio_map.py`, schema in `docs/turn-audio-map.md`), and `stt_gaps.json` (now schema v2) records where in the saved audio each dropped live-transcription window sat, with frames that never reached the file kept apart from frames that were merely unplaced. Nothing is added to `transcript.jsonl` and older recordings read as unavailable rather than guessed. Echo-cancelled microphone turns can use a separate mono 16 kHz pre-APM support asset when the input resampling ratio is an exact integer, callback provenance is known, and each successful cleaned frame has its own acknowledged writer ticket. Unsupported rates and unqualified support stay unlocated. Recorded DSP drops preserve those successful mappings with an unknown missing output count; provenance-ledger overflow or loss invalidates support. The support asset adds no playback channel, and hardware accuracy remains unqualified. `scripts/roster_replay_gate.py` replays roster attribution against that map and reports counts only.
- The Audio picker now shows one row per app, named the way you know it (Slack, Signal), instead of one row for every helper process that app plays sound from. Choosing Only or Except for an app now covers the helpers inside that app's bundle too, found from where each audio process lives on disk, never from a guessed list of names. A single status line reads "App selection applied", "Updating app selection…" or "App selection failed: system audio off". The old echo note is now one line, "Playback left out of system audio may echo into the microphone." Activity beside each app is worded "at last check", because it is not a live meter. App filtering is still switched off in the shipped app, so none of this is visible yet.
- The recorder now starts watching which apps are playing audio as soon as it launches, so the Audio picker can list running apps before you record. This only happens on macOS 26 or later with app filtering switched on, which it still is not. On older Macs the picker keeps offering All apps only. The app list is read when you open the Audio controls and when apps start or quit, never from inside the system's own callbacks.
- The Audio picker's "at last check" activity can now be brought up to date while you record, in any mode, and while idle: each time the app list is read (pressing Refresh in the Audio controls, changing a setting, reconnecting) it is checked again if the last check was more than two seconds ago, and a burst of reads costs one check. The picker now says "Activity updates when you press Refresh." A change in who is playing sound only updates the list; it never re-applies or re-approves app filtering. If a check fails, the last list stays on screen and the next try waits two seconds. App filtering is still switched off in the shipped app, so none of this is visible yet.
- The Mac recorder can now decide whether its own system-audio tap is safe to filter by app (`scarecrow/tap_route_qualification.py`). It makes read-only checks that the tap is the one this app created, sits alone with the microphone in its private device, and still captures all apps. It makes no system query at all while app filtering stays switched off, which it still is. Any stop, restart, rotation, recovery or device change drops that approval first, so an old tap's approval can never carry over to a new one.
- A new end-to-end test drives a real recording with app filtering switched on in a test setup (it stays off in the shipped app). It checks that choosing Only an app takes effect only after the saved audio file confirms it, and that every way the filter can fail (missing approval, switched off, a swapped-in system layer, a change mid-way, a dead audio writer, a bad readback, a failed return to All) leaves system audio muted with an error showing, never silently back on All. Once app filtering is switched on, switching microphones mid-recording re-approves the new tap and re-applies the saved app choice to it, instead of leaving filtering off for the rest of that recording. This has no effect in the shipped app.
- `scripts/hw_app_routing_probe.py`, an opt-in Mac diagnostic for per-app system-audio filtering. It plays generated tones and checks that choosing Only or Except actually changes what the tap hears, that the setting reads back as written, and that the microphone stream does not drop out. It writes a receipt under `.logs/real-route/`, refuses to run while a recording is live, and cleans up after itself. It does not turn app filtering on.
- The Mac app has a Recording menu with keyboard shortcuts: Start Recording (Command-R), Pause or Resume Recording (Shift-Command-P) and Stop and Process (Shift-Command-S). Items enable exactly when the capture screen's buttons do.
- VoiceOver announces recording started, paused, resumed, stopped, processing finished and discarded, and each new recorder error.
- VoiceOver reads each Capture meter's level as Silent, Normal, Loud, Clipping or Muted, using the same bands as the meter colors. Section titles in Settings, the review page and the Audio popover are headings. The Mic and System gain gauges widen in step with Extra Large text.
- Control outlines (buttons, review fields, jump-to-latest) now meet 3:1 contrast against the dark surfaces. Dividers and card edges keep their quieter color.
- Each Recordings row has a Move to Trash button beside its Transcript and Summary links. It uses the same confirmation as the context menu. When a recording is in progress, still processing, interrupted or unverified, the button is disabled and its tooltip says why.
- The Recordings count names the active filter, for example "Interrupted: 7", and updates as the filter or search changes.
- The Mac capture screen says why Start is unavailable, with one fix inline: Retry, Restart Recorder, Refresh or Open Microphone Settings. The empty transcript points at the same fix, and a pending Start reads Starting… on the ring and the status capsule.
- A denied microphone shows a dismissible banner whose button opens Privacy & Security > Microphone directly. Returning to Scarecrow with access granted clears it.
- A failed Process step reads "This step didn’t finish" and the panel offers Open in Recordings, which lands on that recording's recovery.
- Help > Show Logs in Finder and Help > Copy Diagnostics. A recorder that will not start is described in one plain sentence on screen and in the diagnostics.
- `scripts/logs.py` merges the Mac app, bridge worker and supervisor logs into one UTC timeline with `--since`, `--level` and `--source` filters.
- GPU qualification tooling supports an owner-controlled triggered collector with conservative timing and energy bounds; unsupported measurements still refuse and scheduling defaults remain unchanged.
- Guarded macOS 26 app-audio source preparation: exact app selections, retained missing choices, explicit All return, and runtime-derived pending/active/failure presentation. Older peers retain existing device, gain and mute controls; live filtering and owner qualification remain pending.
- Optional versioned routing details bind applied presentation to current same-tap readback and writer-acknowledged source timing. Synthetic fixtures cannot enable production routing; the global host gate remains closed.
- Documented raw-archive asset/source-map requirements for Batch B, failed-filter fencing, verified restoration to All, and the separate filtered-reference AEC and acoustic limitations.
- Recordings retains selection and reading position, shows filtered counts, and plays/shares every ordered segment of the selected audio channel with guarded progress and cancellation.
- Click-to-edit archived transcript, summary, notes and tasks; structured participant/organization metadata and recording defaults; compact versioned correction history with safe legacy-reader behavior.
- Snapshot-bound Markdown/TXT/JSON exports, native Save a Copy/Reveal/Share, grounded local report templates and automatic title proposals that preserve manual names.
- Confirmed recoverable macOS Trash with archive fencing and durable recovery journals; raw-source-bound post-stop speaker reconciliation and SRT/VTT export that explicitly refuse unqualified timing, edits, mixed sources and unjoined assets.
- Comparable GPU-workload receipt tooling and guarded cadence-selection validation; actual GPU measurement and tuning remain pending, with baseline defaults unchanged and no policy selected or applied.
- Batch B library/output features and owner-check documentation. Actual GPU measurement and owner/device qualification remain separate; scheduling defaults are unchanged and no optimization is applied.
- Choose General, Class or Work summary focus for a recording and save a default for future recordings in Settings. While idle, Context can select the next recording's type; annotation writes still require an active or paused recording. The session-start type remains fixed for live summary passes and final corrections.
- Live summary speaker attribution is shown separately from item text; adjacent items with matching attribution are grouped unless a time marker separates them, while VoiceOver and full-text output retain each complete item.
- Display punctuation processes closed transcript windows and seals an unchanged trailing window after six seconds of quiet instead of resubmitting a growing prefix.
- **Capture actions** provides access to the canonical Participants editor from the secondary menu; **Add person** remains available from a speaker popup.
- Debug tool `scripts/analyze_capture_quality.py <session_dir>` counts capture-quality signals for one recording (row order inversions, rows missing a speaker, lines per minute, detection work lost at Stop, slow-capture warnings, mic drain gates); it prints counts and timings only, never transcript text, speaker names or paths.
- A speaker popup can add a person to Participants and assign the line to them; existing names are reused case-insensitively, and adding is unavailable when the list is full.
- In the current source candidate, a short reply may automatically split across roster speakers when the voice changes. Rejoin original line recombines the parts; manual splitting is unavailable and the split remains live-only. Longer-reply and new-voice cases remain under implementation and are not qualified.
- Process shows an ordered, animated step list with each step's state, position (i of n), elapsed time and error, plus a small swaying scarecrow beside the running step; Reduce Motion keeps it still.
- Mac 0.5.4: Participants mode. List up to 12 known names in the Participants note before Record; use bare names or `mic:` / `sys:` lines to identify each person's side. Lines matching a listed voice use that person's name, while unmatched voices can keep automatic Speaker N labels. Picking a listed name relabels that voice's earlier and later lines, and Undo restores its placeholder identity and number. Summaries, tasks, the finished recording and exports use selected participant names, and the post-stop summary lists named attendees. With no list, or more than 12 names, Capture works as before.
- Mac 0.5.4: Remove line. Hover a transcript line, or use its context menu, to remove a stray line; Undo brings it back. Removed lines are left out of summaries, tasks, the finished recording and exports, and voices are not learned from them. After Process they can be restored from the recording's history.
- Mac 0.5.4: Each speaker gets its own badge color from an eight-color palette.
- Mac 0.5.1: The live summary is append-only. Each refresh adds only new critical points (decisions, commitments, open questions, key facts) instead of rewriting everything. It rewrites in full only when you reassign or rejoin a line's speaker, and folds in Context, Notes and Tasks only when they change. A refresh waits at least twice as long as the previous one took, so the GPU stays free for transcription.
- Mac 0.5.1: Live summary items carry the recording time they came from. The panel shows a time label at most every two minutes per section and follows new content like the transcript, pausing when you scroll up.
- Mac 0.5.1: The post-stop summary starts from the final live summary as a labeled draft. It keeps every point the transcript supports, adds nuance and anything missed, and the transcript wins on any disagreement, with a "Corrected from live notes" line when a draft point changed. Without a usable live summary it behaves as before.
- Mac 0.5.0: Capture has a resizable, collapsible live summary panel on the right (Overview, Key points, Decisions, Action items, Open questions). It refreshes about every 30 seconds or 75 new words, and right away when Context, Notes or Tasks change, using a local model that pauses whenever transcription or speaker detection is busy. The post-stop summary is unchanged. Set `SCARECROW_LIVE_SUMMARY=0` to turn it off.
- Mac 0.5.0: A live line splits into separate rows when the speaker changes mid-line, so each part gets its own speaker. "Rejoin original line" undoes a split. Set `SCARECROW_LIVE_SPLIT=0` to turn it off.
- Transcript events carry per-word timings from speech-to-text when the speech daemon provides them.
- Mac 0.4.1: The sidebar shows the app version and build number.
- Mac 0.4.0: Capture shows a speaker-first live transcript, one row per turn. Click a speaker chip to rename that speaker, merge it into another, split this turn or this and following turns to a new speaker, or undo the last edit. Edits are journaled per recording and survive an app restart.
- Mac 0.4.0: Live speaker detection is on by default. New voices appear as "Speaker 1, 2, 3"; a voice that matches your trained library at the high tier is named automatically, and your edits always win. Set `SCARECROW_LIVE_SPEAKER_DETECTION=0` to turn it off.
- Mac 0.4.0: When post-processing releases a recording, speaker names you set live are saved to the recording, so Recordings show them. Unnamed and library-only speakers are left to post-stop diarization.
- Native functional pipeline qualification with synthetic hardware/model seams, real archive writers and VAD/source routing; regression controls reject swapped transcript labels and retain incomplete evidence on mic/system writer-close failure.
- Optional loopback Ollama and LM Studio summarizer adapters bound to a pinned compatibility contract (fail closed if it is missing): literal-loopback endpoint policy, GET-only transcript-free discovery, per-attempt immutable request snapshots, bounded timeout/cancel/malformed handling, and a Models "Local model service" section. The embedded backend remains the default.
- Shadow-only live speaker and echo suggestions on the shared isolated voice inference child: bounded live scheduler with visible backlog/device/failure state, read-only never-applied candidates with history, activation gate and rollback digests, and "Suggestion — not applied" markers in the Mac views.
- Mac-only Voices Settings card: identity rename/color, reference playback, confirmed reassignment/removal, tentative review, Remember preference (default ON) and preview-then-confirm historical import over the canonical reference store.
- Isolated voice inference worker (supervised local child, cached-only pinned adapter, bounded queue/deadline/cancel/crash retry) with runtime commands that stay responsive during slow inference.
- Excerpt embeddings computed from the exact canonical PCM artifact used for playback, with span/preprocessing provenance.
- Pending voice references (at most one per name) that never match, and are rejected on any compatibility mismatch, without an exact 32.1 calibration receipt.
- Native Mac detail browses and previews immutable summary versions, selects current-input versions, and retries uncertain selections with the same receipt-bound mutation ID; stale-input versions remain preview-only.
- The default native bridge composes passive dependency readiness with an explicit selected-GGUF owner; package availability does not imply a loaded runtime, and pinned summaries retain their admitted asset and generation.
- Speaker library schema 2 with explicit `migrate_library`/`rollback_library`; migrated and unprovenanced references are `legacy_ineligible`, and schema-2 libraries suggest nothing until calibrated thresholds exist.
- One-pass allowlisted summary templates, exact stored-request inspection (paged, digest-bound cursors) and a context plan that rejects overflow, chunks oversized input losslessly and synthesizes hierarchically without truncation; the Mac detail version list shows exact requests.

### Changed
- The meeting type can be changed during a recording from Context; the live summary and the after-Stop summary use the latest choice.
- In Recording detail, Escape now cancels an edit and puts the text back even after it was saved as a draft, instead of telling you to finish and use Undo. An open edit is also finished when you pick another recording, switch to another window or app, or stop typing for a minute. There is one Saved status and one Undo button, in the header; the two extra Undo buttons lower on the page are gone. Undo works while an edit is open (it cancels that edit) and, after a summary or task edit, puts the previous summary back.
- The summary in Recording detail now shows formatted, section by section. Clicking a section edits just that section; the rest of the summary stays as it was.
- Tasks in Recording detail are now rows instead of one text box. Each row has a done checkbox, an owner you can pick from the recording's participants and speakers (or type), the task text, and buttons to remove it or add a row below. Return adds a new row. Edits save and finish the same way as summary edits, and Undo puts the previous tasks back.
- Finishing a summary or task edit no longer waits for the HTML and PDF to render, which took 5 to 40 seconds on long recordings. Those files are made when first needed, and they come out byte-for-byte the same as before.
- With a Participants list, a live speaker update no longer refolds the whole speaker journal. Each new detection is added to the kept fold, which cuts the fold cost at 4,000 lines from about 17 ms to about 2 ms, and the bridge receives a delta of the changed lines instead of a full comparison. Speaker attribution is unchanged.
- Automatic recording names now read `2026-10-12 Vendor pricing review` (date first) instead of `Vendor pricing review · 2026-10-12`. Names already saved are left as they are.
- A failed automatic recording name no longer shows a message in the corner of the window. The recording keeps its default name and the reason goes to the log without any recording content.
- Pipeline qualification now checks the bridge wire surface instead of byte-hashing five source files. Comment-only edits no longer need an owner re-pin, while framing constants, fixture round-trips, commands and enum values still fail until the checked-in expected surface is deliberately regenerated.
- Regenerating the bridge golden frames no longer needs a hash edit in `scripts/fixtures/audio-provenance.json`. The sensitive-content gate now admits the JSON fixtures under `tests/fixtures` by path pattern, still rejecting invalid JSON, sensitive file names and any export-shaped key (session, recording, transcript, call) beyond the protocol identifiers the manifest lists. Audio and other media keep exact SHA-256 provenance, and older commits are still checked against their own manifest.
- Internal: the four copies of the phone-to-Mac framed transfer code are one shared `ScarecrowFramedConnection`, with each caller's timeouts and errors kept as they were. The iPhone app's 2,600-line main source file is split into eight files of under 500 lines. Golden bridge fixtures now cover reading, editing and undoing a recording's transcript. On the Mac, the Capture audio controls are their own model, Start readiness and the recorder status badge are derived in one place and pinned by a characterization test, a recorder response timeout is a typed error instead of a compared message, and the SHA-256 hex check is shared.
- Without a Participants list, live speaker updates cost about the same late in a long recording as early on. A new detection resumes the previous speaker fold instead of refolding the whole journal, a batch of earlier-line detections costs one fold, and the update sent to the Mac is built from the lines that changed. At 4,000 lines a detection write takes about 8 ms instead of 70 ms and its speaker snapshot about 2 ms instead of 48 ms. With a Participants list every update still refolds the journal (about 23 ms and 14 ms at 4,000 lines). With the recording scrolled back, new lines are added to the Mac transcript without re-matching every line, and punctuation looks up only the lines its windows cover.
- The test runner finds every `tests/**/test_*.py` on its own; the 401-entry hand-kept list is gone, and `tests/suite_excludes.txt` names the one file kept out and why. It keeps 8 files running at once, starting the next as soon as one finishes, instead of waiting for each batch of 8 to drain. Tests share a `wait_until` polling helper with a `SCARECROW_TEST_TIMEOUT_SCALE` multiplier and a `short_socket_dir` fixture in place of hardcoded `/tmp` socket directories.
- The Mac app now receives live speaker updates as changes instead of the whole speaker snapshot each time, so the update size no longer grows with the recording. Each Mac connection opts in at hello (`live_speaker_deltas_v1`); older clients keep receiving full snapshots. A full snapshot is still sent first, on a session change and every 32nd update, and the Mac re-requests the snapshot if an update cannot be applied.
- Long live recordings stay responsive: replaying the speaker journal is linear per fold, no longer quadratic, each speaker write reads only the journal lines appended since the last read, a voice's earlier lines are journaled in one write and fsync, and the Mac transcript pane rebuilds only when its transcript, annotations, session or follow state change.
- Summaries of multi-segment or long recordings send the live notes draft once, to the final merge step, instead of with every segment. The model's context window is now capped by the model's own limit and the Mac's free memory, so a very long transcript is split and merged instead of overflowing. Saved summary inputs keep the transcript once, about a third smaller, so recordings of about 4,000 lines can be summarized (they previously failed the 8 MB input limit).
- A llama-cpp-python upgrade now fails the test suite until the host grammar tests pass against the new version and `scripts/record_host_tested_version.py` records it (README, Dependency bumps). The live summary's grammar check reads private llama-cpp-python attributes, so an untested upgrade could silently skip it.
- The installed Mac app no longer names the checkout it was built from: it runs the bridge through a per-user launcher shim that the installer points at the current checkout, so moving the checkout needs a reinstall, not a rebuild.
- `speech-stack` is referenced through the gitignored repo-relative link `vendor/speech-stack`, created by `scripts/setup.py` (from `SCARECROW_SPEECH_STACK_ROOT` or the main checkout's sibling), instead of an absolute path in `pyproject.toml` and `uv.lock`.
- Package, runtime, Mac and CHANGELOG versions are checked together by `scripts/check_versions.py` before every Mac build and install. The app records the runtime version it was built against, and the installer refuses a candidate built for a different one.
- Long live recordings no longer slow down per transcript line. The runtime updates its live projection incrementally per event instead of re-parsing and re-projecting the whole transcript, with output identical to a full recompute: about 0.6 to 3.7 ms per line up to 8,000 lines, where it was about 400 ms per line at 2,000 and growing.
- Speaker detection no longer re-parses the whole transcript on each journal write, and its carry-forward starts at the detected line. At 4,000 lines a detection costs about 450 ms instead of 740 ms; the journal fold is still linear in transcript length per detection.
- The Mac live transcript keeps its entry order as deltas arrive, builds speaker turns once per change instead of on every view read, and groups blocks without copying them. The pane still does one linear pass per update.
- Sidecars, summaries, reviewed tasks, speaker names, settings and decision records share one durable write path (`scarecrow/atomic_io.py`): a hidden same-directory temp file, `F_FULLFSYNC` on macOS, an atomic rename and a directory sync. Writes that used to rewrite `summary.md`, `task_review.json`, diarization sidecars and speaker-name overrides in place can no longer leave a torn file after a crash or power loss.
- Bridge logs use the Mac app's line format (UTC ISO-8601 milliseconds, level, process tag) and record bridge and runtime INFO. Outside debug, repeated "Slow …" warnings are limited to one per minute per message and marked `[sampled suppressed=N]`; debug logs keep every line. The Mac app writes INFO at once on a background queue and flushes on quit.
- Mac 0.6.0 prepares the combined Recordings, guarded app-audio and phone-save reliability release. GPU scheduling defaults remain unchanged; actual GPU and owner/device qualification are reported separately.
- Mac 0.5.5: The Mac app package version is 0.5.5.
- Current-source Capture uses one microphone selector, separate source gain and mute controls with gold selected-state styling, and concise pending/unknown/failure notices; ineffective app-routing selectors are omitted. Saved Mic-people preferences only bias microphone speaker labels for high-profile ties within 1e-6; invalid saved names are filtered, and preferences do not add Participants membership. A manually chosen mic participant list, an unscoped list, or an explicit empty list overrides that preference; a system-only list leaves it independent and preserves open-set Mic identity while System assignments remain rostered.
- While you are scrolled up in the Capture transcript, the view holds still: new rows append below, late rows that belong earlier wait, and Jump to latest shows how many are waiting; scrolling back to the bottom or jumping shows them.
- The live summary, notes and transcript rows show elapsed time in one format: MM:SS, or H:MM:SS past an hour.
- Summary and tasks share one review page with owners on task rows, one Corrections box and a "No tasks" button; row edits and removals save directly, and corrections revise summary and tasks together.
- After Process finishes, the app stays in its current destination and refreshes the Recordings catalog; choose the finished recording there to open its saved Summary.
- Speaker edits are locked while the recording processes, with a visible explanation.
- Mac 0.5.2: iOS uses shared dark tokens (`#17191c` background, `#232529` surface, neutral text/borders, gold actions and coral recording); the dark UI stripe and Mac/iOS launcher icons use the charcoal `#17191c` field while preserving the textured tan artwork. Gold action accents are unchanged; the coral recording accent is lightly tuned to `#db7059` for 4.732:1 contrast on the surface.
- Mac 0.5.2: Capture groups consecutive speaker turns, keeps original edits stable while detections arrive, and gives transcript and summary independent follow controls. Summary resizing and collapsed updates remain visible at narrow widths; annotation Enter saves only after success and Shift+Enter adds a line.
- Mac 0.5.2: Live notes append bounded critical points, retain complete older history, and track Context/Note/Task contributions independently. Header activity, pending notes and persistent failures remain visible; malformed output has finite retries and preserves good content.
- Mac 0.5.2: Display punctuation shares the existing local child, preserves every word and number, and falls back to original text after failure. A bounded independent cache and sequence recovery support reconnects without rewriting raw text or moving the reader.
- Mac 0.5.2: Speaker edits share atomic journal validation and ID allocation. Novel split voices remain Unidentified until separate turns corroborate them; promotion preserves human corrections and does not publish provisional/default names as human voices.
- Mac 0.5.2: Activity updates no longer rewrite saved summary history, and idle punctuation polling reuses unchanged window membership. Non-ASCII spelling stays exact while ASCII capitalization remains allowed.
- Mac 0.5.2: Unreadable or over-capacity transcript evidence rejects speaker changes without stopping recording or retaining an unpublished voice allocation; retryable concurrent reads have a finite budget.
- Capture keeps reading position independently in transcript and live notes, shows live-summary activity and active elapsed time, groups same-speaker chunks with original-turn edits, and requests only material new notes. Annotation popovers use the invoked category; Return saves and Shift-Return adds a line.
- Screen-seizing verification (XCUITest, real-HID UI automation, screen capture) runs only at a major milestone: a release, an owner-qualification install, or a walkthrough (`native_mvp_gate.py mac-ui`). Commit hooks, push hooks, and phase gates stay headless; INV-12 and a hook contract test enforce it.
- Headless Mac tests now pin three CLEAR fixes: Accept on the summary review keeps Capture selected with Start ready and refreshes the library without opening the recording; the sidebar toggle and the Participants and review-task remove buttons keep 44-point hit areas, with each Participants row grouped for VoiceOver; and the Audio popover shows an applied mute as selected, offers one microphone choice, and draws every control as disabled when the recorder is lost.
- Native shared, iOS, Mac, and all gates reuse the checkout-local `.build/native-ui-derived-data` cache; Shared, iOS and Mac test runtime products and per-invocation XCTest result bundles remain temporary and are removed on success, failure, timeout, or signal.
- Per-app tap routing activates only with owner-minted source-clock provenance and an explicit host gate (closed by default).
- Prerelease Mac UI journeys locate the fixture window as Window or Dialog,
  dismiss Help through the application, and no longer drag-resize the window;
  720/1040-point layout stays covered by headless mounted render tests.
- Mac Models readiness uses recorder status observations, keeps configured, asset, and runtime
  evidence distinct, and orders status commands with GGUF selection commands.
- The Mac microphone permission protocol, state and live provider move unchanged to
  `native/ScarecrowMac/Services/ScarecrowMicrophonePermission.swift`; no owner, bytes
  or permissions change.

### Removed
- The unused `mlx-vlm` dependency and its version pin.
- The unsupported mlx-vlm summarizer backend and its `SCARECROW_SUMMARIZER_MLX_MODEL_ID` setting. A leftover `SCARECROW_SUMMARIZER_BACKEND=mlx` now means `gguf`.
- Retired the legacy Mac CloudKit polling consumer and STT speech-daemon stack
  (`ScarecrowMacCoordinator.swift`, `ScarecrowSpeechStack.swift`,
  `ScarecrowMacViewModel.swift`, the legacy STT test suite
  `ScarecrowMacLegacySTTTests.swift`, and the CloudKit sync/scheduler/receiver
  components in `ScarecrowImport.swift`). The surviving Mac receive path is the
  authenticated phone-to-Mac local nearby transfer, which commits through the
  canonical local committer with durable `phone_import.json` receipts and
  quarantine handling. This retirement did not break an active receiver and
  neither qualifies nor deletes existing fallback uploads: uploaded phone
  packages already had no production Mac cloud consumer or acknowledgement (an
  existing no-consumer retention gap) and remain retained; the exact receipt is
  still required before purge.
- The iPhone no longer falls back to iCloud. It sends recordings to the Mac only over the authenticated nearby connection, and the iOS and Mac apps no longer carry CloudKit code or iCloud entitlements. Recordings waiting to send stay on the phone and retry over nearby.
- The test-only Python phone-package importer and support for legacy `corrections.json` files are gone. No existing recording used `corrections.json`; the Trash tombstone helpers that production still uses now live in `scarecrow/trash_tombstones.py`.
- The read-only live speaker and echo suggestion prototype, Python and Mac, is gone. It was never turned on during capture, so no recording carries its data.
- Processing no longer runs the FLAC compress step, whose output nothing read, and the unused Session compression helpers that deleted the source WAV after compressing are gone. Recordings keep their WAV audio; the Process step list still shows Compress as skipped.
- Dead code from the retired terminal recorder is gone: the old post-session artifact pipeline, debug-log migration, `scarecrow/shutdown.py`, unused helpers and re-exports, and five unreferenced diagnostic scripts.

### Fixed
- Quiet system speech uses noise-relative admission instead of fixed volume cutoffs, while archived audio and device-refresh behavior remain unchanged.
- Live speaker changes use finer boundary detection and reject unreliable word timing.
- Live summaries suppress repeated points while preserving changed facts, quoted text, and the earliest point’s identity.
- Prevent duplicate named speakers within a session: recognized voices reuse existing names, manual naming and Undo reject collisions, and the configured microphone owner shares an existing roster identity. Human speaker corrections remain authoritative.
- Live speaker assignment now offers directly clickable names, including for confirmed voices. Same-name identities are distinguished instead of appearing as identical choices; global Merge remains separate.
- Live summary display also removes plain known-speaker prefixes before capitalized point text, using the same rule as speaker markers. Quoted text, possessives, lowercase named subjects and action owners retain their names; stored text stays unchanged.
- Punctuation recovery accepts the Mac app’s active-session snapshot request by resolving its full session path to the current library recording before applying the file guard.
- The punctuation status stops saying “refreshing” after its recovery attempts finish. Snapshot requests now wait for the previous response, and failed recovery keeps original text with an unavailable notice.
- Moving a recording to Trash stops its interrupted-audio preview immediately. Leaving the library also stops that preview, so audio cannot continue after its controls disappear.
- Processing can finish after speaker confirmation adds legacy name mappings. The summary uses a new, guarded immutable input while retaining any earlier generated version; source changes and unrelated edits still stop selection. A matching summary also keeps its current status when processing releases the recording and publishes speaker names.
- The earlier-recording suggestion during Capture shows its Connect and Not related labels again; a long title had squeezed both buttons to unlabeled bars.
- When fewer than two speakers are named, the live summary no longer puts a name in front of every point; the after-Stop summary does the same when one speaker is labeled. A live point that already has its own subject ("Students asked about Lab 4") no longer shows a speaker name in front of it.
- The live summary no longer reads like a line-by-line copy of the transcript. Each update now adds key points in proportion to how much was said: one for a short stretch, up to three for a long one. Decisions, actions and questions are never cut to fit.
- References no longer shows "recording source is unavailable" while recording when References is turned off.
- When the speech service falls behind during a recording, the "missed some audio" warning now clears once live transcription resumes, instead of staying red until Stop. It no longer says "failed after retries".
- The Context, Notes and Task text boxes now have a visible border, so they no longer blend into the help text above them.
- Recovering a recording that was interrupted before Stop now processes it instead of stopping at Check recording with "legacy pipeline checkpoint requires explicit admission".
- An interrupted or recovered recording now shows the Name typed during Capture in the Library instead of only its date.
- An interrupted recording that still has audio (Recordings > Needs recovery) can now be moved to the macOS Trash from the row button, context menu or details, after a confirmation that says it was never recovered and can be restored from Trash; live, processing and evidence-bearing recordings stay protected.
- Move to Trash no longer fails with "unknown Trash intent" in a library with more than 256 past Trash records, and an unfinished Trash move always shows as pending instead of hiding its recording.
- Live mic lines spoken before echo cancellation took over keep their real start time. The line was stamped at the moment of the switch, and the next line could be stamped at the very start of the recording.
- Mic speech from the first seconds of a recording is no longer lost when echo cancellation starts mid-poll. The raw fallback audio was discarded before it could be transcribed (one owner test lost its first 26 seconds).
- The raw mic audio handed over when echo cancellation takes over is queued behind a running mic transcription instead of being skipped.
- `scripts/capture_status.py` keeps reporting while a recording is paused and reports Not recording after Stop or Discard, instead of calling a paused recording gone.
- The built-in microphone records your voice during a FaceTime, Teams or Zoom call. The call app's voice processing made the mic about 32 dB quieter for every other app, so the Mic meter stayed still and no mic lines were transcribed. Scarecrow now detects this mode live, boosts the mic to its normal level while it lasts, and shows a Capture warning. The original audio file is kept unboosted.
- In a live session, the Participants pane header shows the time of the note its rows edit, not an older selected note.
- The "recordings were interrupted" notice on Capture can now be dismissed with its close button. It stays away until a new recording is interrupted, and trashing or recovering the old ones does not bring it back.
- Interrupted recordings in Recordings now show what you need to decide: when they started, how much audio each of Mic and System holds (even when the recorder never closed the file), how many spoken lines were saved, the last few lines, and a Play button for the original audio. Playback uses a temporary copy, so the original files are never changed.
- An interrupted recording that saved no audio at all no longer offers Recover. It says there is nothing to recover and offers Move to Trash, which keeps it in the Trash so it can be put back.
- Live summary overview and key points omit redundant speaker labels and headings while preserving named subjects, quoted authorship, task owners and stored speaker identities.
- Capture uses the available row width for full annotation labels, including Participants, before falling back to the secondary menu. Pause/Resume stays in place when paused actions appear.
- Recorder notices, transient busy/timeouts, degraded connection presentation and non-undoable acknowledgement now use typed kinds or allowlisted error codes, so changing display copy cannot change those decisions. Restart status uses the configured attempt limit, and unknown diagnostic kinds receive generic unavailable copy.
- Skip or Discard requested between pipeline completion and gap filling, or while connected-recording context is saved, reaches its control handler before processing reports success. A Discard that supersedes Skip during release is retained through final control consumption.
- A local summarizer is no longer refused as "not owned by this user" when the Mac is under very heavy load. The check now looks up the listener on its port directly instead of scanning every running process; a listener it cannot prove is yours is still refused.
- Retrying a timed-out archive step no longer fails with "recording permit already released" when the previous worker finishes at the same moment. The retry now waits for a fresh permit instead of reusing the one being released.
- A transcript turn that finished while a segment rotated or the recording stopped is now saved together with its audio position. Before, such a turn was saved without one, and later reads of that recording's turn-to-audio map refused the whole recording as incomplete.
- Markdown export and the daily and weekly reports now show finished tasks as `- [x]` instead of unchecking every task. JSON export lists them in `tasks_done` when any task is finished.
- Summary HTML and PDF files made for a summary version were titled with a random temporary folder name (for example `.generation-mbhcxjj7`) when the recording had not been renamed. They now use the recording's name, and rendering the same version twice gives identical files.
- With app filtering switched on, a recording that had gone back to All apps after a filter no longer loses system audio at its next segment rotation: rotation now asks for the same re-check that a microphone switch already triggers, so the new segment's audio is let through once the tap reads back as All again. With a filter still applied at rotation or an AEC restart, the recording now keeps that filter instead of losing system audio until Stop: the kept tap qualifies again only while it reads back exactly the filter last verified, and system audio is held off until a fresh check, started on the same 150 ms monitoring pass as the rotation, re-applies it, never let through as All. Any drift, or a second rotation before that check, still fails closed. App filtering is still switched off in the shipped app, so none of this is visible yet.
- When app filtering is on and a recording is filtered by Only or Except, a device-list refresh used to abort and leave the recording without its microphone and system capture. It now completes: system audio stays muted until the saved app choice is re-applied to the rebuilt tap, the same way a microphone switch does. This has no effect in the shipped app, where app filtering is still off.
- A new voice that only speaks in short fragments (under 3 words or 1.5 seconds of speech) no longer stays Unidentified for the whole recording. Fragments that sound alike at a lower bar (cosine 0.30 instead of 0.55) now count toward the same provisional Speaker N, and the earlier fragments are labeled once a second one arrives. Chosen over a minimum fragment length (it would only discard the evidence) and over assigning unknowns to Participants (it would force names on unrelated voices); no wire or Mac change. Safeguards: it applies to short fragments only, only when the fragment sounds closer to that new voice than to any confirmed voice, so the main voice's attribution never changes. Such a voice stays provisional (it is not promoted to a confirmed speaker and cannot be renamed or merged globally, but you can still assign its lines by name one at a time), and one-off or unrelated fragments are still never promoted.
- The Settings Access card's recorder row now shows the same status as the Capture badge, so it can no longer read READY while Start is disabled (for example while microphone access is denied or the app selection is unconfirmed). It previously used its own rules.
- Test runs no longer leave `scarecrow-native-pipeline-*` directories in the temp folder. The native pipeline test harness builds its session directory inside the suite runner's per-run scratch, which the runner removes whole even when it kills a timed-out or signalled test, and a regression test kills a harness mid-run and checks nothing is left behind.
- Live speaker names no longer replace a speaker name you set for a whole voice. When post-processing publishes the names from a live recording, a line that your own cluster name already covers keeps that name, instead of being overridden by the live one.
- Long recordings with many live-named lines now publish their names. A recording with about 2,700 or more named lines was skipped because the undo history for the publication was too large; same-speaker lines are now stored as one grouped record, so recordings up to the 8,192-line limit publish, edit and undo normally. Existing recordings and their undo history read exactly as before.
- Editing a summary in Recording detail no longer duplicates the Action Items section and the "Generated by Scarecrow" footer, and an export taken before you click away now matches the saved version. The editor shows the summary text only; the task list and footer are kept from the version you edited, and older drafts that still carry them are cleaned up when the edit is sealed. Editing tasks also keeps finished (`- [x]`) items checked instead of unchecking them.
- The Mac app installs again. The team signing requirement was also applied to the embedded ScarecrowShared framework, which then failed strict signature verification and stopped the installer; the requirement now admits both identities, still anchored to team `4CJ49V6QHW`.
- The Capture badge, ring and Start button now agree. The badge reads CHECKING during a pre-reprocessing check, NEEDS ACTION with Start off while microphone access is denied, and CHECK AUDIO with Start off while an app selection is still being applied. A saved selection the recorder cannot filter reads MIC ONLY. An error no longer shows NEEDS ACTION while Start still works. The ring offers no action while a Start is pending, and Start re-checks every condition after the microphone prompt.
- Choosing a summary version on the Mac is now also checked against the transcript the app last read. If the transcript was replaced in the meantime, the choice is refused as stale instead of being applied to the newer transcript.
- The last lines spoken before Stop now go to live speaker detection like every other line. The final flush and the stop-time drain kept no audio for them, so detection skipped them. Detection still ends at Stop, so lines it has not reached by then stay unlabeled.
- Starting a recording follows the system default microphone instead of locking onto the device that was default at Start. Before, a later restart could reopen that device and warn that the selected microphone was missing after the default changed.
- Checking for audio device changes no longer holds the capture lock while it lists devices, so a slow device query cannot stall recording controls.
- The native test gates remove their temporary Mac apps from LaunchServices before deleting them, so Open With and `open -b` no longer see stale test copies.
- Remove line and Edit (summary, tasks, transcript) can be reached from the keyboard and VoiceOver, not only by hovering or clicking. A hidden speaker chip appears when it takes focus.
- The sidebar collapse and resize animations hold still when Reduce Motion is on.
- Long recordings (7,000 lines and more) can now be summarized. A stored summary admission now holds the transcript once: events and prompt lines refer to the snapshot's entries instead of repeating them. A synthetic 10,000-line recording admits at 4.3 MB, about half the 8 MiB limit; before, about 7,000 lines failed with `value_capacity`. Admissions and summary versions saved in the old format still load and generate.
- The recorder refuses to save an Only or Except app filter while app filtering is unavailable, so an older client can no longer store a filter that would only switch system audio off. Gain edits and returning to All still work, and an existing saved filter is left untouched.
- Phone recordings imported on the Mac, their staging folders, and the Mac and iPhone log files are now readable only by you (folders 0700, files 0600). Before, they took the default mode, so other accounts on the Mac could read imported audio and transcripts. Existing logs and their folder are tightened the next time the app starts; a recordings folder you created yourself keeps its mode.
- A failed CoreAudio device-list read is no longer treated as every audio device being unplugged, which could make the Mac recorder see a false device change. The device baseline now stays unset until the next good read.
- An optional Ollama or LM Studio connection no longer sends transcripts to a program run by another user that grabbed the service's local port first. Before each request the Mac checks that the listening program runs as you. If it doesn't, nothing is sent and Settings says why.
- A paired iPhone can no longer fill the Mac's disk. Phone imports reserve space up front and are refused while the recordings volume would drop below about 5 GB free. The iPhone keeps the recording and sends it again later.
- A nearby device that connects to the pairing window and then goes silent now loses the pairing slot after 10 seconds, so it can no longer block a real iPhone for the whole two minutes.
- Punctuated Capture lines keep their speaker's badge color instead of falling back to a name-based color.
- Live speaker fallback names agree between the runtime and the Mac app for every source spelling the Mac app accepts (`microphone`, `system`, empty).
- Starting a recording with a saved Only or Except app filter that this Mac cannot apply now warns that system audio is off and to choose All apps. Before, the system track recorded silence for the whole recording, and the only notice was a Start-page line that disappeared once recording began. The log also no longer reports these withheld frames as a missing system-audio sink.
- A summary run whose worker crashed no longer reports "incomplete" forever. Each run holds a lease until it finishes, so Process retries a crashed run (at most three times) and never starts a second run while one is still going. Summaries cut off by Ollama or LM Studio now fail as truncated instead of being published.
- A failed summary step now says why, for example "This step didn’t finish: the summary model timed out" or "an earlier attempt was interrupted; process again to retry", instead of a bare "This step didn’t finish".
- The Mac recorder now warns when the microphone sends only digital silence for 12 seconds (hardware mute, revoked access, dead interface), when microphone or echo-cancellation audio is dropped (repeated at most once a minute with the running total, instead of once per recording), when a pinned microphone disappears and recording falls back to the default input, and when system audio or echo cancellation could not start, with the reason.
- The iPhone recording card shows when audio stops recording, live transcription becomes unavailable, or audio buffers are dropped, and keeps Stop on screen so captured audio can still be saved. A failed Resume stays paused with a notice instead of hiding the recording.
- A failed iPhone recording start releases the microphone and audio session, and resuming a recovered capture no longer deletes its recovery marker when the start fails.
- The iPhone audio tap no longer takes a blocking lock on the realtime audio thread, and the Mac no longer leaks a CoreFoundation string on every device poll.
- A task correction that only says no tasks are wanted ("No tasks needed", "remove all tasks") now clears the tasks without asking the model, on the review page and on the older task decision card. A typed task correction the older card cannot apply is no longer dropped silently: the tasks stay unchanged and the card asks again with a warning that says so.
- A recording cut off by a crash or a killed recorder is no longer stranded. Launch shows a banner pointing to Recordings, the Needs recovery filter lists it, and Recover repairs WAV headers the recorder never closed (only the size fields; the original bytes are kept in `.wav-salvage.json` and restored if the repaired audio still fails its check) before processing it.
- A context rebase the model cannot run no longer stops the whole live summary. The rebase alone is turned off for the rest of the recording, the panel says earlier notes couldn't be updated, and new summary and note updates keep running on the same model.
- Start after discarding a recording no longer fails with a missing `archive_turn_spans.jsonl.incomplete` file. Discard now closes the live transcript binding and its archive journal before moving the folder, and closing a journal whose folder is gone logs a warning instead of failing the next Start.
- `scripts/cleanup.py` takes the app's recording fence and document lock before moving a recording, refuses Trash-quarantined, pending, live and already-discarded recordings, and protects action items in saved summary versions, human transcript edits and phone imports. Unreadable summary versions and phone imports stay protected even with `--force`, and `--no-summary` counts summary versions.
- A rename that fails to move the folder keeps its pending name, a rename never replaces an existing recording folder, and a session rename is journaled even when the recording was not yet registered.
- Each correction save keeps the previous valid `recording_document.json` generation. If the current file is damaged or missing, the recording opens that generation read-only with a visible notice instead of failing.
- Summary request journals, archive turn-span journals and their marker, live speaker label operations, explicit transcript flushes and finished audio archives now flush the drive cache (F_FULLFSYNC) instead of a plain fsync.
- The Mac removes nearby transfer staging folders a crash left behind when the receiver starts; a stage changed within the last hour is kept.
- The Mac installer no longer kills a recording in progress. It refuses to quit or replace the app while any recording or post-processing run is live, or when it cannot prove none is, An app that declines to quit is left running unless `--force-stop` is passed for a hung app, and even then recordings are re-checked before TERM and before KILL. The quit request is bounded so a confirmation sheet cannot stall it.
- Rebuilding the Mac app no longer makes macOS ask for Documents access again. Debug builds sign with a team-based designated requirement (`native/ScarecrowMac-designated.req`), so a grant survives rebuilds and certificate renewal; the native gate's Mac test host, which shares the app's bundle ID and reads fixtures from the checkout, is now team-signed instead of ad-hoc, which also stops an unanswered access prompt from hanging the gate; and the installer refuses a candidate that is not identity-signed. The installed app asks once more after its first rebuild under the new requirement.
- Leaving Recordings for Capture or Settings no longer discards the open recording: unsaved corrections, the loaded document and the chosen tab return with it, and a newer tab choice is not overwritten on return.
- Share Audio progress, Cancel and errors now appear on the recording being shared. Repeat Share, opening another recording, search, filter and Refresh are unavailable until it finishes, while scrolling and playback stay usable.
- Daily and weekly reports read the selected summary version, so newer recordings no longer lose their summary and tasks. A tampered version is skipped with a warning.
- A summary attempt that failed is retried on the next Process run under a derived version id, up to three times, instead of staying stuck as incomplete.
- A post-stop summary cut off at the output limit, or missing its Summary section, is no longer published; it fails with `truncated_output` or `missing_sections`. Section headings now match case-insensitively in the HTML and weekly reports.
- Reviewed tasks now take precedence over the live notes draft and the base task rules, the live-notes correction line stays inside the Summary section, and targeted edits use only the frozen permanent context.
- Each generated summary version records its model, tokens, words and time in the footer again, and the HTML Data band shows them. Targeted edits keep the parent's footer.
- A summary version's request journal binds the admission by digest instead of a full second copy; a synthetic 4-segment recording drops from 13.1 MB to 5.5 MB of summary storage.
- Version exports honour `SCARECROW_PDF_REPORT_ENABLED=false`, and export failures log the exception type.
- One unreadable or invalid custom report template is skipped with a warning instead of hiding every template, and fenced report JSON from the model is parsed.
- iPhone Rename and Edit Details keep the sheet open with your exact text when a save fails, show why there, ignore repeat taps while saving, and close only after the save is confirmed.
- iPhone Re-pair and Forget Mac ask for confirmation first. Cancel keeps the pairing; confirming removes it once.
- The iPhone live transcript follows new text only while you are at the latest line. Scroll up to read and it stays put; Jump to latest returns to following.
- A bridge worker that fails while serving or shutting down now writes the traceback to the bridge log instead of exiting silently, and a worker that stops because the Mac app quit exits cleanly, so the supervisor no longer restarts it.
- When live speaker detection stops or skips a turn, the log names the exception type with its traceback instead of an empty reason.
- Task review corrections in the maintenance CLI run in a separate model process limited to 120 seconds. A hung model now prints "timed out" and keeps the current task list.
- Echo cancellation now listens to the microphone you record with. Before, it always used the built-in mic, so with an external mic selected the archive held that mic while the transcript came from the built-in one. The selected mic is used at start, after switching inputs and after an audio-device refresh.
- A hung summary model no longer blocks Process: native summary generation runs in a killable child, each model call is limited to 120 seconds, and a timeout fails the generate step with a visible error while the recording stays protected.
- iPhone recordings waiting for the Mac now send themselves. Scarecrow retries them one at a time at launch, when the app returns to the foreground and after pairing, finishes an in-flight send briefly in the background, and adds "Retry all (n)" to Recordings. If the Mac is not nearby, the rows stay ready without an error card.
- A failed integrity or receipt check on the iPhone no longer locks a recording out of delivery. Only a rejection from the Mac is final; Retry rebuilds the staged copy from the library, and recordings locked this way by earlier builds become sendable again.
- Recordings the Mac rejects show "Can't send" and keep Share Audio, Rename and Edit Details. Retry and Try again appear only when a retry can work, and a retry that cannot run now says why.
- The Mac no longer blocks folder changes after rejecting a phone recording. Transfer state follows typed receiver events instead of status text, and transfer failures are logged with their error.
- A recording whose events the Mac cannot decode is now rejected as final instead of dropping the connection. The iPhone used to treat that as the Mac being unreachable and kept retrying the oldest row, which blocked every later recording.
- A Mac rejection reached during automatic delivery now retires an older failure card's Try again, so it can no longer resend that recording.
- When iOS ends a send's background time, the send stops right away instead of holding its delivery slot until the network timeout.
- A recording quarantined for conflicting event metadata stays quarantined across relaunches, even when an earlier phone-side delivery fault was recorded on it.
- iPhone copy no longer mentions iCloud: the microphone permission, the "Waiting for Mac" delivery status and the Device and Transfer card describe nearby-only delivery.
- On-demand reports and automatic titles are no longer refused for realistic recordings. The capacity check measured the whole recording snapshot (about 1 MB) against a 47 KB allowance, so every realistic recording was refused; it now measures the prompt actually sent and sizes the model context from it, up to 131,072 tokens. The 1 MiB input limit is unchanged.
- Report and title generation now asks the local model for raw JSON under a grammar. Previously the Markdown cleanup emptied JSON that lacked a `## ` heading and then forced a `## Summary` prefix, so report and title output could never parse.
- Failed reports and titles keep a specific reason code (for example `archive_context_capacity`, `archive_output_invalid_json` or `archive_model_load_failed`) and log it at WARNING without recording content.
- The Create Report sheet explains why a report failed in plain words (too long, model unavailable, unusable reply, busy, or recording changed) instead of a generic message or raw code. Retry stays available after the template list fails to load and reloads it.
- Other processes running as this user can no longer read the local bridge's ownership token. It used to sit in the recorder worker's command line, and the macOS process table shows a process's command line and initial environment to any process running as the same user. The Mac app now writes the token to the recorder's stdin pipe, and the supervisor forwards it to each worker the same way.
- Both ends of the local bridge now check who is on the other end of the socket. The recorder accepts only this user's Mac app process. The Mac app sends its hello, which carries the token, only to a listener run by this user that descends from the recorder it launched.
- A deeply nested JSON frame no longer crashes the recorder worker. Frames nested more than 64 levels are refused with a protocol error, and the worker keeps serving.
- The Mac app now caps each incoming bridge frame at the recorder's 256 KiB limit and drops the connection on overflow instead of buffering without bound.
- The recorder serves only from a private socket directory: a real directory, not a symlink, that this user owns and that ends up 0700. It checks that directory through an open handle rather than by path, confirms the bound socket really is its own socket inside that directory, and refuses to serve unless the socket is 0600.
- A phone event with an out-of-range legacy `elapsed` value no longer crashes the Mac app; the import is rejected instead.
- The pre-push sensitive-content gate no longer rejects new-branch pushes when a golden fixture was regenerated later in history. Each commit's fixtures may match that commit's own provenance manifest or the tip's; drifted bytes still fail.
- pyannote no longer reports usage off the machine. The bridge had posted file durations and speaker counts to otel.pyannote.ai every minute; pyannote, OpenTelemetry and Hugging Face Hub telemetry are now forced off at startup. Diarization also loads a cached model without contacting huggingface.co and downloads only on first run.
- Audio no longer offers Only selected or Except selected when this Mac cannot filter app audio. A saved filter that only turned system audio off now shows MIC ONLY with a one-click Use all apps; saved settings change only when you click it.
- Speaker diarization after recording works again. pyannote now receives decoded audio instead of a file path, so it no longer needs torchcodec and a matching system FFmpeg; after a Homebrew FFmpeg upgrade every run since 2026-10-13 had failed with `NameError: AudioDecoder`.
- Capture can start again: the recorder no longer refuses the app's audio-settings read as an invalid command. Bridge envelope metadata stayed in command arguments, so every real settings read failed and Start remained disabled with "App selection unknown".
- Reports, Move to Trash and saving participant details during a live recording no longer fail: the document epoch sent with those requests is no longer passed to their handlers as an argument.
- Capture loads saved audio settings during connection and retries one transient busy or timed-out read within a bounded startup window. Start remains disabled until fresh settings arrive, and a persistent failure stays visible with an immediately saved local diagnostic.
- Capture exposes Audio before recording and waits for an acknowledged app selection before Start. Pending or unavailable selection is shown before capture, and a deliberately empty Only selected list is distinguished from a capture failure.
- Returning to All after an unverified app selection restores ordinary system-audio capture without claiming verified filtering. Stale operations and failed writers keep their fences, and unavailable app selection is reported separately from a hardware no-frame failure.
- Audio keeps All, Only selected and Except selected available with supported preferences, retains a pending choice until fresh readback, and explains an empty Only selected list without widening it to All.
- A late echo-cancellation recovery no longer leaves a closed recorder marked unresolved after Stop. Genuine cleanup failures still retain the recording and their original failure.
- Recorder shutdown failures log the cleanup result and remaining-budget status without exposing recording content; failure ownership and recovery behavior remain unchanged.
- Recovered processing keeps an acknowledged review decision available even when the answer arrives before its waiter starts; durable replay cannot register a second unanswered request.
- The Audio control keeps its canonical accessibility identity. Review recordings opens the recovery list instead of retaining a previously selected detail. Follow resets stale scroll input before jumping to the latest transcript. Release fixtures validate recovery reading-state files and exact empty archive read locks, handle the bounded recovery-status read and bind evidence helpers to their own checkout.
- Input switching retains the current capture factory, including recovery after a failed segment reopen; archive clock binding remains attached to the replacement.
- iPhone capture retains durable pending saves and surfaces incomplete/retry state; nearby-only delivery recovers missing outbox entries and lost receipts without changing source bytes. Legacy CloudKit fallback now requires explicit policy.
- Mac Recordings repairs only verified completed-import markers with protected ownership before refresh, so finished phone imports can open without another phone replay. Original source assets stay immutable while document corrections use revision/source anchors.
- Archived edits retain one durable intent through autosave, reload, capacity refusal and retry; late replies cannot clear newer typing or another recording. Undo and explicit history acknowledgement remain separate from cancelling unsent text.
- Canonical search, exports and report jobs follow effective corrections and human voice ownership instead of rereading stale root artifacts. Task editing stays within the Action Items section.
- Mac 0.5.5: The Context editor's Save action keeps its accessibility identifier inside the editor container.
- Mac 0.5.5: The Capture Follow footer remains available while the transcript is scrolled up; activating it returns to the newest rows.
- Capture preserves its 352-point minimum transcript reading width when Participants moves into the secondary actions menu.
- A fresh recovery or reprocessing run clears the prior summary-review timeout state before showing the new run's processing steps.
- Mac 0.5.5: Processing-step updates keep the latest state for each step when the bridge queue is busy. The process overlay yields during interactive review or while a timed-out review is still processing; after a run ends, a failed step remains visible. The old live-summary pane stays hidden during review so it does not duplicate the final summary.
- Live summary Pass A prompts with selected transcript lines, only their speakers' identities/names, and current Context notes; stale-result checks fence the same selection and DEBUG stale reasons contain no transcript or speaker-name text.
- Mac 0.5.5: Live summary speaker attribution markers survive possessive names through refresh, rename and context rebase.
- With the live summary open on a narrower window, Capture keeps Start beside the meters instead of on a row of its own.
- Mac 0.5.5: With Participants entered, live speaker detection no longer folds one voice into another: each person's lines stay with their own speaker instead of being absorbed into someone else's, and a line that sounds like nobody is no longer attached to the previous speaker.
- Mac 0.5.5: The live summary now says in plain words when earlier notes could not be updated for new context or speaker names, when it stopped because the model rejected its output format (recording continues), and when notes and tasks can't be folded in for the rest of the recording.
- Mac 0.5.5: Live summary items no longer repeat the displayed speaker name in their text or also say “the speaker” or “this speaker”.
- Mac 0.5.5: Live summary speaker names stay attached to their items across refreshes, context changes and renames.
- The selected participant's check appears beside their name on a tinted row.
- A partial Participants list leaves unmatched voices as stable Speaker N labels instead of forcing them onto a named person.
- For unmatched voices, live Speaker N placeholders no longer overwrite available final diarization or voice-library names; named roster attendees keep precedence.
- Process steps float over the transcript without moving it; completed or skipped-only runs hide the panel, while a failed step leaves it dismissible. Stale Skip replies cannot replace the finished recording state or a newer Discard error.
- Mac 0.5.5: Capture transcript rows keep a stable order: by elapsed time, with ties in arrival order, so a late row lands in time order; notes and dividers break blocks at their elapsed position.
- Mac 0.5.5: After Stop, Capture keeps the speaker transcript visible while it resynchronizes, and notes use elapsed-time labels like speaker turns.
- Mac 0.5.5: A failed correction is shown above Corrections on the review page; the prior summary, tasks and your draft are kept.
- Mac 0.5.5: If review times out, Process finishes with the generated summary and tasks kept and a notice explaining what happened.
- Task name spellings are reconciled with Participants, notes and the summary; spelling changes are listed, and ambiguous or unknown names stay unchanged.
- Mac 0.5.4: Participants are entered one person per row, each with a name and a Mic or System side, instead of typed `mic:`/`sys:` text. Return moves to the next row (adding one, up to 12) instead of saving and closing; names with spaces need no quotes. Reopening during a recording, or opening any Participants note in the transcript, shows the current list (the newest note); saving edits that list rather than replacing it with only the newest names, and Delete removes that list, not an older note that was selected. Names keep their colons (`Research: Alpha`).
- Mac 0.5.4: Naming a live speaker no longer pulls other voices under that name. A line that only carried a default or carried-over speaker now moves to a newly detected voice, so a second or third person gets their own row instead of joining the first named speaker. Lines the detector placed on a named speaker stay put.
- Mac 0.5.4: Naming a line from its speaker menu ("Name this voice") names that line's voice in one step, and the name follows the voice when it is later confirmed. Undo removes the new name along with the line's move, but keeps a rename made afterwards as its own change. Unnamed voices are numbered from Speaker 1, and lines not yet assigned to a voice show "Mic speaker" or "System speaker"; neither kind of placeholder, in any letter case, is accepted as a new name.
- Mac 0.5.4: The live summary no longer crashes its model when speaker names change. The overview rewrite asked for a longer result than the model's output rules allow, which crashed the model and stopped the live summary for the rest of the recording; the rewrite is now shorter, and output rules the model cannot load are refused before generation with a logged reason instead of a crash.
- Mac 0.5.4: Remove line is disabled on a split part of a line ("Rejoin the line to remove it"), and the runtime refuses a new `exclude` of a split part. Removing a part hid it only in the live view, so it reappeared in the finished recording and summary; remove the whole line instead, which hides every part.
- Mac 0.5.4: The live summary no longer freezes on one bad batch. A rejected item degrades its speaker label instead of failing the whole batch, a batch is tried at most three times and then skipped with a visible warning, and the last 50 rejections are kept in `<session>/live_summary_rejects.jsonl` for diagnosis.
- Mac 0.5.4: The live summary model no longer reloads about every 40 seconds. Transport failures are counted per kind and every reload is logged with its reason; after three reloads in ten minutes the live summary pauses with a visible warning instead of reloading again.
- Mac 0.5.4: The Process summary no longer shows "out of date" right after speaker names are published to the recording.
- Mac 0.5.4: Summary corrections keep removed lines out and keep the participant names.
- Mac 0.5.3: The live summary no longer rejects every refresh when speakers were named only by the voice library. Library-matched names now appear in live notes, unknown speaker markers are dropped instead of failing the batch, a repeated validation failure backs off without hiding transcript, and a repeated overview sentence is shown once.
- Mac 0.5.3: The post-stop summary names speakers the live system identified, including voice-library matches, which the prompt treats as unconfirmed. Action items carry an owner prefix when the transcript states one, always include scheduled follow-up calls with day, time and time zone, and no longer show a literal `[TASK]` tag.
- Mac 0.5.3: The task decision box takes free-form corrections ("Apply Corrections") that the model applies to the task list; if revision fails, the original tasks are kept and a warning is logged.
- Mac 0.5.3: The "command operation is active" banner no longer appears at recording start: read-only speaker and summary snapshots no longer compete for the command lease, and busy replies name the real command.
- Mac 0.5.3: Capture keeps the speaker transcript after Stop when the recording folder is renamed, instead of falling back to the mic/system lanes.
- Mac 0.5.3: Split pieces of the same continuing speaker render as one row, and every speaker row uses one elapsed-time format.
- Mac 0.5.3: A single sub-0.15 s microphone token is dropped before transcription output, and the slow-capture warning no longer counts the window's own length.
- Mic-default validation filters malformed names, and system-only rosters preserve uncovered Mic identities in the speaker journal. Live-summary attribution keeps ordinary words such as “will,” “may” and “mark” intact even when a speaker has one of those names.
- Mac 0.5.2: Speaker chips retain full names, transcript scrolling holds its reading position and offers Jump to latest, and a successful command clears its transient busy warning.
- Mac 0.5.2: Default microphone and system speaker identities can be renamed directly; global merges remain limited to confirmed numbered voices.
- Mac 0.5.2: A new live voice stays Unidentified after one observation, receives a provisional Speaker N label after another distinct turn, and is promoted after a third when confirmed capacity remains. A full pool leaves it provisional instead of forcing it onto another voice; human names remain authoritative in the summary.
- Mac 0.5.2: Context rebases the complete accumulated overview and retained history through bounded requests, commits the replacement atomically and preserves IDs, timestamps and live additions. Each overview chunk uses rewrite instructions, item-only chunks use continuation, and combined system/user prompt text stays within a 12 KiB UTF-8 budget. Common names such as Will, May and Mark remain valid in prose and headings; only unique speaker names in explicit `Name:` attributions are canonicalized, while unknown attributions and malformed markers remain rejected.
- Mac 0.5.2: Process freezes an explicit model choice for its recording, admits it asynchronously with visible progress and the original error, and keeps recovery pins session-bound. Legacy preflight checks qualified selection before transcript/audio validation, default discovery and full-file hashing; pinned recovery does not synthesize version-1 checkpoints. GGUF metadata inspection accepts large valid tokenizer arrays within bounded element limits; this does not establish a full-file hash or model load.
- Mac 0.5.2: Native bridge startup remains idle and leaves interrupted session markers and decision journals untouched. Recover is an explicit action for the selected Recordings row; pending decisions are delivered only to that recovery's live connection.
- Mac 0.5.2: Recordings offers targeted recovery for a safe recorded-phase session with a structurally complete pinned summary job and either no pipeline checkpoint or an exact recognized, regular version-2 pre-step-admission checkpoint bounded to 8 MiB; runtime admission validates the full pin and checkpoint. Version-1, malformed, unknown, incomplete and symlinked checkpoints, unsafe evidence and live ownership remain unavailable or guarded.
- Mac 0.5.2: Capture's automatic focus priority respects macOS keyboard-navigation preferences; when the system assigns default focus it targets Start when ready or Capture navigation while connecting. The summary divider remains keyboard-accessible under All Controls, supports arrow resizing and Return reset, and retains pointer and VoiceOver controls; Recordings and Settings have distinct navigation focus IDs.
- Mac 0.4.1: Renaming a live speaker now saves. The rename and snapshot requests were rejected because the Mac's request envelope leaked into the speaker change. Enter or Save saves, the typed name survives new lines, and a failed save stays open with the error.
- Mac 0.4.1: The live transcript stays where you scroll until you return to the bottom or use the jump-to-latest arrow.
- Mac 0.4.1: Recording details open in a popover that closes on save; save confirmations clear after 6 seconds; the sidebar button switches between icons and labels instead of hiding the sidebar.
- Mac 0.4.0: Mac test runs no longer read the installed app's Nearby pairing Keychain item, which hung headless tests and raised a Keychain prompt.
- Mac 0.3.3: The Name editor saves on Enter, closes after saving, has no New button, and the name appears in the Capture header; the duplicate [NAME] transcript line is gone; the empty app include/exclude picker is replaced by "App filtering isn't available yet. Scarecrow records all system audio."
- Mac 0.3.3: Stop and summarize no longer fails with repeated "machine projection exceeds byte budget" errors on longer recordings; system-audio span envelopes are coalesced, the live projection update is atomic and bounded, and live-mirror failures are logged once instead of blocking finalization and rename.
- Mac 0.3.2: Native recorder startup now provides actionable reconnect guidance and records bounded, content-free diagnostics.
- Native Mac version and build identity: prepared Mac 0.3.1 for corrective builds while keeping iOS (0.1.0) and Python (3.1.0) marketing versions unchanged; reserved monotonically increasing integer build numbers for canonical macOS install builds with persistent project-contained state; linked worktree installs fail explicitly.
- Interrupted legacy recordings can be reviewed in the Mac app under Needs recovery and reprocessed after explicit confirmation; protected or unavailable reasons remain visible, and old pending decisions are not resumed.
- Confirmed legacy reprocessing shows checking progress during admission and prevents repeated recovery, Start and recordings-folder changes until admission succeeds or fails.
- Mac San Francisco text now scales across screens and editors: Standard 100%, Large 120% (default), and Extra Large 140%.
- Failed recording-metadata and voice-name saves retain the entered draft for correction and retry; successful metadata retries refresh saved detail and audit state.
- Nearby keeps paired-device identity separate from transient transfer status; Mac copy describes receiving from the paired iPhone, and a failed transfer retains the recording on the phone with Nearby retry guidance.
- Native AEC start diagnostics include the admitted start clock after startup/rebuild and successful source resume without implying callback maturity.
- Native transcript persistence retains divider throttling and FIFO duplicate suppression; resumed sessions reset divider timing, recorder warnings surface once, and observed input names provide a nonblocking possible-Bluetooth advisory.
- Preserve buffered fallback speech when native microphone transcription switches from raw audio to ready AEC.
- Restore native hotplug/recovery and mute/resume warmup behavior; retain failed-close evidence and show bounded rotation waits for unfinished transcription.
- Native Stop and Discard require durable source and batch closure, Session finalization, rename and marker operations; failures retain the primary error, exact capture graph and recovery markers instead of reporting success. AEC closes before its far sink retires or the final transcript tail drains.
- Native INV-3 responsiveness is qualified through synthetic software boundaries: actual lifecycle/bridge handling stays responsive during held teardown, and the actual Swift client leaves MainActor responsive during a held response. Physical hardware responsiveness remains unqualified.
- System-audio shutdown proves pending opens, ingestion, writer termination and archive closure within one deadline; failed proof retains resources and incomplete markers without retrying or promoting late completion to success.
- Failed partial mic+tap construction retains its acquired IDs and original setup/cleanup errors instead of silently forgetting unresolved resources.
- Mic+tap destruction propagates CoreAudio failures and retains unresolved handle ownership; a failed aggregate close prevents dependent tap destruction.
- Echo-cancellation source teardown fences admitted callbacks and pending opens, drains accepted DSP work through one shared deadline, and retains typed failure evidence and unresolved resources instead of claiming a successful close.
- Native raw-microphone capture reconnects invalid or stalled streams through the existing bounded lifecycle worker, preserving archive/source-clock and AEC/system resources while reporting failed or stale recovery.
- A failed or stale input-device switch restarts the previous echo-cancellation capture (or shows a visible raw-mic warning) instead of leaving AEC stopped; two AEC aggregates are never live at once.
- A local model service connection saved in the Mac UI is now the one new summaries use; env configuration is only the fallback.
- Native summary selection is confirmed again: selection receipts now carry their `select_summary` action instead of defaulting to "edit".
- Summarizer GGUF discovery checks candidates by metadata only instead of hashing every multi-GB file (twice) silently; pinned jobs still verify content.
- Summaries keep legacy speaker names when the edited recording projection is read-only or in source conflict, instead of silently dropping all labels.

## [0.3.0] - 2026-10-08

### Removed
- Retired the Textual recording application, layout, snapshots, and default CLI capture startup. Recording uses the native macOS app; `reprocess` and `speakers` maintenance remain available. Textual is now optional for the standalone live-caption prototype.

### Changed
- Mac installation builds reuse the worktree DerivedData cache while temporary signed candidates are cleaned after every attempt. Native Mac marketing version remains 0.2.0, separate from the public CLI/package version.

## [0.2.0] - 2026-10-04

### Added
- Native post-session immutable summary admissions, digest-verified recovery and
  selected generation versions. Summary/task review publishes preserved children;
  bounded archive version pages expose guarded identities and stale input state.
  Synthetic validation does not establish real-model or native UI qualification.
- Canonical scoped voice projection and guarded human assignments at the source checkpoint;
  shared archive/summary/calibration/rebuild labels, Remember ON by default with
  admission prevented when global or per-confirmation Remember is OFF
  and conservative corrected-origin suggestion quarantine.
- Immutable digest-bound job snapshots and contained synthetic summary-version
  metadata selection with collision-safe retries and selected-input stale state.
  Original artifacts remain read-only. Source checkpoint behavior is covered by
  its accepted automated receipts; final shipment validation, real-model
  qualification and unverified native/UI workflows remain distinct.
- Bounded schema 2 human history with changed-field deltas, checkpoint compaction,
  actual undo bounds and visible byte-budget horizon state. Oversized changes
  require explicit acknowledgement before saving without undo; machine state
  revisions retain human history and receipts independently.
- Native component selection commands with guarded project state and pinned summary job identities across retries and recovery.
- Mac Models readiness mount with an injected observation client and
  bounded component list/status transport on the existing runtime coordinator.
  Configured, asset and loaded runtime evidence stay distinct; capture admission
  remains independent of probe deadlines and stale responses.
- Compatibility reader checkpoint for unsupported document and history versions:
  preserve sidecar bytes, show raw original text and available original summary
  read-only, disable mutations/corrected export and report corrected search incomplete.
  Schema 1 reads remain compatible. Schema 2 source checkpoint acceptance and
  shipment validation are recorded against their exact candidate receipts;
  installed and live owner behavior remains separate.
- Searchable recording library with lifecycle filters, transcript and
  summary detail, revisioned wording/notes edits, history/undo and corrected text
  export. Uncertain saves retain drafts until durable receipt reconciliation.
  Retry save reuses the original frozen mutation; unresolved outcomes block
  export, and discarding a pending draft requires reload before further writes.
- Synthetic native state and offscreen normal/narrow render fixtures.
- Documented archive mutation guards (`expected_revision`,
  `expected_source_sha256`, and existing-entry `expected_digest`), receipt-first
  retries and timeout reconciliation. Capability-confirmed fallback and distinct
  validation/capacity/busy errors preserve truthful read-only and failure states.

### Fixed
- Preserve user-sized fixture windows and use measured, bounded UI scrolling;
  keep byte-limit validation headless and retain actual extreme-metadata journeys.
- Validate exact Xcode-exported receipt names while retaining all run, case, nonce
  and duplicate-evidence guards.
- Compare the UI fixture’s exact canonical executable path so macOS `/var` aliases
  preserve ownership checks without accepting another binary in the bundle.
- Keep normal `mac`/`all` checks and commit/publication hooks headless; screen-seizing
  Mac root XCUI journeys run only through the explicit prerelease milestone gate.
- Confirm removal before Settings Re-pair or Forget iPhone; Cancel leaves the
  saved pairing unchanged, and confirmation consumes the requested action once.
- Describe acknowledged saved app preferences and microphone permission in Audio
  controls without internal implementation terms or claims of applied filtering.
- Use exact-label-or-value UI predicates for 512-character reference metadata and validate
  cleanup of only the fixture's exact nonce preferences suite, accepting an absent
  domain or a structurally empty plist. Build artifact signatures are verified;
  trusted-signing runtime execution remains **UNVERIFIED**.
- Allow the current processing owner to select its completed immutable summary
  without opening archive editing or releasing the active recording marker early.
- Bind edit retries and uncertain-save reconciliation to the original request
  intent; reject conflicting or unprovable mutation reuse.
- Include archived notes and tasks in frozen summary input and prevent older
  annotation updates from replacing accepted correction wording.
- Display the selected digest-verified summary with its stale state; use labeled
  legacy text only when no version is selected.

### Changed
- Dedicated UI qualification stages signed products outside Documents without
  requiring developer mode to be enabled. Actual Xcode/macOS authorization
  outcomes remain observable; UI runtime qualification remains pending.
- Original recording artifacts stay immutable. Repeated legacy summary, review
  and export operations create contained derived output instead of overwriting
  original paths. Initial legacy workflows remain available on their supported
  branch; missing qualification is reported without a false successful result.
  Export callers must use the returned output location where the accepted API
  returns a truthy path rather than a boolean.
- Summary and report artifacts remain labeled original-source snapshots after
  corrections. Active and processing recordings remain read-only.
- Cleanup protects archived Tasks at proposal and immediately before move, and
  conservatively preserves unreadable correction evidence.

Final shipment validation is pending for the resulting candidate. Accepted
source checkpoints retain their own exact automated receipts. Installation,
real-model qualification and live owner acceptance remain separate.
