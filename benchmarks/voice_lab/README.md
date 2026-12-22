# AgentHub voice comparison

This benchmark runs the InterviewForge synthetic media relay and one AgentHub
orchestrator per voice turn in a transient, loopback-only VPS process. It does
not register a production route or use any account database. Deploy only on
the authorized lab machine. A service operator who can run this code controls
the lab. It is not a tenant-facing API.

## Variants

* A uses Qwen3.5 Omni Flash Realtime end to end. There is no label-producing classifier.
* B uses the Omni input transcript. The server selects the route before allowing
  speech. Technical questions require a DeepSeek V4.1 Flash 1214 answer. The
  answer is supplied to Omni for spoken reproduction. After validation we
  also added a short reply script for simple turns. B now buffers candidate
  audio until its full transcript matches the approved script byte for byte.
  A mismatch discards the audio before delivery and invokes TTS once.
  Transcript agreement cannot certify the pronunciation of the audio.
* C uses streaming speech recognition, the same server gate and the same
  specialist. Up to two public cards are retrieved in-process by AgentHub.
  Only the supplied question and relevant public evidence enter the expert
  prompt. Speech synthesis starts at a clause boundary. Brief nontechnical
  requests have local, read-only responses.

The first exploratory B used voluntary expert tool calling. Its frozen
implementation is at `c55fe6b4`. Its measurements must remain separate
from those of the server-routed variant. `35f2baee` froze the second run.
The current routing gate recognizes common short requests locally and submits
ambiguous utterances to a four-token classifier on 1214. Its usage is counted
separately from expert answers. These repairs have targeted probes only.
All arms return mono PCM at 24 kHz with the Ethan voice setting. Speaker
identity across different model families is not guaranteed. A manually
committed last frame gives all arms the same utterance boundary.

## Operation

Use a checked-out InterviewForge voice branch containing `tools/voice_lab`
and the AgentHub development environment with HTTPX and websockets 16.x.
The local operator requires the configured Beijing credential and authorized
SSH alias. Only an expiring lease goes to the transient process on stdin.
The bundle includes the loaded context policy sources, the lab runtime, the
media relay and the public card snapshot. The gateway checks the exact origin,
path, one-use grant, synthetic subject and sequential frame digests. It does
not accept arbitrary audio or model selection. Credentials, data, reference
labels and media are never part of this repository.

Use `python -m benchmarks.voice_lab.run IF_ROOT MODE TAG` from the AgentHub
root. Each generation tag is new. Development and interruption modes
(`dev`, `barge`) require the two synthetic WAVs created by the InterviewForge
synthesizer. There are no background retries. The first set (`holdout`) and
the second set (`validation`) require separately sealed JSON files and
locally synthesized inputs. They are not distributed. The exposure record
is created exclusively before any remote execution. Never reuse an exposed
set as unseen evidence. Store new sets with new digests and review their
budget before running them.

The local working directory is `.review-local/voice-hybrid31`. Each generation
reserves 0.60 CNY per arm and clip before execution, including failures.
Offline listening reserves 0.60 per bounded batch. The local ledger caps
the series at 68 slots, leaving headroom below 50 CNY. This is an engineering
estimate under the frozen tariffs and response limits, not a vendor account
spending limit. A partially written receipt is deliberately not retried.
For `listen`, reuse the generation tag. It sends only the corresponding
synthetic answer audio to offline ASR. Do not add any unrelated data to this
operator directory.

## Evaluation

1. Freeze synthetic questions and separate answer keys before examining
   system performance. Synthesize once and verify byte-identical inputs for
   all three arms. Check the runtime, site, prompt, knowledge, pricing and
   dataset identifiers in the run manifest.
2. Run the live experiment and then offline listening. Use
   `python -m benchmarks.voice_lab.audit FOLDER --blind` to shuffle the ASR
   results and expert drafts. Give reviewers only the blind export and
   frozen questions with the rubric. Keep the mapping separate.
3. Review each answer independently. Require all specified facts and no
   material errors. Record the observed conversational intent separately.
   Save an array in `judge.json` with tag, intent, boolean ok, uncertain
   and why. Run `python -m benchmarks.voice_lab.score FOLDER KEY_JSON`.
4. Report spoken intent separately from actual dispatch. Report expert
   failures separately from transcription or reproduction errors.
   Independently inspect differences between draft, visible transcript
   and recognized speech. ASR may substitute homophones and normalize numbers.
5. Report setup separately from ideal first audible playout after the last
   input frame. Use the InterviewForge interruption player for the actual
   browser graph. Local silence, receipt of a relay mute acknowledgement,
   upstream stream closure and invoice settlement are distinct events.

These are bounded engineering comparisons, not published platform experiments.
The local ledger, controlled fixture provider, short-lived SSH tunnel, shared
process, compact intent rules and manual endpoint are lab constraints.
Persistent use requires production authorization, cancellation and session
management, durable usage accounting and new evaluation sets.

## AgentHub metric integration

The v2 metrics service adds the `voice-v1` family only for labeled cases.
The trusted evaluator supplies `expected.voice_v1` with an input PCM SHA-256
and an intent of tech, control, social or interrupt. The case observation
under the same key carries the matching digest, a completion flag and optional
content-free dispatch, grading, timing and cost evidence. See
`packages/evaluation/voice_metrics.py` for the complete allowlist. Keep
label and grade collection under operator control. Never accept them from
a model, untrusted client or generated tool text. Digest matching establishes
pairing only. It is not authentication.

Use `python -m benchmarks.voice_lab.platform_report IF_ROOT` to emit aggregate
JSON from the two completed runs plus interruption evidence. It uses the
same evaluator as v2 case, category and variant summaries. Missing receipts
remain in task denominators, unmatched audio is rejected, unknown intent
is not inferred from a plausible response, and partial price coverage has
no mean price. The local report does not create platform runs or modify
the deployed service. See [the engineering report](REPORT.md).
