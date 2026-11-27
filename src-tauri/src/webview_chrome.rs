use tauri::WebviewWindow;
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2Controller, ICoreWebView2Controller2, ICoreWebView2Settings3,
    ICoreWebView2Settings4, ICoreWebView2Settings5, ICoreWebView2Settings6, COREWEBVIEW2_COLOR,
};
use windows_core::Interface;
use windows_sys::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, WPARAM},
    UI::{
        Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass},
        WindowsAndMessaging::{WM_EXITSIZEMOVE, WM_NCDESTROY, WM_SIZING},
    },
};

pub fn configure(window: &WebviewWindow, background: (u8, u8, u8)) -> tauri::Result<()> {
    if let Ok(hwnd) = window.hwnd() {
        let state = Box::into_raw(Box::new(ImeResize {
            window: window.clone(),
            sizing: false,
        }));
        // The main HWND owns this in-process hook and its state until destruction.
        // It only publishes fixed DOM events to that window's WebView.
        if unsafe {
            SetWindowSubclass(
                hwnd.0 as HWND,
                Some(ime_resize_proc),
                0x494d45,
                state as usize,
            )
        } == 0
        {
            unsafe { drop(Box::from_raw(state)) };
        }
    }
    window.with_webview(move |webview| {
        let result = (|| unsafe {
            let controller = webview.controller();
            let settings = controller.CoreWebView2()?.Settings()?;
            settings.SetIsBuiltInErrorPageEnabled(false)?;
            update_background_color(&controller, background.0, background.1, background.2)?;
            settings.SetIsStatusBarEnabled(false)?;
            #[cfg(not(debug_assertions))]
            {
                settings.SetAreDevToolsEnabled(false)?;
            }
            settings.SetIsZoomControlEnabled(false)?;
            if let Ok(settings4) = settings.cast::<ICoreWebView2Settings4>() {
                settings4.SetIsPasswordAutosaveEnabled(false)?;
                settings4.SetIsGeneralAutofillEnabled(false)?;
            }
            if let Ok(settings5) = settings.cast::<ICoreWebView2Settings5>() {
                settings5.SetIsPinchZoomEnabled(false)?;
            }
            if let Ok(settings6) = settings.cast::<ICoreWebView2Settings6>() {
                settings6.SetIsSwipeNavigationEnabled(false)?;
            }
            // This preserves editing shortcuts such as Ctrl+A, Ctrl+Z and Ctrl+V.
            settings
                .cast::<ICoreWebView2Settings3>()?
                .SetAreBrowserAcceleratorKeysEnabled(false)?;
            settings.SetAreDefaultContextMenusEnabled(false)
        })();
        if let Err(error) = result {
            eprintln!("Could not configure WebView2 browser controls: {error}");
        }
    })
}

pub fn set_default_background_color(
    window: &WebviewWindow,
    r: u8,
    g: u8,
    b: u8,
) -> tauri::Result<()> {
    window.with_webview(move |webview| {
        if let Err(error) = update_background_color(&webview.controller(), r, g, b) {
            eprintln!("Could not update WebView2 background: {error}");
        }
    })
}

fn update_background_color(
    controller: &ICoreWebView2Controller,
    r: u8,
    g: u8,
    b: u8,
) -> windows_core::Result<()> {
    if let Ok(controller2) = controller.cast::<ICoreWebView2Controller2>() {
        unsafe {
            controller2.SetDefaultBackgroundColor(COREWEBVIEW2_COLOR {
                A: 255,
                R: r,
                G: g,
                B: b,
            })?
        };
    }
    Ok(())
}

struct ImeResize {
    window: WebviewWindow,
    sizing: bool,
}

unsafe extern "system" fn ime_resize_proc(
    hwnd: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    id: usize,
    data: usize,
) -> LRESULT {
    let state = data as *mut ImeResize;
    let script = match message {
        WM_SIZING if !(*state).sizing => {
            (*state).sizing = true;
            Some("window.dispatchEvent(new Event('vrcforge-native-resize-start'))")
        }
        WM_EXITSIZEMOVE if (*state).sizing => {
            (*state).sizing = false;
            Some("window.dispatchEvent(new Event('vrcforge-native-resize-end'))")
        }
        WM_NCDESTROY => {
            RemoveWindowSubclass(hwnd, Some(ime_resize_proc), id);
            drop(Box::from_raw(state));
            None
        }
        _ => None,
    };
    if let Some(script) = script {
        let _ = (*state).window.eval(script);
    }
    DefSubclassProc(hwnd, message, wparam, lparam)
}
