import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageColor, ImageDraw

from desktop_overlay_visuals import (
    premultiplied_bgra,
    render_overlay_glow,
    render_overlay_pill,
    resolve_desktop_overlay_geometry,
    resolve_desktop_overlay_palette,
    _COPY,
)


def test_geometry_is_dpi_scaled_and_state_buttons_are_explicit():
    g = resolve_desktop_overlay_geometry(
        monitor_rect=(100, 50, 2560, 1440), work_rect=(100, 50, 2560, 1380), dpi=144, state="waiting_for_user"
    )
    assert g.scale == 1.5
    assert g.glow == (100, 50, 2560, 1440)
    assert g.card[3] == 96
    assert g.stop and g.approve
    assert resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), state="error").approve
    assert g.stop[0] + g.stop[2] < g.banner[2]
    assert resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 1920, 1080), dpi=96, state="completed").stop is None


def test_error_has_an_open_app_action_and_a_separate_close_button():
    g = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), state="error")
    image = render_overlay_pill(g, resolve_desktop_overlay_palette("light"), state="error",
                                step_label="The target window closed.")
    assert image.size == g.banner[2:]
    assert g.approve and g.stop
    assert g.approve[0] + g.approve[2] + 6 <= g.stop[0]


@pytest.mark.skipif(sys.platform != "win32", reason="Native overlay uses Windows font families")
@pytest.mark.parametrize("locale", ["en-US", "ja-JP"])
@pytest.mark.parametrize("state", ["starting", "running", "waiting_for_user", "error"])
def test_native_overlay_draws_chinese_task_text_in_other_locales(monkeypatch, locale, state):
    app = "Unity 编辑器"
    step = "检查头像并确认妆容"
    rendered = []
    original = ImageDraw.ImageDraw.text

    def record_text(draw, xy, text, *args, **kwargs):
        if step in text or app in text:
            font = kwargs["font"]
            missing = bytes(font.getmask("\U0010FFFF"))
            assert all(bytes(font.getmask(char)) != missing for char in set(text) & set(app + step) if not char.isascii())
            rendered.append(text)
        return original(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)
    geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 1920, 1080), state=state)
    render_overlay_pill(geometry, resolve_desktop_overlay_palette("light"),
                        state=state, locale_name=locale, app_name=app, step_label=step)
    assert any(step in text for text in rendered)
    if state != "error":
        assert any(app in text for text in rendered)


def test_localized_overlay_buttons_keep_full_captions_at_multiple_scales(monkeypatch):
    captions = []
    original = ImageDraw.ImageDraw.text

    def record_caption(draw, xy, text, *args, **kwargs):
        captions.append(text)
        return original(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_caption)
    for dpi in (96, 144, 192):
        for logical_width in (320, 640, 900):
            for locale, copy in _COPY.items():
                monitor = (0, 0, round(logical_width * dpi / 96), 900)
                for state in ("waiting_for_user", "error"):
                    captions.clear()
                    geometry = resolve_desktop_overlay_geometry(monitor_rect=monitor, dpi=dpi, state=state)
                    render_overlay_pill(geometry, resolve_desktop_overlay_palette("light"),
                                        state=state, locale_name=locale, app_name="Editor")
                    if state == "error":
                        assert copy.open_app in captions and copy.close in captions
                    else:
                        assert copy.end in captions
                        full_caption = " ".join(copy.continue_action.split())
                        if full_caption not in captions:
                            assert all(part in captions for part in copy.continue_action.split("  ", 1))
                    assert geometry.approve[0] + geometry.approve[2] <= geometry.stop[0]


def test_renderer_is_2x_downsampled_straight_rgba_with_exact_card_alpha():
    g = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), work_rect=(0, 0, 900, 460), dpi=96)
    image = render_overlay_pill(g, resolve_desktop_overlay_palette("light"), state="running", step_label="Working", steps=2)
    assert image.mode == "RGBA"
    assert image.size == g.banner[2:]
    assert g.card[3] == 40
    assert image.getpixel((image.width // 2, g.card[1] + 6))[3] == 242
    assert len(premultiplied_bgra(image)) == image.width * image.height * 4


def test_glow_is_rgba_and_premultiplied_conversion_is_bgra():
    g = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 320, 180), dpi=96)
    glow = render_overlay_glow(g, color=(10, 20, 30), peak_alpha=32)
    assert isinstance(glow, Image.Image)
    assert glow.mode == "RGBA"
    data = premultiplied_bgra(Image.new("RGBA", (1, 1), (100, 50, 25, 128)))
    assert data == bytes((13, 25, 50, 128))


def test_custom_appearance_overrides_card_tokens_and_keeps_light_dark_glow():
    custom = resolve_desktop_overlay_palette("dark", "#e95a9d", {
        "card": "#203040", "border": "#405060", "foreground": "#ddeeff", "muted": "#8899aa", "radius": 15,
    })
    assert (custom.accent, custom.surface, custom.border, custom.text, custom.muted_text, custom.radius) == (
        (233, 90, 157), (32, 48, 64), (64, 80, 96), (221, 238, 255), (136, 153, 170), 15,
    )
    assert custom.glow_peak_alpha == 56
    assert resolve_desktop_overlay_palette("light").glow_peak_alpha == 41
    geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500))
    pixel = render_overlay_pill(geometry, custom).getpixel((geometry.banner[2] // 2, geometry.card[1] + 6))
    assert pixel[3] == 242
    assert all(abs(actual - expected) <= 1 for actual, expected in zip(pixel[:3], custom.surface))


def test_edge_glow_fades_inward_with_antialiased_corners():
    geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 320, 180))
    glow = render_overlay_glow(geometry, color=(20, 100, 220), peak_alpha=41)
    edge, halfway, inner = (glow.getpixel((160, y))[3] for y in (0, 8, 22))
    assert 39 <= edge <= 42
    assert edge > halfway > inner == 0
    assert glow.getpixel((0, 0))[3] == 0


_WEB_TOKENS = {
    "primary": "accent", "primary-foreground": "primary_foreground", "card": "surface", "border": "border",
    "muted": "muted_surface", "foreground": "text", "muted-foreground": "muted_text", "warning": "warning",
    "success": "success", "destructive": "destructive", "destructive-foreground": "destructive_foreground",
}
_MODES = ["light", "dark"]
_PRESETS = ["default", "ocean", "violet", "sakura", "forest", "sunset"]


@pytest.fixture(scope="module")
def web_presets():
    # Resolve the CSS cascade in the same browser as the UI tests, once for all presets.
    script = """
        import { chromium } from "playwright";
        const browser = await chromium.launch({ headless: true, channel: process.env.VRCFORGE_BROWSER_CHANNEL || "msedge" });
        try {
          const page = await browser.newPage();
          await page.addStyleTag({ path: "src/theme.css" });
          const result = await page.evaluate(({ modes, presets, tokens }) => {
            const root = document.documentElement;
            const swatch = document.body.appendChild(document.createElement("span"));
            const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
            const colors = {};
            for (const mode of modes) {
              root.dataset.theme = mode;
              root.classList.toggle("dark", mode === "dark");
              colors[mode] = {};
              for (const preset of presets) {
                if (preset === "default") delete root.dataset.vrcforgePalette;
                else root.dataset.vrcforgePalette = preset;
                const values = colors[mode][preset] = {};
                for (const token of tokens) {
                  const property = "--" + token;
                  if (!getComputedStyle(root).getPropertyValue(property).trim()) throw Error(property);
                  swatch.style.color = "hsl(var(" + property + "))";
                  ctx.fillStyle = getComputedStyle(swatch).color;
                  ctx.fillRect(0, 0, 1, 1);
                  values[token] = Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3);
                }
              }
            }
            return colors;
          }, JSON.parse(process.argv[1]));
          console.log(JSON.stringify(result));
        } finally {
          await browser.close();
        }
    """
    spec = json.dumps({"modes": _MODES, "presets": _PRESETS, "tokens": list(_WEB_TOKENS)})
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script, spec],
        cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, text=True, check=True, timeout=45,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("name", _PRESETS)
def test_native_preset_matches_the_web_theme(mode, name, web_presets):
    palette = resolve_desktop_overlay_palette(mode, appearance={"palette": name})
    for css_name, attribute in _WEB_TOKENS.items():
        assert getattr(palette, attribute) == pytest.approx(web_presets[mode][name][css_name], abs=1), css_name
    accent = "#{:02x}{:02x}{:02x}".format(*palette.accent)
    assert resolve_desktop_overlay_palette(mode, accent) == palette
    other_mode = "dark" if mode == "light" else "light"
    assert resolve_desktop_overlay_palette(other_mode, accent).surface == resolve_desktop_overlay_palette(
        other_mode, appearance={"palette": name},
    ).surface


@pytest.fixture
def label_colors(monkeypatch):
    original = ImageDraw.ImageDraw.text
    labels = {}

    def draw_text(draw, xy, label, *args, **kwargs):
        labels[label] = kwargs.get("fill")
        return original(draw, xy, label, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", draw_text)
    return labels


@pytest.mark.parametrize("mode,card,text,border,muted_surface", [
    ("light", "#fffaf4", "#30251f", "#e5d1bc", "#f3e6d9"),
    ("dark", "#2d2119", "#f7eadf", "#5b4637", "#413227"),
])
def test_custom_palette_renders_card_buttons_and_text(label_colors, mode, card, text, border, muted_surface):
    palette = resolve_desktop_overlay_palette(mode, appearance={
        "palette": "custom", "accent": "#14b8a6", "background": "#e6d1be", "card": card,
        "foreground": text, "border": border, "mutedSurface": muted_surface,
        "warning": "#edb35f", "success": "#64bf8d", "destructive": "#bd4057",
        "primaryForeground": "#141414", "muted": "#957768", "radius": 6,
    })
    assert (palette.warning, palette.success, palette.destructive, palette.muted_text, palette.radius) == (
        (237, 179, 95), (100, 191, 141), (189, 64, 87), (149, 119, 104), 6,
    )
    geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), state="waiting_for_user")
    image = render_overlay_pill(geometry, palette, state="waiting_for_user")
    assert palette.surface == ImageColor.getrgb(card)
    assert palette.text == ImageColor.getrgb(text)
    assert palette.border == ImageColor.getrgb(border)
    assert label_colors["Continue Ctrl+Shift+Enter"] == (20, 20, 20, 255)
    x, y, width, height = geometry.stop
    assert image.getpixel((x + width // 2, y + height - 4))[:3] == pytest.approx(ImageColor.getrgb(muted_surface), abs=2)
    assert image.getpixel((x + width // 2, y + height - 1))[:3] == pytest.approx(ImageColor.getrgb(border), abs=8)


@pytest.mark.parametrize("name,accent", [("ocean", None), ("sakura", None), ("sunset", None), ("forest", None), ("custom", "#39ff14")])
def test_bright_dark_buttons_use_readable_dark_text(label_colors, name, accent):
    palette = resolve_desktop_overlay_palette("dark", accent, {"palette": name})
    geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), state="waiting_for_user")
    render_overlay_pill(geometry, palette, state="waiting_for_user")
    ink = label_colors["Continue Ctrl+Shift+Enter"][:3]

    def luminance(rgb):
        return sum(weight * (channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4)
                   for weight, channel in zip((0.2126, 0.7152, 0.0722), (value / 255 for value in rgb)))

    assert (luminance(palette.accent) + 0.05) / (luminance(ink) + 0.05) >= 4.5
