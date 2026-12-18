# Touch Bar music visualizer feed

`dfr-viz` runs in the desktop user's session and feeds the Touch Bar's
opt-in media visualizer: live peak levels of the sound actually playing on
the default output. It follows the installed voice integration's shape -
same session, same abstract AF_UNIX boundary, different source - without
connecting to its socket or modifying its files.

**Install and enable this receiver before expecting the visualizer to
work.** A missing receiver is the number-one silent failure - which is
exactly why it no longer shows as silence: since the dead-feed indicator,
an enabled view paints an unmissable red `No feed` marker instead of the
calm dim baseline a quiet healthy feed rests on, and, since v2, the daemon
logs one line per enable (`visualizer receiver unavailable; install and
enable integrations/viz/dfr-viz`) - check `journalctl -u tiny-dfr` if the
marker stays up.

## What it captures

The receiver resolves the session's default output sink through the
installed Omarchy sink resolver (`omarchy-audio-output-sink`, falling back
to `pactl get-default-sink`), then records that sink's *monitor* source
with `pw-cat` at 16 kHz mono s16 into a pipe the receiver drains. Each
drained chunk folds into a 0-100 peak (gain 96, tuned for mastered music:
typical peaks read 50-100 and a quiet passage 10-30, keeping the wave's
dynamics visible).

While enabled and consumed, the helper rechecks the output at most once
per second. Switching speakers/headphones reconnects the monitor automatically;
an unchanged sink keeps its existing capture. Each resolver command has a
250 ms timeout, and route lookup never blocks the 20 Hz level requests.
`DFR_VIZ_SINK` explicitly pins the capture instead, so changing the default
output does not move a pinned visualizer. A dead capture reconnects while
the view remains consumed; an unresolved output clears old samples and
retries on the next route check.

## Protocol

The daemon dials the abstract socket `dfr-viz-<uid>` with one-shot
requests, verifying the receiver's kernel peer UID (the receiver accepts
only its own UID and the daemon's `tiny-dfr` account (`nobody` on installs without it)):

- `on` - start the monitor capture (reply `ok`, or `error` when no sink
  can be resolved or the capture cannot run)
- `off` - stop the capture, idempotent (reply `ok`)
- `get` - latest level (reply `ok <0-100>` while capturing, `idle` when
  not, `error` for malformed requests)

Requests are a finite set; callers cannot supply sink names, commands, or
paths.

## Lifecycle and resource care

The capture stream exists only while something consumes it:

- The daemon arms its poller only while the full-bar visualizer view is
  displayed (entered by tapping the media bar's Viz button). Arming sends
  `on`; the view's Off button, any navigation away from the view, a
  configuration reload, or daemon shutdown disarms it, which sends `off`.
  An arm that cannot reach the receiver logs one journal line from the
  daemon - the missing-helper case is diagnosable, not silent.
- If the daemon vanishes without sending `off`, an idle watchdog stops
  the capture after five seconds without a request
  (`DFR_VIZ_IDLE_TIMEOUT` seconds, minimum one, for tests).
- A capture that stalls or dies reports silence (`0`) or `idle` rather
  than a stale level; the pipe is drained and closed on every stop.
- Off and consumer loss invalidate in-flight route lookups before they
  can spawn a replacement. Capture replacement and cleanup serialize;
  late samples from the previous monitor never reach the new feed.

The `pw-cat` monitor stream moves ~32 kB/s through an in-memory pipe (no
disk writes). The daemon side polls `get` at 20 Hz only while enabled,
matching the recording waveform's feed. While the visualizer is off -
the default - no sockets are dialed, no stream exists, and the ready
receiver performs no output queries. Route checks run at most once per
second while consumed, independently of the frame/level cadence.

## Deployment

Deploy the checked `dfr-viz` to the desktop user's `~/.local/bin/dfr-viz`
as 0755 and `dfr-viz.service` to their user systemd directory as 0644
(`After=`/`PartOf=` `graphical-session.target` and `pipewire.service`,
`NoNewPrivileges=yes`, PATH including the Omarchy bin directory). Enable
the user service with the scoped deployment, then add the media bar's
`Visualizer = true` button (see `share/tiny-dfr/multibar.toml`). No voice
client, receiver, helper, or unit replacement is required, and the Touch
Bar system unit, `tiny-dfr` execution, and AF_UNIX policy are unchanged.
These are deployment instructions, not authorization to install during
review.

## Tests

Run `python3 -B -m unittest discover -s integrations/viz -p test_viz.py`
for synthetic capture, output switching/pinning, bounded routing checks,
recovery, stale-reader isolation, concurrent On/Off, protocol, and watchdog
checks. The tests fake
`pw-cat`, `pactl`, and the sink resolver through a fixture PATH; no test
connects to the production socket, starts a real capture, or changes live
audio state. Rust-side lifecycle tests live in `src/waveform.rs`.
