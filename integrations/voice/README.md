# Optional cloud Touch Bar dictation

Voice is separate from the daemon and native Settings. It requires Python
3.11+, PipeWire `pw-cat`, `pactl`, coreutils `stdbuf`, `curl`, `wtype`, and
`notify-send` in the desktop session, plus a deliberately supplied **Groq** API
credential. The helper reads only the credential file explicitly configured for it.

**Privacy and interaction:** Mic requests capture; the bar shows receiver-confirmed
Starting, Recording (live waveform), Transcribing, Inserting, Ready or Error.
The microphone is never shown as recording just because a layer changed. Stop
uploads the recording to Groq's transcription endpoint using
`whisper-large-v3-turbo`, then attempts to type the returned text into the same
Hyprland window that was focused at Mic. Audio is Opus-compressed when ffmpeg is
available, otherwise sent as WAV. Start privately records the Hyprland instance
and stable window ID (or address plus process ID), never the title. Immediately
before automatic insertion, Stop/Retry verify that identity; changed or
unobservable focus retains the transcript with explicit Copy/Insert controls.
Explicit Insert deliberately targets the current focus. Outside Hyprland the
standalone integration keeps its current-focus insertion behavior. The guard
checks the window, not the individual input field, and a successful `wtype` exit
does not prove the application accepted the text.

Failed uploads retain audio; failed insertion retains both audio and transcript.
Recovery is private (directory mode 0700, files 0600) under
`$XDG_STATE_HOME/voice-dictate/pending` (normally `~/.local/state/voice-dictate/pending`).
Unfinished work survives service restart/logout and is never uploaded automatically
on startup. Starting a new recording requires resolving the saved one first.
Successful insertion removes its saved files. Copy retains them until Insert or
Discard. The successful typed confirmation lasts about 1.5 seconds, then the
Touch Bar returns to its default home controls. Errors and copied text with saved
work keep their recovery controls; a new recording cancels the completion timer.
**Cancel/Discard explicitly delete the pending recording/transcript.**
Cancel remains responsive during upload, terminates the in-flight process, and
prevents later insertion. Audio already sent to the provider cannot be recalled;
text already typed cannot be retracted. Normal service shutdown stops capture
and retains unfinished work for recovery.

If the recorder exits unexpectedly, regular status polls promptly change the bar
to No microphone and stop the stale waveform feed. Partial audio is retained for
an explicit Retry or Discard; detecting a dropout never uploads or deletes it.
Status reads remain responsive while Start/Stop/Cancel own capture cleanup, and
intentional Stop or service shutdown does not create a false dropout error.
The passive poll performs no audio flush/fsync: the exited child's raw bytes are
already readable. Retry performs deferred durability work in its background
operation; Stop/Cancel/shutdown use their existing serialized cleanup. Saved-work
gating prevents another capture from replacing that unresolved output handle.

The recovery strip offers Retry for audio, Copy/Insert for saved text, Discard,
and Home. Home keeps work running; pressing Mic reopens its current state.
Errors show a specific reason on the bar, alongside whether audio or text was
saved: Window changed, Upload failed, Couldn't type, No microphone, Credentials
unavailable, Timeout, and distinct provider/authentication/rate-limit failures.
Recovery buttons stay available. Errors also reach the desktop notification and user-service journal. Auth headers
and request scratch files remain temporary and private. Groq receives the uploaded
audio; local deletion does not determine provider retention or account policy.

## Independent credential setup (deliberate opt-in)

For a new integration, create a dedicated file as the desktop user. Existing
installations can keep an explicitly selected file with the section option below. Never put a key into Git, command arguments,
chat, logs or test fixtures. The following creates an empty template, refuses to
clobber an existing file and does not request a key:

```sh
install -d -m700 "$HOME/.config/dfr-deck"
(umask 077; set -C; printf '[groq]\napi_key = ""\n' > "$HOME/.config/dfr-deck/voice.toml")
```

Edit that file privately with your own Groq key. The expected schema is:

```toml
[groq]
api_key = "" # enter your own key privately; an empty template cannot record/upload
```

The file must be a regular, non-symlink file owned by the desktop user, readable
only by that user (normally mode 0600). Missing/malformed files, blank/invalid
keys or insecure file permissions fail with a generic error **before recording**
and before upload. A locally valid key can still be rejected by the provider;
that failure occurs at Stop and does not type text. No local key validation makes
a provider call. The helper takes **only an explicit `--credential-file PATH`**;
it has no credential default. The optional unit explicitly passes
`%h/.config/dfr-deck/voice.toml`; an XDG override for the Settings draft does not
change this separately chosen voice path. To choose another standalone file,
change that user unit's explicit argument. The credential stays out of command
arguments and travels to curl through a temporary mode-0600 header file.

## Install after opting in

First use the [complete daemon/Settings installation guide](../../INSTALL.md).
Preserve previous helper/unit/client/drop-in files before an upgrade. From the
repository root, as the desktop user:

```sh
install -Dm755 integrations/voice/voice-dictate "$HOME/.local/bin/voice-dictate"
install -Dm644 integrations/voice/voice-dictate.service "$HOME/.config/systemd/user/voice-dictate.service"
sudo install -Dm755 integrations/voice/voice-dictate-user /usr/local/bin/voice-dictate-user
sudo install -Dm644 integrations/voice/voice.conf /etc/systemd/system/tiny-dfr.service.d/voice.conf
systemctl --user daemon-reload
systemctl --user enable --now voice-dictate.service
sudo systemctl daemon-reload
```

The consumer `multibar.toml` has **no Mic/Stop/Cancel or recording layer**.
After this deliberate optional setup and privacy review, back up the installed
overlay, validate `share/tiny-dfr-deck/multibar-voice.toml` (under the install prefix) with `tiny-dfr-deck check`,
and have an administrator select that profile using the Apply procedure in
[INSTALL.md](../../INSTALL.md), preserving custom settings. Its Mic/Stop/Cancel
actions select this client; Settings remains in More. Merely installing the
profile asset does not select it or start recording. Restart only
`tiny-dfr.service` if needed after installing a drop-in. Voice is unnecessary
for the deck, Settings, Pet or themes. The user manager must already contain the
current `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`.

The client and daemon level reader follow the seat's active desktop user
(override with `TINY_DFR_DESKTOP_UID`, see INSTALL.md); receivers derive their
own UID. The daemon runs as its `tiny-dfr` account and cannot access the
user's home or runtime sockets. This integration keeps the
existing `ProtectHome`, `PrivateTmp`, `NoNewPrivileges` and AF_UNIX/AF_NETLINK
restrictions. It uses no privileged launcher or environment import into the daemon.

The receiver's Linux abstract AF_UNIX socket `dfr-voice-<desktop UID>` accepts
the fixed actions `start`, `stop`, `cancel`, `retry`, `insert`, `copy`,
`discard`, `status`, `show`, and the daemon-only wire queries `state`/`state-v2`. It authenticates `SO_PEERCRED` against its own
UID and the daemon's `tiny-dfr` account (`nobody` on installs without it). The client verifies the receiver UID. Other processes with either
allowed UID can invoke the control/state actions; `show` exposes saved transcript
text only to the desktop user's UID. Requests supply no shell commands. Operation requests acknowledge acceptance;
completion is reported through receiver state. Status/Cancel do not wait on an
upload. Legacy `state` still returns the three fields `<state> <audio> <text>`.
The new daemon asks for `state-v2`, which adds one fixed reason code; its parser
also accepts legacy three-field replies. Error codes are a closed allowlist,
never raw provider messages, transcript text, credential content or paths.
Unknown codes map to a generic Voice error label. Local credential configuration,
provider authentication, HTTP rejection/rate limit/server failure, transport
failure, timeout, unavailable microphone, insertion, clipboard and storage errors
are classified separately; non-error states carry `none`. A second authenticated socket,
`dfr-voice-level-<desktop UID>`, serves only `get` with `ok <0-100>` or `idle`.
It passively tails existing capture bytes for the recording waveform, forgets the
path at capture completion and reports silence if growth stalls for two seconds.
It neither starts capture nor reads credentials.

Microphone selection resolves `pactl get-default-source` by name in
`pactl list sources short` and rejects speaker monitors/unavailable sources.
If necessary set `Environment=VOICE_DICTATE_SOURCE=<name>` in this user unit.
Start requires capture bytes within three seconds; this proves neither audible
speech nor transcription quality.

## Safe verification and separate live qualification

These executable adapters/socket tests use **dummy credentials, synthetic audio
and fake external tools**. They never access real keys, microphones, cloud services,
focused windows or production sockets:

```sh
python3 -B -m unittest discover -s integrations/voice -p 'test_*.py' -v
```

Missing/invalid credential tests assert that no capture/upload/insertion occurs;
Cancel tests assert no request or typing; request/HTTP/JSON/insertion failures
are exercised through mocks. A same-user test does not qualify the deployed
daemon account's namespace, hardware, compositor or provider.

Live voice acceptance is a separate deliberate operator action after credential
setup and disclosure review, never part of installation/offline tests. Focus a
disposable field, use Mic then Stop, and confirm where returned text lands.
Repeat Mic then Cancel: no upload or insertion should occur. If isolating provider
transcription using a synthetic WAV is separately wanted, the explicit CLI is:

```sh
"$HOME/.local/bin/voice-dictate" transcribe-file /path/to/synthetic.wav \
    --credential-file "$HOME/.config/dfr-deck/voice.toml"
```

That command **uploads to Groq and prints the transcript**, without insertion;
do not treat it as an offline test. Mic during transcription reopens the live
status strip; a CLI Start during pending work reports busy rather than queueing
another recording. Inspect only this service's relevant errors;
never print credential files.

## Recovery from the terminal

These commands contact the existing desktop receiver; `status` and `show` never
start capture or upload audio:

```sh
voice-dictate-user status   # lifecycle, recovery flags, private storage path
voice-dictate-user show     # print saved transcript only when explicitly requested
voice-dictate-user retry    # upload saved audio, then attempt insertion
voice-dictate-user copy     # copy saved transcript through wl-copy; retain it
voice-dictate-user insert   # type saved transcript; no second upload
voice-dictate-user discard  # explicitly remove saved audio/transcript
```

If insertion failed partway, inspect the destination before Insert to avoid
repeating text; Copy allows a manual paste. Recovery retains only one unresolved
recording at a time. It does not retain a successful insertion history.

An existing explicitly chosen mode-0600 credential file may use `--credential-section stt`
with `--credential-file PATH`; the default remains `[groq]`. The helper never
searches for credentials in another application. This opt-in section selector
allows an established installation to preserve its selected file without copying
or displaying the secret.

## Rollback / uninstall

Stop/disable only `voice-dictate.service`. Restore the prior helper, client, user
unit and voice-specific drop-in, or remove only files newly added by this setup;
reload the respective managers and restart only the daemon if its drop-in changed.
Preserve other drop-ins and deck customizations. The standalone credential file
is user-owned and separate: retain it privately or deliberately delete/revoke it
through your provider account; do not migrate it elsewhere. Keep secrets, audio,
transcripts and personal backups outside source control.
