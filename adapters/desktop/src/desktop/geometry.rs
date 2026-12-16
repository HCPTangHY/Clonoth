//! Store the normal outer rectangle in logical pixels relative to its monitor's work area.
use serde::{Deserialize, Serialize};
use std::{fs, io, mem::size_of, path::Path, ptr::null_mut};
use tauri::{Monitor, PhysicalSize, WebviewWindow};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetWindowPlacement, SetWindowPos, SWP_NOACTIVATE, SWP_NOZORDER, SW_SHOWMAXIMIZED,
    SW_SHOWMINIMIZED, WINDOWPLACEMENT, WPF_RESTORETOMAXIMIZED,
};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(super) struct Placement {
    monitor: String,
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    maximized: bool,
}

#[derive(Clone, PartialEq)]
pub(super) struct Screen {
    name: String,
    left: i32,
    top: i32,
    width: i32,
    height: i32,
    scale: f64,
}

impl From<&Monitor> for Screen {
    fn from(monitor: &Monitor) -> Self {
        let area = monitor.work_area();
        Self {
            name: monitor.name().cloned().unwrap_or_default(),
            left: area.position.x,
            top: area.position.y,
            width: area.size.width as i32,
            height: area.size.height as i32,
            scale: monitor.scale_factor(),
        }
    }
}

impl Screen {
    // Bound the outer size, including the native title bar and resize borders.
    fn bounds(&self, saved: Option<&Placement>) -> [i32; 4] {
        let axis = |space: i32, initial: f64, minimum: f64, size: f64, offset: f64| {
            let limit = (space * 9 / 10).max(1);
            let pixels = |v: f64| (v * self.scale).round() as i32;
            let default = pixels(initial).min(limit);
            let length = if size > 0. && pixels(size) <= space {
                pixels(size).max(pixels(minimum).min(limit))
            } else {
                default
            };
            let origin = if saved.is_some_and(|p| p.monitor == self.name) && pixels(size) <= space {
                pixels(offset).clamp(0, space - length)
            } else {
                (space - length) / 2
            };
            (origin, length)
        };
        let (x, w) = axis(
            self.width,
            1280.,
            800.,
            saved.map_or(0., |p| p.width),
            saved.map_or(0., |p| p.x),
        );
        let (y, h) = axis(
            self.height,
            840.,
            540.,
            saved.map_or(0., |p| p.height),
            saved.map_or(0., |p| p.y),
        );
        [self.left + x, self.top + y, w, h]
    }

    fn apply(&self, main: &WebviewWindow, saved: Option<&Placement>) -> tauri::Result<()> {
        if self.width <= 0 || self.height <= 0 {
            return Ok(());
        }
        let [x, y, w, h] = self.bounds(saved);
        let hwnd = main.hwnd()?.0;
        // A fixed minimum client height can itself exceed the work area at high DPI.
        main.set_min_size(None::<PhysicalSize<u32>>)?;
        let set_rect = || -> io::Result<()> {
            if unsafe { SetWindowPos(hwnd, null_mut(), x, y, w, h, SWP_NOACTIVATE | SWP_NOZORDER) }
                == 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        };
        set_rect()?;
        // Moving to another DPI can cause Windows to replace the requested size.
        let inner = main.inner_size()?;
        main.set_min_size(Some(PhysicalSize::new(
            inner.width.min((800. * self.scale) as u32),
            inner.height.min((540. * self.scale) as u32),
        )))?;
        set_rect()?;
        if saved.is_some_and(|p| p.maximized) {
            main.maximize()?;
        }
        Ok(())
    }
}

fn capture(main: &WebviewWindow, monitor: &Monitor) -> tauri::Result<Placement> {
    let mut placement = WINDOWPLACEMENT {
        length: size_of::<WINDOWPLACEMENT>() as u32,
        ..Default::default()
    };
    if unsafe { GetWindowPlacement(main.hwnd()?.0, &mut placement) } == 0 {
        return Err(io::Error::last_os_error().into());
    }
    let rect = placement.rcNormalPosition;
    let scale = monitor.scale_factor();
    // WINDOWPLACEMENT uses workspace coordinates for this non-tool window.
    // The taskbar offset is added once, when converting back to screen coordinates.
    Ok(Placement {
        monitor: monitor.name().cloned().unwrap_or_default(),
        x: (rect.left - monitor.position().x) as f64 / scale,
        y: (rect.top - monitor.position().y) as f64 / scale,
        width: (rect.right - rect.left) as f64 / scale,
        height: (rect.bottom - rect.top) as f64 / scale,
        maximized: placement.showCmd == SW_SHOWMAXIMIZED as u32
            || (placement.showCmd == SW_SHOWMINIMIZED as u32
                && placement.flags & WPF_RESTORETOMAXIMIZED != 0),
    })
}

pub(super) fn remember(main: &WebviewWindow) -> tauri::Result<Option<Placement>> {
    if !main.is_visible()? {
        return Ok(None);
    }
    let Some(monitor) = main.current_monitor()? else {
        return Ok(None);
    };
    let p = capture(main, &monitor)?;
    Ok((p.width > 0. && p.height > 0.).then_some(p))
}

pub(super) fn legacy(data: &Path) -> Option<Placement> {
    fs::read(data.join("window.json"))
        .ok()
        .and_then(|bytes| serde_json::from_slice::<Placement>(&bytes).ok())
        .filter(|p| p.width > 0. && p.height > 0.)
}

pub(super) fn initialize(
    main: &WebviewWindow,
    saved: Option<&Placement>,
) -> tauri::Result<Option<Screen>> {
    let monitor = main
        .available_monitors()?
        .into_iter()
        .find(|m| saved.is_some_and(|p| m.name() == Some(&p.monitor)))
        .or(main.current_monitor()?)
        .or(main.primary_monitor()?);
    let Some(monitor) = monitor else {
        return Ok(None);
    };
    let screen = Screen::from(&monitor);
    screen.apply(main, saved)?;
    Ok(Some(screen))
}

pub(super) fn recheck(main: &WebviewWindow, previous: &mut Option<Screen>) -> tauri::Result<()> {
    if !main.is_visible()? || main.is_minimized()? || main.is_maximized()? {
        return Ok(());
    }
    let Some(monitor) = main.current_monitor()? else {
        return Ok(());
    };
    let screen = Screen::from(&monitor);
    if previous.as_ref() != Some(&screen) {
        screen.apply(main, Some(&capture(main, &monitor)?))?;
        *previous = Some(screen);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn screen() -> Screen {
        Screen {
            name: "main".into(),
            left: 0,
            top: 0,
            width: 1920,
            height: 1008,
            scale: 1.5,
        }
    }

    fn placement() -> Placement {
        Placement {
            monitor: "main".into(),
            x: 64.,
            y: 48.,
            width: 1000.,
            height: 600.,
            maximized: false,
        }
    }

    #[test]
    fn initial_outer_frame_stays_centered_inside_ninety_percent() {
        assert_eq!(screen().bounds(None), [96, 50, 1728, 907]);
        for scale in [1., 1.25, 1.5, 1.75, 2., 2.5] {
            for (width, height) in [
                (1024, 720),
                (1366, 728),
                (1920, 1008),
                (2560, 1392),
                (3840, 2064),
            ] {
                let s = Screen {
                    left: -width,
                    top: 48,
                    width,
                    height,
                    scale,
                    ..screen()
                };
                let [x, y, w, h] = s.bounds(None);
                assert!(w * 10 <= width * 9 && h * 10 <= height * 9);
                assert_eq!(x, s.left + (width - w) / 2);
                assert_eq!(y, s.top + (height - h) / 2);
            }
        }
    }

    #[test]
    fn saved_outer_rect_scales_relative_to_work_area_and_survives_maximize() {
        let s = Screen {
            left: -1920,
            top: 64,
            ..screen()
        };
        let p = placement();
        assert_eq!(s.bounds(Some(&p)), [-1824, 136, 1500, 900]);
        let prior = Placement {
            maximized: true,
            ..p
        };
        let changed = Screen { scale: 1.25, ..s };
        assert_eq!(changed.bounds(Some(&prior)), [-1840, 124, 1250, 750]);
        let restored: Placement =
            serde_json::from_slice(&serde_json::to_vec(&prior).unwrap()).unwrap();
        assert!(restored.maximized);
        assert_eq!(
            changed.bounds(Some(&restored)),
            changed.bounds(Some(&prior))
        );
    }

    #[test]
    fn missing_monitor_and_invalid_positions_do_not_strand_the_window() {
        let removed = Placement {
            monitor: "gone".into(),
            ..placement()
        };
        assert_eq!(screen().bounds(Some(&removed)), [210, 54, 1500, 900]);
        let moved = Placement {
            x: -2000.,
            y: 3000.,
            ..placement()
        };
        assert_eq!(screen().bounds(Some(&moved)), [0, 108, 1500, 900]);
        let large = Placement {
            width: 2000.,
            height: 1200.,
            ..placement()
        };
        assert_eq!(screen().bounds(Some(&large)), screen().bounds(None));
    }
}
