# Read-only VPN feedback

The optional `dfr-vpn` user helper reports the state of the laptop's `wg0`
interface and `wg-full-tunnel-toggle.service`. It reads kernel interface,
route and policy-rule metadata. It never reads WireGuard keys/configuration,
starts services, changes routes, or checks a remote website.

The existing button command `systemctl start --no-block wg-full-tunnel-toggle.service`
opts that button into live labels: Checking, Full VPN, Cluster only, Switching,
VPN off, VPN unknown, Switch failed, or VPN unavailable. A pending press blocks repeat toggles until
the result is observed; unacknowledged requests eventually show failure. The
existing narrowly scoped root-service authorization remains the only write path.
If the service is still actively switching after 30 seconds, the label changes
to Taking long while duplicate presses remain blocked until the job finishes.

Full VPN requires an active IPv4 default-route candidate through wg0 with a
matching routing policy **and** a local kernel lookup selecting wg0 for
`203.0.113.1`. This TEST-NET address is used only by `ip route get`; no packet,
DNS lookup or remote connection is sent. The lookup catches defaults bypassed
by an earlier routing rule or default-route suppression. It does not promise
Internet reachability, every possible policy-routed destination, or IPv6 tunneling. Cluster
only requires the three configured cluster routes. Unknown/failed observations
never display an old working mode as current.

Install `dfr-vpn` under `~/.local/bin`, its service under `~/.config/systemd/user`,
then enable the user service. It needs `iproute2` and systemd. The authenticated
abstract Unix socket `dfr-vpn-<uid>` accepts only the fixed read-only queries
`get` and `refresh`, with no arguments; no toggle request exists. `refresh`
invalidates the previous cache and in-flight observation and returns `checking`.
The renderer sends it at the start of every polling epoch, including a quick
reopen of More, and blocks the toggle until a fresh usable observation arrives.
Old queued/in-flight client replies are discarded when the epoch changes.
Install the updated helper before the updated daemon; a helper without the
refresh acknowledgment fails closed and leaves the toggle unavailable.

Probes run at most once per second while the Touch Bar polls, then sleep when
the button leaves view. Repeated refreshes cannot increase that rate. New demand
after three seconds idle also invalidates the cache and earlier probes. Pending
switches keep polling through navigation and configuration reload without
resetting their duplicate-press gate. Each command has a one-second timeout; cached reads
stay responsive during probes and observations older than six seconds report
unavailable. No VPN transition is performed by the test suite.
