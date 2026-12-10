from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from PIL import Image

from desktop_capture import desktop_vision_size


class DesktopOcrError(RuntimeError):
    pass


class DesktopOcrCancelled(DesktopOcrError):
    pass


CancelCheck = Callable[[], bool]


_POWERSHELL_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$request = $env:VRCFORGE_OCR_REQUEST | ConvertFrom-Json
$imagePath = [string]$request.imagePath
if (-not (Test-Path -LiteralPath $imagePath -PathType Leaf)) {
    throw "OCR input image does not exist: $imagePath"
}

Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Storage.FileAccessMode, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrResult, Windows.Media.Ocr, ContentType = WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime] | Out-Null

$asTaskGeneric = (
    [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.IsGenericMethodDefinition -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    }
)[0]

function Await-WinRt($WinRtTask, [Type]$ResultType) {
    $method = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $method.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$engine = $null
$selectedLang = ''
$requestedLang = [string]$request.language
if (-not [string]::IsNullOrWhiteSpace($requestedLang)) {
    $langObj = [Windows.Globalization.Language]::new($requestedLang)
    if (-not [Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($langObj)) {
        throw "Windows.Media.Ocr language '$requestedLang' is not installed on this machine."
    }
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langObj)
    $selectedLang = $langObj.LanguageTag
}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($null -ne $engine) {
        $selectedLang = $engine.RecognizerLanguage.LanguageTag
    }
}
if ($null -eq $engine) {
    $available = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages)
    foreach ($candidate in $available) {
        if ($candidate.LanguageTag -like 'en*') {
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($candidate)
            if ($null -ne $engine) { $selectedLang = $candidate.LanguageTag; break }
        }
    }
    if ($null -eq $engine -and $available.Count -gt 0) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($available[0])
        if ($null -ne $engine) { $selectedLang = $available[0].LanguageTag }
    }
}
if ($null -eq $engine) {
    throw 'No Windows.Media.Ocr recognizer languages are installed.'
}

$file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imagePath)) ([Windows.Storage.StorageFile])
$stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
try {
    $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    try {
        $ocrResult = Await-WinRt ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    } finally {
        if ($null -ne $bitmap) { $bitmap.Dispose() }
    }
} finally {
    if ($null -ne $stream) { $stream.Dispose() }
}

$linesOut = New-Object System.Collections.ArrayList
foreach ($line in $ocrResult.Lines) {
    $wordsOut = New-Object System.Collections.ArrayList
    $minX = [double]::PositiveInfinity
    $minY = [double]::PositiveInfinity
    $maxX = [double]::NegativeInfinity
    $maxY = [double]::NegativeInfinity
    foreach ($word in $line.Words) {
        $r = $word.BoundingRect
        $wx = [double]$r.X
        $wy = [double]$r.Y
        $ww = [double]$r.Width
        $wh = [double]$r.Height
        if ($ww -le 0 -or $wh -le 0) { continue }
        if ($wx -lt $minX) { $minX = $wx }
        if ($wy -lt $minY) { $minY = $wy }
        if (($wx + $ww) -gt $maxX) { $maxX = $wx + $ww }
        if (($wy + $wh) -gt $maxY) { $maxY = $wy + $wh }
        [void]$wordsOut.Add([ordered]@{
            text = [string]$word.Text
            rect = [ordered]@{
                left = $wx
                top = $wy
                width = $ww
                height = $wh
            }
        })
    }
    if ($wordsOut.Count -eq 0) { continue }
    [void]$linesOut.Add([ordered]@{
        text = [string]$line.Text
        rect = [ordered]@{
            left = $minX
            top = $minY
            width = ($maxX - $minX)
            height = ($maxY - $minY)
        }
        words = @($wordsOut)
    })
}

[ordered]@{
    ok = $true
    language = $selectedLang
    lines = @($linesOut)
} | ConvertTo-Json -Depth 6 -Compress
"""


class WindowsMediaOcrAdapter:
    """Local OCR over captured screenshots using built-in Windows.Media.Ocr."""

    def __init__(self, *, timeout_seconds: float = 20.0) -> None:
        self.timeout_seconds = max(2.0, min(float(timeout_seconds), 45.0))

    @staticmethod
    def _resolve_crop_box(
        capture_width: int,
        capture_height: int,
        region: dict[str, Any] | None,
        region_space: str,
    ) -> tuple[int, int, int, int] | None:
        if not isinstance(region, dict):
            return None
        raw_left = float(region.get("left", region.get("x", 0)) or 0)
        raw_top = float(region.get("top", region.get("y", 0)) or 0)
        raw_width = float(region.get("width") or 0)
        raw_height = float(region.get("height") or 0)
        if raw_width <= 0 or raw_height <= 0:
            raise DesktopOcrError("OCR region width and height must be positive.")

        space = str(region_space or "vision").strip().lower()
        if space == "vision":
            vision_w, vision_h = desktop_vision_size(capture_width, capture_height)
            sx = capture_width / max(1, vision_w)
            sy = capture_height / max(1, vision_h)
            x0 = round(raw_left * sx)
            y0 = round(raw_top * sy)
            x1 = round((raw_left + raw_width) * sx)
            y1 = round((raw_top + raw_height) * sy)
        elif space == "capture":
            x0 = round(raw_left)
            y0 = round(raw_top)
            x1 = round(raw_left + raw_width)
            y1 = round(raw_top + raw_height)
        else:
            raise DesktopOcrError("OCR regionSpace must be 'vision' or 'capture'.")

        x0 = max(0, min(x0, capture_width - 1))
        y0 = max(0, min(y0, capture_height - 1))
        x1 = max(x0 + 1, min(x1, capture_width))
        y1 = max(y0 + 1, min(y1, capture_height))
        return (x0, y0, x1, y1)

    @staticmethod
    def _project_rect(
        raw_rect: dict[str, Any],
        *,
        offset_x: int,
        offset_y: int,
        scale_factor: float,
        capture_width: int,
        capture_height: int,
        vision_width: int,
        vision_height: int,
    ) -> dict[str, Any]:
        cap_left = max(0, min(capture_width - 1, round(offset_x + float(raw_rect.get("left") or 0) / scale_factor)))
        cap_top = max(0, min(capture_height - 1, round(offset_y + float(raw_rect.get("top") or 0) / scale_factor)))
        cap_w = max(1, round(float(raw_rect.get("width") or 1) / scale_factor))
        cap_h = max(1, round(float(raw_rect.get("height") or 1) / scale_factor))
        cap_w = min(cap_w, capture_width - cap_left)
        cap_h = min(cap_h, capture_height - cap_top)
        cap_cx = cap_left + cap_w // 2
        cap_cy = cap_top + cap_h // 2

        vis_left = round(cap_left * vision_width / capture_width)
        vis_top = round(cap_top * vision_height / capture_height)
        vis_w = max(1, round(cap_w * vision_width / capture_width))
        vis_h = max(1, round(cap_h * vision_height / capture_height))
        vis_cx = round(cap_cx * vision_width / capture_width)
        vis_cy = round(cap_cy * vision_height / capture_height)

        return {
            "captureRect": {
                "left": cap_left,
                "top": cap_top,
                "width": cap_w,
                "height": cap_h,
                "centerX": cap_cx,
                "centerY": cap_cy,
            },
            "visionRect": {
                "left": vis_left,
                "top": vis_top,
                "width": vis_w,
                "height": vis_h,
            },
            "visionCenter": {"x": vis_cx, "y": vis_cy},
            "xRatio": round(min(1.0, max(0.0, cap_cx / max(1, capture_width - 1))), 6),
            "yRatio": round(min(1.0, max(0.0, cap_cy / max(1, capture_height - 1))), 6),
        }

    def _run_powershell_ocr(
        self,
        image_path: Path,
        *,
        language: str,
        cancel_check: CancelCheck | None,
    ) -> dict[str, Any]:
        if sys.platform != "win32":
            raise DesktopOcrError("Windows.Media.Ocr is available only on Windows.")
        payload = json.dumps(
            {"imagePath": str(image_path), "language": str(language or "").strip()},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        environment: dict[str, str] = {}
        for key in ("SystemRoot", "SystemDrive", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            value = str(os.environ.get(key) or "").strip()
            if value:
                environment[key] = value
        system_root = environment.get("SystemRoot") or environment.get("WINDIR") or r"C:\Windows"
        environment.setdefault("SystemRoot", system_root)
        environment.setdefault("SystemDrive", PureWindowsPath(system_root).drive)
        environment["PATH"] = os.pathsep.join([str(Path(system_root) / "System32"), str(system_root)])
        environment["VRCFORGE_OCR_REQUEST"] = payload
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL_OCR_SCRIPT],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                creationflags=creation_flags,
            )
        except OSError as exc:
            raise DesktopOcrError(f"Windows.Media.Ocr helper failed to launch: {exc}") from exc

        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                pass
            if cancel_check is not None and cancel_check():
                process.terminate()
                try:
                    process.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=1)
                raise DesktopOcrCancelled("Desktop OCR was cancelled by the user.")
            if time.monotonic() >= deadline:
                process.kill()
                process.communicate(timeout=1)
                raise DesktopOcrError("Windows.Media.Ocr exceeded its native deadline.")

        output = stdout.strip()
        if process.returncode != 0:
            detail = (stderr.strip() or output or "unknown Windows.Media.Ocr error")[-1000:]
            raise DesktopOcrError(detail)
        if len(output.encode("utf-8")) > 2 * 1024 * 1024:
            raise DesktopOcrError("Windows.Media.Ocr output exceeded the 2 MiB limit.")
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError as exc:
            raise DesktopOcrError("Windows.Media.Ocr returned invalid JSON.") from exc
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            raise DesktopOcrError("Windows.Media.Ocr did not return a successful result.")
        return parsed

    def recognize(
        self,
        image_path: Path,
        *,
        capture_width: int = 0,
        capture_height: int = 0,
        region: dict[str, Any] | None = None,
        region_space: str = "vision",
        search: str = "",
        language: str = "",
        upscale: int | None = None,
        offset: int = 0,
        limit: int = 120,
        cancel_check: CancelCheck | None = None,
    ) -> dict[str, Any]:
        if cancel_check is not None and cancel_check():
            raise DesktopOcrCancelled("Desktop OCR was cancelled by the user.")
        source_path = Path(image_path).resolve()
        if not source_path.is_file():
            raise DesktopOcrError(f"Screenshot file for OCR does not exist: {source_path}")

        with Image.open(source_path) as image:
            image.load()
            actual_width, actual_height = image.size
            cap_w = int(capture_width or actual_width)
            cap_h = int(capture_height or actual_height)
            if (cap_w, cap_h) != (actual_width, actual_height):
                cap_w, cap_h = actual_width, actual_height

            crop_box = self._resolve_crop_box(cap_w, cap_h, region, region_space)
            if crop_box is not None:
                working = image.crop(crop_box)
                offset_x, offset_y = crop_box[0], crop_box[1]
            else:
                working = image.copy()
                offset_x, offset_y = 0, 0

        try:
            work_w, work_h = working.size
            if upscale is None:
                scale_factor = 2 if max(work_w, work_h) * 2 <= 4096 else 1
            else:
                scale_factor = max(1, min(int(upscale), 4))
                while scale_factor > 1 and max(work_w, work_h) * scale_factor > 4096:
                    scale_factor -= 1
            if scale_factor > 1:
                prepared = working.convert("RGB").resize(
                    (work_w * scale_factor, work_h * scale_factor),
                    Image.Resampling.LANCZOS,
                )
            else:
                prepared = working.convert("RGB")
        finally:
            working.close()

        fd, temp_name = tempfile.mkstemp(prefix="vrcforge_ocr_", suffix=".png", dir=str(source_path.parent))
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            prepared.save(temp_path, format="PNG")
            prepared.close()
            raw = self._run_powershell_ocr(temp_path, language=language, cancel_check=cancel_check)
        finally:
            temp_path.unlink(missing_ok=True)

        vision_w, vision_h = desktop_vision_size(cap_w, cap_h)
        search_text = str(search or "").strip()
        search_cf = search_text.casefold()
        all_items: list[dict[str, Any]] = []
        raw_lines = raw.get("lines") if isinstance(raw.get("lines"), list) else []

        for line in raw_lines:
            if not isinstance(line, dict):
                continue
            line_text = str(line.get("text") or "").strip()
            line_rect = line.get("rect") if isinstance(line.get("rect"), dict) else {}
            if not line_text or not line_rect:
                continue
            raw_words = line.get("words") if isinstance(line.get("words"), list) else []
            projected_words: list[dict[str, Any]] = []
            for word in raw_words:
                if not isinstance(word, dict):
                    continue
                word_text = str(word.get("text") or "").strip()
                word_rect = word.get("rect") if isinstance(word.get("rect"), dict) else {}
                if not word_text or not word_rect:
                    continue
                w_proj = self._project_rect(
                    word_rect,
                    offset_x=offset_x,
                    offset_y=offset_y,
                    scale_factor=float(scale_factor),
                    capture_width=cap_w,
                    capture_height=cap_h,
                    vision_width=vision_w,
                    vision_height=vision_h,
                )
                projected_words.append({"text": word_text, **w_proj})

            line_proj = self._project_rect(
                line_rect,
                offset_x=offset_x,
                offset_y=offset_y,
                scale_factor=float(scale_factor),
                capture_width=cap_w,
                capture_height=cap_h,
                vision_width=vision_w,
                vision_height=vision_h,
            )

            if not search_cf:
                all_items.append({
                    "index": len(all_items),
                    "level": "line",
                    "text": line_text,
                    **line_proj,
                    "words": [
                        {
                            "text": w["text"],
                            "visionCenter": w["visionCenter"],
                            "xRatio": w["xRatio"],
                            "yRatio": w["yRatio"],
                        }
                        for w in projected_words[:24]
                    ],
                })
            else:
                matching_words = [w for w in projected_words if search_cf in w["text"].casefold()]
                if matching_words and len(projected_words) > 1:
                    for w in matching_words:
                        all_items.append({
                            "index": len(all_items),
                            "level": "word",
                            "text": w["text"],
                            "lineText": line_text,
                            "captureRect": w["captureRect"],
                            "visionRect": w["visionRect"],
                            "visionCenter": w["visionCenter"],
                            "xRatio": w["xRatio"],
                            "yRatio": w["yRatio"],
                        })
                elif search_cf in line_text.casefold():
                    all_items.append({
                        "index": len(all_items),
                        "level": "line",
                        "text": line_text,
                        **line_proj,
                    })

        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(int(limit), 500))
        page = all_items[safe_offset : safe_offset + safe_limit]
        has_more = safe_offset + len(page) < len(all_items)
        result: dict[str, Any] = {
            "schema": "vrcforge.desktop_ocr.v1",
            "ocrEngine": "windows_media_ocr",
            "language": str(raw.get("language") or language or ""),
            "captureWidth": cap_w,
            "captureHeight": cap_h,
            "visionWidth": vision_w,
            "visionHeight": vision_h,
            "upscale": scale_factor,
            "region": (
                {"left": crop_box[0], "top": crop_box[1], "width": crop_box[2] - crop_box[0], "height": crop_box[3] - crop_box[1]}
                if crop_box is not None
                else None
            ),
            "search": search_text,
            "total": len(all_items),
            "offset": safe_offset,
            "limit": safe_limit,
            "hasMore": has_more,
            "truncated": has_more,
            "items": page,
        }
        if has_more:
            result["nextOffset"] = safe_offset + len(page)
        return result
