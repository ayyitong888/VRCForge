from PIL import Image, ImageDraw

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
