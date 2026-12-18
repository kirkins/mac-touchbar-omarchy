//! Optional live labels for the laptop's existing VPN toggle command.
use crate::{appearance::ButtonAccent, desktop::Endpoint};
use std::{
    io::{self, Read, Write},
    net::Shutdown,
    os::{
        fd::AsRawFd,
        unix::net::{SocketAddr, UnixStream},
    },
    sync::{
        mpsc::{self, Receiver},
        Arc, Condvar, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

pub const TOGGLE_COMMAND: &str = "systemctl start --no-block wg-full-tunnel-toggle.service";
const ACK_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum State {
    Full,
    Cluster,
    Off,
    Switching,
    Error,
    #[default]
    Checking,
    Unknown,
    Unavailable,
}
impl State {
    fn parse(text: &str) -> Option<Self> {
        Some(match text.trim() {
            "full" => Self::Full,
            "cluster" => Self::Cluster,
            "off" => Self::Off,
            "switching" => Self::Switching,
            "error" => Self::Error,
            "checking" => Self::Checking,
            "unknown" => Self::Unknown,
            "unavailable" => Self::Unavailable,
            _ => return None,
        })
    }
    fn mode(self) -> bool {
        matches!(self, Self::Full | Self::Cluster)
    }
}

struct Pending {
    from: State,
    deadline: Instant,
    observed_job: bool,
    overdue: bool,
}
#[derive(Default)]
pub struct Presentation {
    state: State,
    pending: Option<Pending>,
    failed: bool,
}
impl Presentation {
    /// Local feedback acknowledges the press, never claims that routing changed.
    pub fn request(&mut self, now: Instant) -> bool {
        if self.pending.is_some()
            || matches!(
                self.state,
                State::Switching | State::Checking | State::Unknown | State::Unavailable
            )
        {
            return false;
        }
        self.pending = Some(Pending {
            from: self.state,
            deadline: now + ACK_TIMEOUT,
            observed_job: false,
            overdue: false,
        });
        self.failed = false;
        true
    }
    pub fn pending(&self) -> bool {
        self.pending.is_some()
    }
    pub fn begin_checking(&mut self) {
        if self.pending.is_none() {
            self.state = State::Checking;
            self.failed = false;
        }
    }
    pub fn update(&mut self, observation: Option<State>, now: Instant) {
        if let Some(state) = observation {
            if self.failed && state.mode() && state != self.state {
                self.failed = false;
            }
            self.state = state;
            if let Some(pending) = self.pending.as_mut() {
                if state == State::Switching {
                    pending.observed_job = true;
                } else if state == State::Error
                    && (pending.from != State::Error || pending.observed_job)
                {
                    self.pending = None;
                    self.failed = true;
                } else if state.mode() && (state != pending.from || pending.observed_job) {
                    self.failed = state == pending.from;
                    self.pending = None;
                }
            }
        }
        if let Some(pending) = self.pending.as_mut() {
            if now >= pending.deadline {
                if self.state == State::Switching {
                    pending.overdue = true;
                } else {
                    self.pending = None;
                    self.failed = true;
                }
            }
        }
    }
    pub fn paint(&self) -> (&'static str, ButtonAccent) {
        if let Some(pending) = self.pending.as_ref() {
            return (
                if pending.overdue {
                    "Taking long…"
                } else {
                    "Switching…"
                },
                ButtonAccent::Amber,
            );
        }
        if self.failed {
            return ("Switch failed", ButtonAccent::Red);
        }
        match self.state {
            State::Full => ("Full VPN", ButtonAccent::Green),
            State::Cluster => ("Cluster only", ButtonAccent::Cyan),
            State::Off => ("VPN off", ButtonAccent::Neutral),
            State::Switching => ("Switching…", ButtonAccent::Amber),
            State::Error => ("Switch failed", ButtonAccent::Red),
            State::Checking => ("Checking…", ButtonAccent::Neutral),
            State::Unknown => ("VPN unknown", ButtonAccent::Neutral),
            State::Unavailable => ("VPN unavailable", ButtonAccent::Red),
        }
    }
}

#[derive(Default)]
struct Arm {
    enabled: bool,
    stopped: bool,
    epoch: u64,
    generation: u64,
}
pub struct Client {
    control: Arc<(Mutex<Arm>, Condvar)>,
    states: Receiver<(u64, State)>,
    pub wake: UnixStream,
}
impl Client {
    pub fn new() -> Self {
        Self::connect(Endpoint::Desktop("dfr-vpn"))
    }
    fn connect(endpoint: Endpoint) -> Self {
        let control = Arc::new((Mutex::new(Arm::default()), Condvar::new()));
        let worker_control = Arc::clone(&control);
        let (send, states) = mpsc::channel();
        let (wake, mut notify) = UnixStream::pair().unwrap();
        wake.set_nonblocking(true).unwrap();
        notify.set_nonblocking(true).unwrap();
        thread::spawn(move || {
            let mut refreshed_generation = None;
            loop {
                let (lock, signal) = &*worker_control;
                let mut arm = lock.lock().unwrap();
                while !arm.enabled && !arm.stopped {
                    arm = signal.wait(arm).unwrap();
                }
                if arm.stopped {
                    return;
                }
                let generation = arm.generation;
                let refresh = refreshed_generation != Some(generation);
                drop(arm);
                let (address, uid) = endpoint.resolve();
                let state = query(&address, uid, refresh).unwrap_or(State::Unavailable);
                let arm = lock.lock().unwrap();
                if arm.stopped {
                    return;
                }
                if arm.enabled && arm.generation == generation {
                    if refresh && state == State::Checking {
                        refreshed_generation = Some(generation);
                    }
                    if send.send((generation, state)).is_err() {
                        return;
                    }
                    let _ = notify.write(&[1]);
                }
                if arm.enabled && arm.generation == generation {
                    drop(signal.wait_timeout(arm, Duration::from_secs(1)).unwrap());
                }
            }
        });
        Self {
            control,
            states,
            wake,
        }
    }
    pub fn set_enabled(&self, enabled: bool, epoch: u64) {
        let (lock, signal) = &*self.control;
        let mut arm = lock.lock().unwrap();
        if arm.enabled != enabled || arm.epoch != epoch {
            arm.enabled = enabled;
            arm.epoch = epoch;
            arm.generation = arm.generation.wrapping_add(1);
            signal.notify_all();
        }
    }
    pub fn update(&mut self) -> Option<State> {
        while matches!(self.wake.read(&mut [0;64]), Ok(n) if n>0) {}
        let arm = self.control.0.lock().unwrap();
        self.states
            .try_iter()
            .filter(|(generation, _)| arm.enabled && *generation == arm.generation)
            .map(|(_, state)| state)
            .last()
    }
}
impl Drop for Client {
    fn drop(&mut self) {
        let (lock, signal) = &*self.control;
        lock.lock().unwrap().stopped = true;
        signal.notify_all();
    }
}

#[cfg(test)]
fn fetch(address: &SocketAddr, uid: u32) -> io::Result<State> {
    query(address, uid, false)
}

fn query(address: &SocketAddr, uid: u32, refresh: bool) -> io::Result<State> {
    let mut connection = UnixStream::connect_addr(address)?;
    connection.set_read_timeout(Some(Duration::from_millis(500)))?;
    connection.set_write_timeout(Some(Duration::from_millis(500)))?;
    let mut credentials: libc::ucred = unsafe { std::mem::zeroed() };
    let mut size = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            connection.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut credentials as *mut _ as *mut libc::c_void,
            &mut size,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    if credentials.uid != uid {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "Unexpected VPN receiver UID",
        ));
    }
    connection.write_all(if refresh { b"refresh" } else { b"get" })?;
    connection.shutdown(Shutdown::Write)?;
    let mut reply = String::new();
    connection.take(33).read_to_string(&mut reply)?;
    if reply.len() > 32 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Oversized VPN reply",
        ));
    }
    let state = State::parse(&reply)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid VPN reply"))?;
    if refresh && state != State::Checking {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "VPN refresh was not acknowledged",
        ));
    }
    Ok(state)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn listener() -> (SocketAddr, std::os::unix::net::UnixListener) {
        use std::os::{linux::net::SocketAddrExt, unix::net::UnixListener};
        let address = SocketAddr::from_abstract_name(
            format!(
                "dfr-vpn-fresh-{}-{}",
                std::process::id(),
                rand::random::<u64>()
            )
            .as_bytes(),
        )
        .unwrap();
        let listener = UnixListener::bind_addr(&address).unwrap();
        (address, listener)
    }

    #[test]
    fn refreshing_is_blocked_and_does_not_reset_pending_feedback() {
        let now = Instant::now();
        let mut ui = Presentation::default();
        assert_eq!(ui.paint().0, "Checking…");
        assert!(!ui.request(now));
        ui.update(Some(State::Full), now);
        assert!(ui.request(now));
        ui.begin_checking();
        assert_eq!(ui.paint().0, "Switching…");
        assert!(!ui.request(now));
        ui.update(Some(State::Cluster), now);
        ui.begin_checking();
        assert_eq!(ui.paint().0, "Checking…");
        assert!(!ui.request(now));
    }

    #[test]
    fn queued_observations_from_a_previous_enable_epoch_are_discarded() {
        let control = Arc::new((Mutex::new(Arm::default()), Condvar::new()));
        let (send, states) = mpsc::channel();
        let (wake, _notify) = UnixStream::pair().unwrap();
        wake.set_nonblocking(true).unwrap();
        let mut client = Client {
            control,
            states,
            wake,
        };
        client.set_enabled(true, 1);
        send.send((1, State::Full)).unwrap();
        client.set_enabled(false, 1);
        client.set_enabled(true, 2);
        assert_eq!(client.update(), None);
        send.send((3, State::Checking)).unwrap();
        send.send((1, State::Full)).unwrap();
        assert_eq!(client.update(), Some(State::Checking));
        client.set_enabled(false, 2);
        send.send((3, State::Cluster)).unwrap();
        assert_eq!(client.update(), None);
    }

    #[test]
    fn refresh_requires_explicit_acknowledgment_from_a_compatible_helper() {
        let (address, listener) = listener();
        let worker = thread::spawn(move || {
            for reply in ["full", "checking"] {
                let (mut connection, _) = listener.accept().unwrap();
                let mut request = String::new();
                connection.read_to_string(&mut request).unwrap();
                assert_eq!(request, "refresh");
                connection.write_all(reply.as_bytes()).unwrap();
            }
        });
        let uid = unsafe { libc::getuid() };
        assert_eq!(
            query(&address, uid, true).unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
        assert_eq!(query(&address, uid, true).unwrap(), State::Checking);
        worker.join().unwrap();
    }

    #[test]
    fn in_flight_old_fetch_cannot_publish_after_disable_and_reenable() {
        let (address, listener) = listener();
        let (events, observed) = mpsc::channel();
        let (release, released) = mpsc::channel();
        let server = thread::spawn(move || {
            for (step, expected, reply) in [
                (0, "refresh", "checking"),
                (1, "get", "full"),
                (2, "refresh", "checking"),
                (3, "get", "cluster"),
            ] {
                let (mut connection, _) = listener.accept().unwrap();
                let mut request = String::new();
                connection.read_to_string(&mut request).unwrap();
                assert_eq!(request, expected);
                if step == 1 {
                    events.send(step).unwrap();
                    released.recv_timeout(Duration::from_secs(2)).unwrap();
                }
                connection.write_all(reply.as_bytes()).unwrap();
            }
        });
        let mut client = Client::connect(Endpoint::Fixed(address, unsafe { libc::getuid() }));
        let receive = |client: &mut Client| {
            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                if let Some(state) = client.update() {
                    break state;
                }
                assert!(Instant::now() < deadline, "VPN worker did not reply");
                thread::sleep(Duration::from_millis(2));
            }
        };
        client.set_enabled(true, 1);
        assert_eq!(receive(&mut client), State::Checking);
        client.control.1.notify_all();
        assert_eq!(observed.recv_timeout(Duration::from_secs(2)).unwrap(), 1);
        client.set_enabled(false, 1);
        client.set_enabled(true, 2);
        release.send(()).unwrap();
        assert_eq!(receive(&mut client), State::Checking); // Never the old Full.
        client.control.1.notify_all();
        assert_eq!(receive(&mut client), State::Cluster);
        client.set_enabled(false, 2);
        server.join().unwrap();
    }
    #[test]
    fn switching_requires_observed_result_and_blocks_repeat_presses() {
        let now = Instant::now();
        let mut ui = Presentation::default();
        ui.update(Some(State::Full), now);
        assert!(ui.request(now));
        assert!(!ui.request(now));
        ui.update(Some(State::Full), now + Duration::from_secs(1));
        assert!(ui.pending());
        ui.update(Some(State::Switching), now + Duration::from_secs(2));
        ui.update(Some(State::Cluster), now + Duration::from_secs(3));
        assert_eq!(ui.paint().0, "Cluster only");
        assert!(!ui.pending());
    }
    #[test]
    fn failed_or_unacknowledged_changes_do_not_claim_success() {
        let now = Instant::now();
        let mut ui = Presentation::default();
        ui.update(Some(State::Cluster), now);
        ui.request(now);
        ui.update(Some(State::Cluster), now + ACK_TIMEOUT);
        assert_eq!(ui.paint().0, "Switch failed");
        ui.update(Some(State::Cluster), now + ACK_TIMEOUT);
        assert_eq!(ui.paint().0, "Switch failed");
        assert!(ui.request(now + ACK_TIMEOUT));
        ui.update(Some(State::Error), now + ACK_TIMEOUT);
        assert_eq!(ui.paint().0, "Switch failed");
        ui.request(now + ACK_TIMEOUT);
        ui.update(Some(State::Switching), now + ACK_TIMEOUT);
        ui.update(
            Some(State::Cluster),
            now + ACK_TIMEOUT + Duration::from_secs(1),
        );
        assert_eq!(ui.paint().0, "Cluster only");
    }
    #[test]
    fn slow_running_job_gets_feedback_without_allowing_duplicate_toggles() {
        let now = Instant::now();
        let mut ui = Presentation::default();
        ui.update(Some(State::Full), now);
        assert!(ui.request(now));
        for elapsed in [1, 20, 30, 40] {
            ui.update(Some(State::Switching), now + Duration::from_secs(elapsed));
        }
        assert_eq!(ui.paint().0, "Taking long…");
        assert!(ui.pending());
        assert!(!ui.request(now + Duration::from_secs(40)));
        ui.update(Some(State::Cluster), now + Duration::from_secs(41));
        assert_eq!(ui.paint().0, "Cluster only");
        assert!(!ui.pending());
    }
    #[test]
    fn protocol_accepts_only_fixed_states() {
        assert_eq!(State::parse("full"), Some(State::Full));
        for input in ["full cluster", "", "full; command", "private text"] {
            assert!(State::parse(input).is_none());
        }
    }
    #[test]
    fn an_unavailable_observation_does_not_enable_blind_toggles() {
        let mut ui = Presentation::default();
        let now = Instant::now();
        assert!(!ui.request(now));
        ui.update(Some(State::Unavailable), now);
        assert!(!ui.request(now));
        ui.update(Some(State::Off), now);
        assert!(ui.request(now));
    }
    #[test]
    fn socket_queries_are_read_only_and_require_the_expected_uid() {
        use std::os::{linux::net::SocketAddrExt, unix::net::UnixListener};
        let address = SocketAddr::from_abstract_name(
            format!(
                "dfr-vpn-test-{}-{}",
                std::process::id(),
                rand::random::<u64>()
            )
            .as_bytes(),
        )
        .unwrap();
        let listener = UnixListener::bind_addr(&address).unwrap();
        let worker = thread::spawn(move || {
            let (mut connection, _) = listener.accept().unwrap();
            let mut request = String::new();
            connection.read_to_string(&mut request).unwrap();
            assert_eq!(request, "get");
            connection.write_all(b"full").unwrap();
            drop(connection);
            let (mut connection, _) = listener.accept().unwrap();
            let mut request = String::new();
            connection.read_to_string(&mut request).unwrap();
            assert!(request.is_empty());
        });
        assert_eq!(
            fetch(&address, unsafe { libc::getuid() }).unwrap(),
            State::Full
        );
        assert_eq!(
            fetch(&address, unsafe { libc::getuid() } + 1)
                .unwrap_err()
                .kind(),
            io::ErrorKind::PermissionDenied
        );
        worker.join().unwrap();
    }
}
