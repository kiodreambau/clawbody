# kiohermes runtime

A small local control plane for Reachy Mini, with a real CLI, native Hermes session attachment,
an optional OpenAI Realtime speech connection, and a macOS menu-bar app / login startup.

**Boot is silent and microphone-off. Antenna gestures are not required. There is no local
Whisper, macOS `say`, or other speech-model fallback in this package.** The original
ClawBody/Kiyo programs elsewhere in this repository remain separate compatibility code.

## What the program does

- Exposes a private Unix socket, mode `0600`, under `~/.local/state/kiohermes/control.sock`.
- Attaches to the actual Hermes gateway and an explicitly selected native session, rather
  than creating a tool-free shadow chat through Chat Completions.
- Provides session discovery, binding, configured model options, new-session creation and
  queued or completion-waiting task submissions. Native tool approvals remain in force.
- Uses OpenAI Realtime only after an explicit **on** command. Missing credentials fail closed.
- Installs a native **kiohermes** menu-bar app with **Zuhören einschalten / ausschalten**.
- Can install a separate headless SDK daemon, with camera/audio disabled, no wake/sleep
  animation on service start/stop, and no dataset preloads or update polling.
- Starts in the off state after every process restart. A saved session binding is not a
  saved recording permission.

## Build and install

Python 3.12 and `uv` are used for the pinned macOS arm64 build. Apple command-line tools
(`swiftc`, `codesign`) are required to build the native menu-bar host.

```sh
cd integrations/reachy-app
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python build wheel setuptools
.venv/bin/python -I -m build --wheel --sdist
```

For the shipped macOS arm64 / Python 3.12 lock:

```sh
VERSION=0.2.0rc1
ROOT="$HOME/.local/share/kiohermes/versions/$VERSION"
uv venv --python 3.12 "$ROOT/venv"
uv pip install --python "$ROOT/venv/bin/python" --require-hashes \
  -r requirements-macos-arm64-py312.lock
uv pip install --python "$ROOT/venv/bin/python" --no-deps \
  dist/kiohermes-0.2.0rc1-py3-none-any.whl
"$ROOT/venv/bin/kiohermes" version
"$ROOT/venv/bin/kiohermes" install-autostart --activate
```

The installer creates `~/Applications/kiohermes.app` and a user LaunchAgent. It does not
open an audio device or test a microphone. Use `--replace` when deliberately updating an
existing installation; configuration/plist backups are retained. The interpreter path is
versioned so source-folder edits do not silently change the deployed runtime.
The packaged `src/kiohermes/assets/KioHermesDesktop.swift` is the canonical native source;
CI compiles that same source rather than a separate copy. The standalone archives include
this repository's Apache 2.0 `LICENSE`.

If macOS or supervision rejects `launchctl` activation, the CLI exits nonzero with
`activated: false`: installation files may exist, but activation is unconfirmed. Have the
owner run the documented installer from an external local shell. Do not retry through
alternate verbs, wrappers or detached execution to bypass a supervision restriction.

For GUI-independent hardware startup, first deliberately stop the previous robot manager,
then pass the **actual installed SDK interpreter** and **actual USB serial path**:

```sh
kiohermes install-autostart --replace --activate \
  --robot-python '/exact/path/to/SDK/.venv/bin/python3' \
  --serial '/dev/cu.usbmodemEXACT'
```

Do not guess these paths. The installer refuses to take over an occupied SDK port from
another manager. Never run two daemons against the same robot. Existing apps/SDK environments
are not reset, downgraded or automatically removed.

## Fast CLI for humans and agents

```sh
kiohermes status
kiohermes devices
kiohermes session list
kiohermes session bind '<explicit native Hermes session ID>'
kiohermes session current
kiohermes session models
kiohermes session new                  # returns choose_model, does not guess a model
kiohermes session new --provider '<configured-provider>' --model '<configured-model>'
kiohermes submit --stdin --wait        # task text via stdin, not process arguments
kiohermes off                          # closes voice; keeps the program ready
```

`submit` queues by default and returns a receipt; a receipt is **not** task completion.
`--wait` waits for the real native agent result. Stable `--submission-id` values help recover
an ambiguous connection failure without executing a task twice. Do not select a different
“latest” session on every request.

Creating a native session closes the existing Realtime connection and its pending callbacks,
including when requested by a voice tool. Voice stays **off**; the next explicit `on` creates
an empty provider context without replaying the old conversation or sending a startup response.
The created native session remains selected even if voice cleanup reports a failure.
`session bind` and `session current` read the selected provider/model from native `model.options`
without starting an inference or changing the owner's global model.

A small explicit head test is available, with no antenna command and a measured return:

```sh
kiohermes head nudge --yaw-degrees 3
```

This never enables disabled motors implicitly. The allowed request is at most five degrees.
Read the measured outbound and return errors; trajectory completion is not a guarantee of
sub-degree mechanical accuracy. Do not increase force or push stiff antennas to make a test pass.

## Voice activation and credentials

Only when a user is ready and has deliberately authorized audio:

```sh
kiohermes on
kiohermes off
```

`on` requires a bound native session and a valid OpenAI API credential. ChatGPT/Codex login
is not an OpenAI Realtime API key. The current default voice model is `gpt-realtime-2.1`;
provider availability and natural voice quality are separate from a successful software build.
The OpenAI API is separately billed and receives audio while the connection is on.

Credential sources, never included in status or logs:

1. `OPENAI_REALTIME_API_KEY` or `OPENAI_API_KEY` in the runtime environment.
2. An owned, regular, **0600** file `~/.config/kiohermes/secrets.env` with one of those names.
3. A macOS generic-password Keychain item whose service name is `local.kiohermes.openai`.

Enter secrets locally in a secure interface, not in chat or shell arguments. LaunchAgents
contain no API key. The desktop app declares the microphone purpose for macOS; the installer
does not approve permission on the user's behalf.

## Buttons and power behavior

The detected robot is a **Lite**. Its currently installed SDK does not expose a programmable
physical-button event equivalent to the Wireless unit's GPIO shutdown button. Do not copy a
Raspberry-Pi GPIO script onto the Mac, promise a hardware-button mapping that was not verified,
or disassemble the robot for this software installation.

The reliable control is the native menu-bar switch / CLI `on` and `off`. With the login
runtime resident, the program remains ready when the robot is powered on or reconnected.
Robot unavailability stops active voice. **A particular physical power switch is not claimed
as a verified microphone privacy switch**: whether it also disconnects USB audio must be checked
separately. Power return does not grant recording permission or trigger an unsolicited animation.

## Configuration and sessions

Optional settings live in `~/.config/kiohermes/config.json`, not in a credential file:

```json
{
  "hermes_command": "hermes",
  "daemon_url": "http://127.0.0.1:8000",
  "realtime_model": "gpt-realtime-2.1",
  "realtime_voice": "marin",
  "device_name": "Reachy Mini Audio",
  "manage_robot": false
}
```

Only plain loopback robot HTTP endpoints are allowed. The working agent model is selected per
native Hermes session; it is separate from the Realtime voice. Native submissions deliberately
omit `voice_turn:true`, which would switch execution to an auxiliary voice-chat model.

Read-only native gateway attachment to the current Desktop session has been exercised during
integration. Actual native task execution, model changes and full Realtime voice behavior must
be reported according to the accompanying release verification, not inferred from that attachment.

## SDK and Buzz

The optional existing Reachy SDK entry remains named **`kiohermes`**, requests `no_media` and
serves no toy web interface. When the login runtime already owns the socket, the SDK view
observes it instead of launching a duplicate. Stop of that view does not stop the independent
login runtime. When launching its own child, the adapter prefers `runtime_python` from
`~/.config/kiohermes/desktop.json`; it does not assume the SDK's apps environment carries
this package's current Python/aiohttp dependencies.

The existing Buzz Citizen **`kiohermes`** must be retained. This package does not create a new
identity, escalate channel roles, or impersonate the owner. An authorized Buzz harness can use
the same CLI to submit to the same explicitly bound session. Native Buzz authentication,
channel membership and an end-to-end remote message are separate acceptance gates. A timed-out
pairing is not a working Buzz connection.

## Verification without audio

The control-plane tests use fake providers/local protocol fixtures and never open audio hardware:

```sh
python -m unittest discover -s tests -v
```

Real microphone, playback and Realtime provider tests are **not run by startup or installation**.
The native Swift host can be compiled and the CLI/control socket/restart can be exercised without
microphone permission, audio samples or a provider API key.

No release claim should collapse those distinct gates into “everything works.”
