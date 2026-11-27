from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

Rgb = tuple[int, int, int]
Rect = tuple[int, int, int, int]  # left, top, width, height


@dataclass(frozen=True)
class DesktopOverlayPalette:
    theme: str
    accent: Rgb
    surface: Rgb
    border: Rgb
    text: Rgb
    muted_text: Rgb
    radius: float
    warning: Rgb = (217, 119, 6)
    success: Rgb = (22, 163, 74)
    destructive: Rgb = (185, 44, 65)
    banner_alpha: int = 242

    @property
    def glow_peak_alpha(self) -> int:
        return round(255 * (0.22 if self.theme == "dark" else 0.16))


@dataclass(frozen=True)
class DesktopOverlayGeometry:
    dpi: int
    scale: float
    glow: Rect
    banner: Rect
    card: Rect
    stop: Rect | None
    approve: Rect | None
    stacked_actions: bool = False


@dataclass(frozen=True)
class DesktopOverlayCopy:
    starting: str
    locating: str
    active: str
    handoff: str
    handoff_hint: str
    completed: str
    completed_steps: str
    error: str
    stop: str
    stopping: str
    continue_action: str
    end: str
    close: str
    app: str
    permission_step: str
    open_app: str


_COPY = {
    "en": DesktopOverlayCopy(
        "Preparing {app}", "Locating the target window…", "Computer operation in progress",
        "Your turn in {app} · {step}", "Keyboard and mouse input is paused. Select Continue when ready.",
        "Computer operation completed", "Computer operation completed · {steps} steps", "Computer operation ended with an error",
        "Stop", "Stopping", "Continue  Ctrl+Shift+Enter", "End operation", "Close", "your computer", "confirm application access", "Open VRCForge",
    ),
    "zh": DesktopOverlayCopy(
        "准备操作 {app}", "正在定位目标窗口…", "正在操作电脑",
        "轮到你了：请在「{app}」完成{step}", "AI 已暂停键鼠操作，完成后点右侧继续",
        "已完成电脑操作", "已完成电脑操作 · 共执行 {steps} 步", "电脑操作出错",
        "停止", "正在停止", "我已完成，继续  Ctrl+Shift+Enter", "结束操作", "关闭", "电脑", "访问授权", "回 VRCForge 查看",
    ),
    "zh-tw": DesktopOverlayCopy(
        "準備操作 {app}", "正在定位目標視窗…", "正在操作電腦",
        "輪到你了：請在「{app}」完成{step}", "AI 已暫停鍵鼠操作，完成後點右側繼續",
        "已完成電腦操作", "已完成電腦操作 · 共執行 {steps} 步", "電腦操作出錯",
        "停止", "正在停止", "我已完成，繼續  Ctrl+Shift+Enter", "結束操作", "關閉", "電腦", "存取授權", "回 VRCForge 查看",
    ),
    "ja": DesktopOverlayCopy(
        "{app} の操作を準備中", "対象のウィンドウを探しています…", "コンピューターを操作中",
        "{app} で操作してください · {step}", "キーボードとマウスの操作を停止中です。完了後に続行を選択してください。",
        "コンピューターの操作が完了", "コンピューターの操作が完了 · {steps} ステップ", "コンピューターの操作でエラーが発生",
        "停止", "停止中", "完了したので続行  Ctrl+Shift+Enter", "操作を終了", "閉じる", "コンピューター", "アプリへのアクセスを確認", "VRCForge を開く",
    ),
}


def _language(locale_name: str) -> str:
    locale = str(locale_name or "").replace("_", "-").lower()
    if locale.startswith(("zh-tw", "zh-hk", "zh-mo", "zh-hant")):
        return "zh-tw"
    return locale.split("-", 1)[0] if locale.startswith(("zh", "ja")) else "en"


def parse_overlay_accent(value: str) -> Rgb | None:
    text = str(value or "").strip().removeprefix("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6:
        return None
    try:
        return int(text[:2], 16), int(text[2:4], 16), int(text[4:], 16)
    except ValueError:
        return None


def resolve_desktop_overlay_palette(
    theme: str,
    accent: str | None = None,
    appearance: dict[str, str | float] | None = None,
) -> DesktopOverlayPalette:
    dark = str(theme).strip().lower() == "dark"
    appearance = appearance if isinstance(appearance, dict) else {}
    radius = appearance.get("radius")
    return DesktopOverlayPalette(
        theme="dark" if dark else "light",
        accent=parse_overlay_accent(accent or "") or ((110, 158, 255) if dark else (37, 99, 235)),
        surface=parse_overlay_accent(appearance.get("card", "")) or ((26, 31, 41) if dark else (255, 255, 255)),
        border=parse_overlay_accent(appearance.get("border", "")) or ((50, 59, 75) if dark else (226, 232, 240)),
        text=parse_overlay_accent(appearance.get("foreground", "")) or ((240, 242, 247) if dark else (15, 23, 42)),
        muted_text=parse_overlay_accent(appearance.get("muted", "")) or ((153, 165, 182) if dark else (100, 116, 139)),
        radius=float(radius) if type(radius) in {int, float} and 0 <= radius <= 24 else 12,
    )


def resolve_desktop_overlay_geometry(
    *, monitor_rect: Rect, work_rect: Rect | None = None, dpi: int = 96, state: str = "running",
) -> DesktopOverlayGeometry:
    dpi = max(1, int(dpi or 96))
    scale = dpi / 96

    def pixels(value: int) -> int:
        return max(1, round(value * scale))

    left, top, width, height = work_rect or monitor_rect
    shadow = min(pixels(8), max(0, (width - 1) // 16), max(0, (height - 1) // 16))
    inset = min(pixels(12), max(0, height - 1))
    margin = min(pixels(18), max(0, (width - 1) // 8))
    waiting = state == "waiting_for_user"
    error = state == "error"
    card_width = min(pixels(792 if waiting else 640 if error else 560), max(1, width - margin * 2))
    stacked_actions = (waiting and card_width < pixels(760)) or (error and card_width < pixels(400))
    ideal_height = (104 if stacked_actions else 64) if waiting else 68 if stacked_actions else 40
    card_height = min(pixels(ideal_height), max(1, height - inset - shadow))
    x = left + (width - card_width) // 2 - shadow
    y = top + inset - shadow
    card = (shadow, shadow, card_width, card_height)
    banner = (x, y, card_width + 2 * shadow, card_height + 2 * shadow)
    button_height = min(pixels(26), card_height)
    button_y = shadow + (max(0, card_height - button_height - pixels(8)) if stacked_actions else (card_height - button_height) // 2)
    right = shadow + card_width - min(pixels(8), card_width // 12)
    gap = min(pixels(6), card_width // 24)
    stop = approve = None
    if state != "completed":
        stop_width = min(pixels(94 if waiting else 72 if error else 130),
                         max(1, card_width // 3))
        stop = (right - stop_width, button_y, stop_width, button_height)
        if waiting or error:
            approve_width = min(pixels(220 if waiting else 142), max(1, card_width - stop_width - gap - pixels(16)))
            approve = (stop[0] - gap - approve_width, button_y, approve_width, button_height)

    return DesktopOverlayGeometry(dpi, scale, monitor_rect, banner, card, stop, approve, stacked_actions)


@lru_cache(maxsize=48)
def _font(locale: str, size: int, bold: bool) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    families = {
        "zh": ("msyh.ttc", "msyhbd.ttc"),
        "zh-tw": ("msjh.ttc", "msjhbd.ttc"),
        "ja": ("YuGothM.ttc", "YuGothB.ttc"),
    }
    latin = "seguisb.ttf" if bold else "segoeui.ttf"
    preferred = families.get(locale, ("segoeui.ttf", "seguisb.ttf"))[int(bold)]
    for filename in (preferred, latin, "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(filename, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _fit(value: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, width: int) -> str:
    value = " ".join(value.split())[:240]
    if width <= 0:
        return ""
    if font.getlength(value) <= width:
        return value
    if font.getlength("…") > width:
        return ""
    while value and font.getlength(value + "…") > width:
        value = value[:-1]
    return value.rstrip() + "…"


def _icon(draw: ImageDraw.ImageDraw, state: str, center: tuple[int, int], size: int, color: Rgb) -> None:
    x, y = center
    ink = (*color, 255)
    stroke = max(1, size // 4)
    box = (x - size, y - size, x + size, y + size)
    if state == "completed":
        draw.line([(x - size, y), (x - size // 3, y + size * 2 // 3), (x + size, y - size)],
                  fill=ink, width=stroke, joint="curve")
    elif state in {"waiting_for_user", "error"}:
        draw.rounded_rectangle(box, radius=max(1, size // 2), outline=ink, width=stroke)
        if state == "waiting_for_user":
            for offset in (-size // 3, size // 3):
                draw.line((x + offset, y - size // 2, x + offset, y + size // 2), fill=ink, width=stroke)
        else:
            draw.line((x, y - size // 2, x, y + size // 5), fill=ink, width=stroke)
            draw.ellipse((x, y + size // 2, x + stroke - 1, y + size // 2 + stroke - 1), fill=ink)
    elif state == "starting":
        draw.arc(box, start=35, end=330, fill=ink, width=stroke)
    else:
        draw.ellipse(box, outline=ink, width=stroke)
        dot = size // 2
        draw.ellipse((x - dot, y - dot, x + dot, y + dot), fill=ink)


def render_overlay_pill(
    geometry: DesktopOverlayGeometry, palette: DesktopOverlayPalette, *, state: str = "running",
    locale_name: str = "en-US", app_name: str = "", step_label: str = "", steps: int = 0,
    hovered: str | None = None, stopping: bool = False, approving: bool = False,
) -> Image.Image:
    width, height = geometry.banner[2:]
    factor = 2

    def dip(value: float) -> int:
        return round(value * geometry.scale * factor)

    def box(rect: Rect) -> tuple[int, int, int, int]:
        x, y, w, h = rect
        return x * factor, y * factor, (x + w) * factor - 1, (y + h) * factor - 1

    image = Image.new("RGBA", (width * factor, height * factor))
    draw = ImageDraw.Draw(image)
    left, top, right, bottom = box(geometry.card)
    radius = min(dip(palette.radius), (bottom - top) // 2)
    state_color = {
        "waiting_for_user": palette.warning,
        "completed": palette.success,
        "error": palette.destructive,
    }.get(state, palette.accent)
    for spread in range(min(left, dip(6)), 0, -1):
        draw.rounded_rectangle((left - spread, top - spread + dip(2), right + spread, bottom + spread + dip(2)),
                               radius=radius + spread, fill=(0, 0, 0, max(0, 26 - spread * 2)))
    halo = max(1, dip(2))
    draw.rounded_rectangle((left - halo, top - halo, right + halo, bottom + halo),
                           radius=radius + halo, fill=(*state_color, 34))
    draw.rounded_rectangle((left, top, right, bottom), radius=radius, fill=(*palette.surface, palette.banner_alpha),
                           outline=(*(state_color if state == "error" else palette.border), 255), width=max(1, dip(1)))

    locale = _language(locale_name)
    copy = _COPY.get(locale, _COPY["en"])
    font = _font(locale, max(1, dip(12)), True)
    small = _font(locale, max(1, dip(11)), False)
    label_font = _font(locale, max(1, dip(11)), True)
    middle = (top + bottom) // 2
    text_x = left + dip(32)
    text_end = right - dip(10)
    if geometry.stacked_actions and geometry.stop:
        middle = (top + geometry.stop[1] * factor) // 2
    else:
        text_end = min((rect[0] * factor - dip(9) for rect in (geometry.stop, geometry.approve) if rect), default=text_end)
    available = text_end - text_x
    app = app_name or copy.app
    _icon(draw, state, (left + dip(16), middle), max(2, dip(6)), state_color)

    if state == "waiting_for_user":
        title = copy.handoff.format(app=app, step=step_label or copy.permission_step)
        hint = copy.handoff_hint
        hint_tail = ""
        if geometry.stacked_actions and small.getlength(hint) > available:
            split = len(hint)
            while split and small.getlength(hint[:split]) > available:
                split -= 1
            word_break = hint.rfind(" ", 0, split + 1)
            if word_break >= split // 2:
                split = word_break
            hint, hint_tail = hint[:split].rstrip(), hint[split:].lstrip()
        draw.text((text_x, middle - dip(15 if hint_tail else 8)), _fit(title, font, available), font=font,
                  fill=(*palette.text, 255), anchor="lm")
        draw.text((text_x, middle + dip(2 if hint_tail else 9)), _fit(hint, small, available), font=small,
                  fill=(*palette.muted_text, 255), anchor="lm")
        if hint_tail:
            draw.text((text_x, middle + dip(16)), _fit(hint_tail, small, available), font=small,
                      fill=(*palette.muted_text, 255), anchor="lm")
    else:
        if state == "running" and app_name:
            badge = _fit(app_name, label_font, min(dip(122), available // 3))
            if badge:
                badge_width = round(label_font.getlength(badge)) + dip(12)
                badge_color = tuple(round(value * 0.12 + base * 0.88) for value, base in zip(palette.accent, palette.surface))
                draw.rounded_rectangle((text_x, middle - dip(10), text_x + badge_width, middle + dip(10)),
                                       radius=dip(6), fill=(*badge_color, 255))
                draw.text((text_x + dip(6), middle), badge, font=label_font, fill=(*palette.text, 255), anchor="lm")
                text_x += badge_width + dip(8)
        if state == "starting":
            summary = f"{copy.starting.format(app=app)} · {step_label or copy.locating}"
        elif state == "completed":
            summary = copy.completed_steps.format(steps=steps) if steps else copy.completed
        elif state == "error":
            summary = step_label or copy.error
        else:
            summary = step_label or copy.active
        draw.text((text_x, middle), _fit(summary, font, text_end - text_x), font=font, fill=(*palette.text, 255), anchor="lm")

    def button(rect: Rect | None, caption: str, kind: str, icon: str | None = None) -> None:
        if rect is None:
            return
        x1, y1, x2, y2 = box(rect)
        destructive = hovered == kind and kind == "stop"
        primary = kind in {"approve", "open_app"}
        fill = palette.destructive if destructive else palette.accent if primary else palette.border
        foreground = palette.text
        if primary or destructive:
            luminance = sum(value * weight for value, weight in zip(fill, (0.2126, 0.7152, 0.0722)))
            foreground = (12, 17, 25) if luminance > 160 else (255, 255, 255)
        draw.rounded_rectangle((x1, y1, x2, y2), radius=dip(6), fill=(*fill, 255))
        extent = dip(7) if icon else 0
        gap = dip(4) if icon else 0
        label = _fit(caption, label_font, x2 - x1 - extent - gap - dip(8))
        center_y = (y1 + y2) // 2
        ink = (*foreground, 255)
        if kind == "approve" and label.endswith("…") and "  " in caption:
            for shift, line in zip((-6, 6), caption.split("  ", 1)):
                draw.text(((x1 + x2) // 2, center_y + dip(shift)), _fit(line, label_font, x2 - x1 - dip(8)),
                          fill=ink, font=label_font, anchor="mm")
            return
        left = round((x1 + x2 - label_font.getlength(label) - extent - gap) / 2)
        top = center_y - extent // 2
        if icon == "play":
            draw.polygon(((left, top), (left + extent, center_y), (left, top + extent)), fill=ink)
        elif icon == "stop":
            draw.rectangle((left, top, left + extent - 1, top + extent - 1), fill=ink)
        elif icon == "close":
            draw.line((left, top, left + extent, top + extent), fill=ink, width=max(1, dip(1)))
            draw.line((left, top + extent, left + extent, top), fill=ink, width=max(1, dip(1)))
        draw.text((left + extent + gap, center_y), label, font=label_font, fill=ink, anchor="lm")

    if state == "waiting_for_user":
        button(geometry.approve, copy.continue_action, "approve", None if approving else "play")
        button(geometry.stop, copy.end, "stop", "stop")
    elif state == "error":
        button(geometry.approve, copy.open_app, "open_app", "play")
        button(geometry.stop, copy.close, "close", "close")
    elif state != "completed":
        button(geometry.stop, copy.stopping if stopping else f"{copy.stop}  Ctrl+Shift+F12", "stop", "stop")
    return image.resize((width, height), Image.Resampling.LANCZOS)


def render_overlay_glow(geometry: DesktopOverlayGeometry, *, color: Rgb, peak_alpha: int) -> Image.Image:
    width, height = geometry.glow[2:]
    factor = 2
    full_width, full_height = width * factor, height * factor
    mask = Image.new("L", (full_width, full_height))
    draw = ImageDraw.Draw(mask)
    feather = max(0, min(round(18 * geometry.scale * factor), (full_width - 1) // 2, (full_height - 1) // 2))
    radius = round(16 * geometry.scale * factor)
    peak = max(0, min(int(peak_alpha), 255))
    for inset in range(feather + 1):
        alpha = round(peak * (1 - inset / max(1, feather)))
        draw.rounded_rectangle((inset, inset, full_width - inset - 1, full_height - inset - 1),
                               radius=max(0, radius - inset), fill=alpha)
    image = Image.new("RGBA", (width, height), (*color, 0))
    image.putalpha(mask.resize((width, height), Image.Resampling.LANCZOS))
    return image


def premultiplied_bgra(image: Image.Image) -> bytes:
    red, green, blue, alpha = image.convert("RGBa").split()
    return Image.merge("RGBA", (blue, green, red, alpha)).tobytes()
