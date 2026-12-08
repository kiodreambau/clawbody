# Spec: kiohermes runtime release

## Problem Statement

The owner needs Reachy Mini as a usable interface to a working coding/desktop agent,
not another demo UI or a tool-free shadow chat. Existing work was local-folder-only,
used the wrong voice pipeline, lacked a published executable build, and relied on
unverified/stiff antenna gestures. The requested delivery includes GitHub publication,
a versioned executable runtime and macOS login startup. **The owner explicitly forbids
live audio tests in this delivery.**

## Solution

Deliver one independently installable runtime package and native macOS menu-bar host.
Use private local CLI/IPC for agents; attach to the actual Hermes gateway authority for
working sessions; provide opt-in OpenAI Realtime transport with no local ASR/TTS fallback.
Boot and reconnect are always microphone-off. Prefer a reliable software on/off button
and resident runtime over forcing antenna motors or claiming an unexposed hardware event.

## User Stories

1. As the owner, I can install a published wheel and inspect its version and checksums.
2. As the owner, I can start the desktop runtime at login without opening a toy web UI.
3. As the owner, I can enable/disable listening using a native menu and CLI.
4. As the owner, my microphone remains closed on startup, restart and missing credentials.
5. As the owner, I can bind an explicit existing native Hermes session, not a copied history.
6. As the owner, I can submit a task to that session and use its real tools and approvals.
7. As an authorized local agent, I can submit text through stdin and receive machine-readable results.
8. As the owner, I can request a new session and be asked to choose its working model.
9. As the owner, I retain the existing session and do not silently change a global model default.
10. As the owner, I can use a separate natural Realtime voice while choosing a different working model.
11. As the owner, new native working sessions do not silently retain the old conversational voice context.
12. As the owner, a queued task is not reported as completed until its correlated native result exists.
13. As the owner, connection loss does not blindly repeat terminal side effects.
14. As the owner, I do not have to push stiff antenna motors or disassemble the robot.
15. As the owner, robot loss closes active voice and returning power does not automatically grant recording permission.
16. As the owner, I receive honest distinction between a software build, live voice quality and physical-button verification.
17. As the owner, the existing Buzz Citizen identity is preserved for later authenticated integration.
18. As the owner, credentials, room images, audio and private conversation contents are not published to GitHub.

## Implementation Decisions

- Separate package, private Unix-domain control socket, restrictive local permissions, one runtime owner.
- Native gateway JSON-RPC is the session authority; tickets remain local and unlogged. Read live contracts.
- Native submission is queued with stable IDs. Do not select auxiliary voice-chat execution via voice_turn.
- Working model selection is session-scoped and explicit. No arbitrary shell execution from a transcript.
- OpenAI Realtime connects and validates configuration before strict Reachy audio acquisition. No local voice fallback.
- Realtime transport must fail closed on stop, cancellation, provider failure and device loss; buffers remain bounded.
- Native host declares its microphone purpose but installation does not approve/request microphone access.
- Optional headless SDK service binds loopback and uses no-media, no-wake/no-sleep-on-service-start/stop.
- No programmable physical button is assumed for Lite. Document that a power switch is not a verified microphone privacy switch.
- A dedicated working-session smoke task may write a non-sensitive marker file through the real terminal tool. It must not touch audio/cameras/motors or modify the owner's current conversation.
- This package ships atomically on one feature branch based on the verified integration ref, without moving the dirty original checkout.
- Verified integration base: kiyo/assistant-bridge at 0e441ac08737c9f7ed27d3196bd65d505ddc0486 in kiodreambau/clawbody.
- GitHub Issues are disabled; this local spec/checkpoint record is used rather than changing repository settings.
- Do not merge to a branch that triggers the existing upstream-owner Hugging Face force-sync workflow. No deployment to another owner's Space.

## Testing Decisions

Highest practical seams are executable CLI/private IPC, local WebSocket protocol fixtures,
installed wheel/native host startup and the actual native gateway. Fixtures may model
provider/device behavior but are not evidence of live provider or audio operation.

Acceptance checkpoints:

- [ ] Software/protocol suite passes with no actual device enumeration, microphone, playback or OpenAI connection.
- [ ] Native host compiles, installer has inert/no-key boot, package contains its source and proper purpose metadata.
- [ ] Actual native session metadata attachment works through the installed client.
- [ ] A dedicated non-audio native task creates a marker via a real terminal tool; marker is read back.
- [ ] New-session creation/model choice and retained binding are checked against the real owner where supported.
- [ ] Versioned wheel installed independently of the working source folder; CLI/status and restart tested while audio remains off.
- [ ] Login LaunchAgent/app target is read back, with no unsolicited recording/movement; a full OS reboot is not claimed unless performed.
- [ ] GitHub exact-head CI and fresh standards/spec reviews are clean, then merge to the stated integration branch and read back its result.
- [ ] Release artifacts and checksums uploaded and downloaded/verified from the exact published release.
- [ ] Remaining credential, Buzz membership, physical-button, audio-quality and precision limitations are explicitly disclosed.

The earlier small real head probe confirmed a response but failed its requested precision/return tolerance;
do not call that a passed precision gate or increase PID/force to hide it. Subsequent default startup must
not issue a head or antenna animation.

## Out of Scope

- Live audio tests, perceived latency/voice-quality acceptance and opening a microphone in this delivery.
- Supplying a missing OpenAI key or claiming a ChatGPT/Codex login is a Realtime API credential.
- Automatic Buzz pairing after an expired owner approval, identity duplication, admin escalation or public shell access.
- Forcing antennas, disassembly, unverified Raspberry-Pi GPIO mapping on Lite, or increasing motor gains.
- Changing unrelated dirty Kiyo code, other Hermes profiles, global model defaults or repo settings.
- Advertising a build/healthy endpoint as proof of all the above live integrations.

## Further Notes

The intended deployment is the currently connected Reachy Mini Lite on the owner's Mac mini.
This is not the separate business-app M1/Kio E2E/Browserbase target. The build remains a prerelease
while real Realtime audio and Buzz authorization remain deliberately/unavoidably unverified.

Local ticket graph: T1 native gateway client; T2 Realtime/audio protocol adapter; T3 CLI/runtime/native host;
T4 fresh two-axis review and integration fixes (depends on T1-T3); T5 exact-head CI/build/publication;
T6 versioned deployment and post-deploy non-audio verification (depends on T4-T5).
