//! Optional desktop palette handoff. This deliberately accepts no deck config:
//! the user-writable file can set colors and day bands, never keys or commands.
use dfr_config::themes::{ThemeConfig, ThemeSet};
use dfr_render::Config;
use std::{
    collections::BTreeMap,
    fs::OpenOptions,
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::PathBuf,
    time::{Duration, Instant},
};

const MAX_BYTES: u64 = 8192;
const INTERVAL: Duration = Duration::from_secs(2);

pub struct DesktopTheme {
    path: Option<PathBuf>,
    next_check: Instant,
    previous: Option<String>,
    current: Option<ThemeSet>,
    warned: bool,
}

impl DesktopTheme {
    pub fn new() -> Self {
        Self::with_path(std::env::var_os("TINY_DFR_DESKTOP_PALETTE").map(PathBuf::from))
    }

    fn with_path(path: Option<PathBuf>) -> Self {
        Self {
            path,
            next_check: Instant::now(),
            previous: None,
            current: None,
            warned: false,
        }
    }

    /// Reapply after an ordinary deck reload; keep its day-cycle enabled flag.
    pub fn reapply(&self, cfg: &mut Config) -> bool {
        if let Some(theme) = &self.current {
            cfg.palette = theme.palette();
            cfg.day_cycle = theme.day_cycle(&cfg.global_day_cycle);
            true
        } else {
            false
        }
    }

    pub fn timeout_ms(&self, now: Instant) -> i32 {
        if self.path.is_none() {
            return i32::MAX;
        }
        self.next_check
            .saturating_duration_since(now)
            .as_millis()
            .max(1) as i32
    }

    pub fn update(&mut self, cfg: &mut Config, now: Instant) -> bool {
        let Some(path) = self.path.as_ref() else {
            return false;
        };
        if now < self.next_check {
            return false;
        }
        self.next_check = now + INTERVAL;
        let mut text = String::new();
        let result = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
            .and_then(|file| {
                if !file.metadata()?.file_type().is_file() {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "palette is not a regular file",
                    ));
                }
                file.take(MAX_BYTES + 1).read_to_string(&mut text)
            });
        match result {
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                self.previous = None;
                self.warned = false;
                if self.current.take().is_some() {
                    cfg.palette = cfg.themes.palette();
                    cfg.day_cycle = cfg.themes.day_cycle(&cfg.global_day_cycle);
                    return true;
                }
                return false;
            }
            Err(_) => return self.reject(),
            Ok(_) if text.len() as u64 > MAX_BYTES => return self.reject(),
            Ok(_) => {}
        }
        if self.previous.as_ref() == Some(&text) {
            return false;
        }
        // Reject unknown fields at the wire type. In particular, an Action,
        // Layers, command or path field cannot enter the daemon's configuration.
        let theme: ThemeConfig = match toml::from_str(&text) {
            Ok(theme) => theme,
            Err(_) => return self.reject(),
        };
        let mut themes =
            match ThemeSet::resolve(true, Some(BTreeMap::from([("Desktop".into(), theme)]))) {
                Ok(themes) => themes,
                Err(_) => return self.reject(),
            };
        themes.apply("Desktop");
        self.previous = Some(text);
        self.current = Some(themes);
        self.warned = false;
        self.reapply(cfg)
    }

    fn reject(&mut self) -> bool {
        if !self.warned {
            // Do not echo contents of a user-selected file into the system log.
            eprintln!("Ignoring invalid desktop palette; keeping the last valid palette");
            self.warned = true;
        }
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use dfr_config::ButtonAccent;
    use std::{
        ffi::CString,
        fs,
        os::unix::{ffi::OsStrExt, fs::symlink},
    };

    fn config() -> (PathBuf, Config) {
        let root = std::env::temp_dir().join(format!(
            "dfr-desktop-theme-{}-{}",
            std::process::id(),
            rand::random::<u64>()
        ));
        fs::create_dir(&root).unwrap();
        let base = root.join("base.toml");
        fs::write(&base, include_str!("../share/tiny-dfr/config.toml")).unwrap();
        let (cfg, _) = dfr_render::config::load_config(2008, &base, None, None).unwrap();
        (root, cfg)
    }

    #[test]
    fn palette_only_handoff_keeps_last_valid_and_removal_restores() {
        let (root, mut cfg) = config();
        let path = root.join("palette.toml");
        let original = cfg.palette;
        let mut feed = DesktopTheme::with_path(Some(path.clone()));
        let mut now = Instant::now() + INTERVAL;
        fs::write(&path, "[Accents]\ncyan = '#FF6B6B'\n").unwrap();
        assert!(feed.update(&mut cfg, now));
        assert_eq!(
            cfg.palette.accent(ButtonAccent::Cyan),
            (1.0, 107.0 / 255.0, 107.0 / 255.0)
        );
        let valid = cfg.palette;
        now += INTERVAL;
        fs::write(&path, "Layers = [{ Name = 'unsafe', Keys = [] }]\n").unwrap();
        assert!(!feed.update(&mut cfg, now));
        assert_eq!(cfg.palette, valid);
        now += INTERVAL;
        fs::write(&path, "[Accents]\ncyan = 'invalid'\n").unwrap();
        assert!(!feed.update(&mut cfg, now));
        assert_eq!(cfg.palette, valid);
        now += INTERVAL;
        fs::write(&path, " ".repeat(MAX_BYTES as usize + 1)).unwrap();
        assert!(!feed.update(&mut cfg, now));
        fs::remove_file(&path).unwrap();
        now += INTERVAL;
        assert!(feed.update(&mut cfg, now));
        assert_eq!(cfg.palette, original);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn handoff_preserves_disabled_day_cycle_and_is_opt_in() {
        let (root, mut cfg) = config();
        cfg.global_day_cycle.enabled = false;
        let path = root.join("palette.toml");
        fs::write(
            &path,
            "[[DayCycleBands]]\nName = 'day'\nStartHour = 0\nColor = '#110C0C'\n",
        )
        .unwrap();
        let mut feed = DesktopTheme::with_path(Some(path));
        assert!(feed.update(&mut cfg, Instant::now() + INTERVAL));
        assert!(!cfg.day_cycle.enabled);
        let disabled = DesktopTheme::with_path(None);
        assert_eq!(disabled.timeout_ms(Instant::now()), i32::MAX);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn symlinks_and_fifos_are_rejected_without_blocking_or_losing_valid_palette() {
        let (root, mut cfg) = config();
        let path = root.join("palette.toml");
        fs::write(&path, "[Accents]\ncyan = '#FF6B6B'\n").unwrap();
        let mut feed = DesktopTheme::with_path(Some(path.clone()));
        let mut now = Instant::now() + INTERVAL;
        assert!(feed.update(&mut cfg, now));
        let valid = cfg.palette;

        fs::remove_file(&path).unwrap();
        let target = root.join("target.toml");
        fs::write(&target, "[Accents]\ncyan = '#010203'\n").unwrap();
        symlink(&target, &path).unwrap();
        now += INTERVAL;
        assert!(!feed.update(&mut cfg, now));
        assert_eq!(cfg.palette, valid);

        fs::remove_file(&path).unwrap();
        let name = CString::new(path.as_os_str().as_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
        now += INTERVAL;
        let started = Instant::now();
        assert!(!feed.update(&mut cfg, now));
        assert!(started.elapsed() < Duration::from_secs(1));
        assert_eq!(cfg.palette, valid);
        fs::remove_dir_all(root).unwrap();
    }
}
