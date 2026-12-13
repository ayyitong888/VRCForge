use crate::renderer_recovery::RendererRecovery;
use std::{sync::Mutex, time::Instant};
use tauri::{Manager, WebviewWindow};
use webview2_com::ProcessFailedEventHandler;
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2Controller, ICoreWebView2Controller2, ICoreWebView2Settings3,
    ICoreWebView2Settings4, ICoreWebView2Settings5, ICoreWebView2Settings6, COREWEBVIEW2_COLOR,
    COREWEBVIEW2_PROCESS_FAILED_KIND, COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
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
    let app = window.app_handle().clone();
    window.with_webview(move |webview| {
        let result = (|| unsafe {
            let controller = webview.controller();
            let core = controller.CoreWebView2()?;
            // The main controller owns this subscription until Wry closes it.
            // Never capture the COM sender in its own handler.
            let handler = ProcessFailedEventHandler::create(Box::new(move |sender, args| {
                let (Some(sender), Some(args)) = (sender, args) else { return Ok(()) };
                let mut kind = COREWEBVIEW2_PROCESS_FAILED_KIND::default();
                args.ProcessFailedKind(&mut kind)?;
                if kind != COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED {
                    return Ok(());
                }
                let automatic = app.state::<Mutex<RendererRecovery>>()
                    .lock().unwrap_or_else(|e| e.into_inner()).record_exit(Instant::now());
                if !automatic || sender.Reload().is_err() {
                    prompt_renderer_retry(app.clone());
                }
                Ok(())
            }));
            let mut token = 0;
            if let Err(error) = core.add_ProcessFailed(&handler, &mut token) {
                eprintln!("Could not register WebView2 renderer recovery: {error}");
            }
            let settings = core.Settings()?;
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

fn prompt_renderer_retry(app: tauri::AppHandle) {
    // Avoid a nested modal message loop inside the WebView2 callback.
    tauri::async_runtime::spawn_blocking(move || {
        let retry = rfd::MessageDialog::new()
            .set_title("VRCForge")
            .set_description("界面崩溃，自动恢复已暂停。要重新加载界面吗？后台任务将继续运行。")
            .set_buttons(rfd::MessageButtons::YesNo)
            .show();
        if retry == rfd::MessageDialogResult::Yes {
            if let Some(window) = app.get_webview_window("main") {
                if let Err(error) = window.reload() {
                    eprintln!("Could not reload the main WebView: {error}");
                }
            }
        }
    });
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
