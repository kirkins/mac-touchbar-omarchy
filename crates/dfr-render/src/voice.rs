//! Receiver-confirmed dictation lifecycle. Polling never starts capture or uploads audio.
use crate::desktop::Endpoint;
use std::{
    io::{self, Read, Write},
    net::Shutdown,
    os::{
        fd::AsRawFd,
        unix::net::{SocketAddr, UnixStream},
    },
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver},
        Arc,
    },
    thread,
    time::Duration,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    Idle,
    Starting,
    Recording,
    Transcribing,
    Inserting,
    Copying,
    Ready,
    Error,
    Cancelling,
    Unavailable,
}

/// Fixed public reason codes only. Provider messages and private text never
/// cross the renderer's state protocol or become labels on the glass.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Reason {
    #[default]
    None,
    Other,
    SavedWork,
    WindowChanged,
    FocusUnavailable,
    UploadFailed,
    ProviderAuth,
    ProviderRejected,
    ProviderUnavailable,
    RateLimited,
    Credentials,
    Microphone,
    Timeout,
    TypingFailed,
    ClipboardFailed,
    InvalidResponse,
    Storage,
    NoRecording,
}

impl Reason {
    fn parse(code: &str) -> Self {
        match code {
            "none" => Self::None,
            "saved_work" => Self::SavedWork,
            "window_changed" => Self::WindowChanged,
            "focus_unavailable" => Self::FocusUnavailable,
            "upload_failed" => Self::UploadFailed,
            "provider_auth" => Self::ProviderAuth,
            "provider_rejected" => Self::ProviderRejected,
            "provider_unavailable" => Self::ProviderUnavailable,
            "rate_limited" => Self::RateLimited,
            "credentials" => Self::Credentials,
            "microphone" => Self::Microphone,
            "timeout" => Self::Timeout,
            "typing_failed" => Self::TypingFailed,
            "clipboard_failed" => Self::ClipboardFailed,
            "invalid_response" => Self::InvalidResponse,
            "storage" => Self::Storage,
            "no_recording" => Self::NoRecording,
            _ => Self::Other,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::None | Self::Other => "Voice error",
            Self::SavedWork => "Recovered dictation",
            Self::WindowChanged => "Window changed",
            Self::FocusUnavailable => "Focus unavailable",
            Self::UploadFailed => "Upload failed",
            Self::ProviderAuth => "Credentials rejected",
            Self::ProviderRejected => "Request rejected",
            Self::ProviderUnavailable => "Provider unavailable",
            Self::RateLimited => "Rate limited",
            Self::Credentials => "Credentials unavailable",
            Self::Microphone => "No microphone",
            Self::Timeout => "Timeout",
            Self::TypingFailed => "Couldn't type",
            Self::ClipboardFailed => "Couldn't copy",
            Self::InvalidResponse => "Invalid response",
            Self::Storage => "Couldn't save",
            Self::NoRecording => "No saved dictation",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Snapshot {
    pub state: State,
    pub audio: bool,
    pub text: bool,
    pub reason: Reason,
}

impl Snapshot {
    pub const UNAVAILABLE: Self = Self {
        state: State::Unavailable,
        audio: false,
        text: false,
        reason: Reason::None,
    };
    fn parse(reply: &str) -> Option<Self> {
        let fields: Vec<_> = reply.split_whitespace().collect();
        if fields.len() != 3 && fields.len() != 4 {
            return None;
        }
        let state = match fields[0] {
            "idle" => State::Idle,
            "starting" => State::Starting,
            "recording" => State::Recording,
            "transcribing" => State::Transcribing,
            "inserting" => State::Inserting,
            "copying" => State::Copying,
            "ready" => State::Ready,
            "error" => State::Error,
            "cancelling" => State::Cancelling,
            _ => return None,
        };
        let bit = |s| match s {
            "0" => Some(false),
            "1" => Some(true),
            _ => None,
        };
        Some(Self {
            state,
            audio: bit(fields[1])?,
            text: bit(fields[2])?,
            reason: if state == State::Error {
                fields
                    .get(3)
                    .map_or(Reason::Other, |code| Reason::parse(code))
            } else {
                Reason::None
            },
        })
    }
}

pub struct Voice {
    enabled: Arc<AtomicBool>,
    stop: Arc<AtomicBool>,
    snapshots: Receiver<Snapshot>,
    latest: Option<Snapshot>,
    pub wake: UnixStream,
}

impl Voice {
    pub fn client() -> Self {
        Self::connect_to(Endpoint::Desktop("dfr-voice"))
    }
    fn connect_to(endpoint: Endpoint) -> Self {
        let enabled = Arc::new(AtomicBool::new(false));
        let stop = Arc::new(AtomicBool::new(false));
        let (send, snapshots) = mpsc::channel();
        let (wake, mut notify) = UnixStream::pair().unwrap();
        wake.set_nonblocking(true).unwrap();
        notify.set_nonblocking(true).unwrap();
        let (armed, stopping) = (Arc::clone(&enabled), Arc::clone(&stop));
        thread::spawn(move || {
            let mut previous = None;
            while !stopping.load(Ordering::Relaxed) {
                if armed.load(Ordering::Relaxed) {
                    let (address, uid) = endpoint.resolve();
                    let snapshot = fetch(&address, uid).unwrap_or(Snapshot::UNAVAILABLE);
                    if previous != Some(snapshot) {
                        if send.send(snapshot).is_err() {
                            break;
                        }
                        let _ = notify.write(&[1]);
                        previous = Some(snapshot);
                    }
                } else {
                    previous = None;
                }
                thread::sleep(Duration::from_millis(200));
            }
        });
        Self {
            enabled,
            stop,
            snapshots,
            latest: None,
            wake,
        }
    }
    pub fn set_enabled(&self, enabled: bool) {
        self.enabled.store(enabled, Ordering::Relaxed);
    }
    pub fn update(&mut self) -> Option<Snapshot> {
        while matches!(self.wake.read(&mut [0; 64]), Ok(n) if n > 0) {}
        if let Some(snapshot) = self.snapshots.try_iter().last() {
            self.latest = Some(snapshot);
        }
        self.latest
    }
}
impl Drop for Voice {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
    }
}

fn fetch(address: &SocketAddr, uid: u32) -> io::Result<Snapshot> {
    fetch_with_timeout(address, uid, Duration::from_millis(300))
}

fn fetch_with_timeout(address: &SocketAddr, uid: u32, timeout: Duration) -> io::Result<Snapshot> {
    let mut connection = UnixStream::connect_addr(address)?;
    connection.set_read_timeout(Some(timeout))?;
    connection.set_write_timeout(Some(timeout))?;
    let mut credentials: libc::ucred = unsafe { std::mem::zeroed() };
    let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
    let rc = unsafe {
        libc::getsockopt(
            connection.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            &mut credentials as *mut _ as *mut libc::c_void,
            &mut len,
        )
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    if credentials.uid != uid {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "Unexpected voice receiver UID",
        ));
    }
    connection.write_all(b"state-v2")?;
    connection.shutdown(Shutdown::Write)?;
    let mut reply = String::new();
    connection.take(128).read_to_string(&mut reply)?;
    Snapshot::parse(&reply)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid voice state"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::linux::net::SocketAddrExt;
    use std::os::unix::net::UnixListener;
    #[test]
    fn lifecycle_protocol_is_bounded_and_strict() {
        assert_eq!(
            Snapshot::parse("recording 1 0"),
            Some(Snapshot {
                state: State::Recording,
                audio: true,
                text: false,
                reason: Reason::None,
            })
        );
        assert_eq!(Snapshot::parse("error 1 1").unwrap().text, true);
        for bad in [
            "recording",
            "recording 2 0",
            "secret 1 0",
            "ready 0 1 extra extra",
        ] {
            assert_eq!(Snapshot::parse(bad), None);
        }
    }

    #[test]
    fn reason_codes_are_fixed_and_legacy_replies_still_work() {
        assert_eq!(Snapshot::parse("error 1 1").unwrap().reason, Reason::Other);
        for (code, reason, label) in [
            ("window_changed", Reason::WindowChanged, "Window changed"),
            (
                "focus_unavailable",
                Reason::FocusUnavailable,
                "Focus unavailable",
            ),
            ("upload_failed", Reason::UploadFailed, "Upload failed"),
            (
                "provider_auth",
                Reason::ProviderAuth,
                "Credentials rejected",
            ),
            ("rate_limited", Reason::RateLimited, "Rate limited"),
            (
                "credentials",
                Reason::Credentials,
                "Credentials unavailable",
            ),
            ("microphone", Reason::Microphone, "No microphone"),
            ("timeout", Reason::Timeout, "Timeout"),
            ("typing_failed", Reason::TypingFailed, "Couldn't type"),
        ] {
            let snapshot = Snapshot::parse(&format!("error 1 1 {code}")).unwrap();
            assert_eq!(snapshot.reason, reason);
            assert_eq!(snapshot.reason.label(), label);
        }
        let unknown = Snapshot::parse("error 1 0 private-provider-secret").unwrap();
        assert_eq!(unknown.reason, Reason::Other);
        assert_eq!(unknown.reason.label(), "Voice error");
        assert_eq!(
            Snapshot::parse("recording 1 0 credentials").unwrap().reason,
            Reason::None
        );
    }
    #[test]
    fn state_read_never_sends_a_capture_command_and_checks_peer_uid() {
        let name = format!(
            "dfr-voice-status-test-{}-{}",
            std::process::id(),
            rand::random::<u64>()
        );
        let address = SocketAddr::from_abstract_name(name.as_bytes()).unwrap();
        let listener = UnixListener::bind_addr(&address).unwrap();
        let worker = thread::spawn(move || {
            let (mut connection, _) = listener.accept().unwrap();
            let mut request = String::new();
            connection.read_to_string(&mut request).unwrap();
            assert_eq!(request, "state-v2");
            connection.write_all(b"transcribing 1 0 none").unwrap();
            drop(connection); // Finish the one-shot reply before accepting another request.
            let (mut connection, _) = listener.accept().unwrap();
            let mut request = Vec::new();
            connection.read_to_end(&mut request).unwrap();
            assert!(request.is_empty());
        });
        assert_eq!(
            fetch_with_timeout(&address, unsafe { libc::getuid() }, Duration::from_secs(5))
                .unwrap()
                .state,
            State::Transcribing
        );
        assert!(fetch_with_timeout(
            &address,
            unsafe { libc::getuid() } + 1,
            Duration::from_secs(5)
        )
        .is_err());
        worker.join().unwrap();
    }
}
