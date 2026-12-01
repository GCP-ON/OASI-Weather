"""Relative-brightness contours for the live all-sky image."""

import base64
from functools import lru_cache
from io import BytesIO
import threading

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
import numpy as np
from PIL import Image, ImageFilter


_render_lock = threading.Lock()
CONTOUR_PERCENTILES = (25, 50, 75)
CONTOUR_COLORS = ("deepskyblue", "gold", "orangered")


@lru_cache(maxsize=2)
def _prepare_allsky_image(image_bytes):
    with Image.open(BytesIO(image_bytes)) as image:
        rgb = np.asarray(image.convert("RGB"), dtype=np.float32)
        gray = image.convert("L")
    width, height = gray.size
    y, x = np.ogrid[:height, :width]
    mask = (((x - 0.52 * width) / (0.39 * width)) ** 2
            + ((y - 0.50 * height) / (0.39 * height)) ** 2 <= 1)
    if not mask.any():
        raise ValueError("A máscara não contém pixels.")

    low, high = np.percentile(np.asarray(gray), (0.1, 99.9))
    if high <= low:
        raise ValueError("Não há variação suficiente para ajustar o contraste.")

    visible = np.clip((rgb - low) / (high - low), 0, 1)
    return Image.fromarray(np.round(visible * 255).astype(np.uint8)), gray, mask


def _png_data_url(image):
    output = BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


@lru_cache(maxsize=2)
def render_allsky_image(image_bytes):
    """Return the full image normalized with robust contrast limits."""
    visible, _, _ = _prepare_allsky_image(image_bytes)
    return _png_data_url(visible)


@lru_cache(maxsize=2)
def render_allsky_contours(image_bytes):
    """Return the adjusted image with contour lines and their legend."""
    visible, gray, mask = _prepare_allsky_image(image_bytes)
    width, height = gray.size
    radius = max(1.0, min(height, width) * 0.01)
    smooth = np.asarray(
        gray.filter(ImageFilter.MedianFilter(5)).filter(ImageFilter.GaussianBlur(radius)),
        dtype=np.float32,
    ) / 255
    levels = np.percentile(smooth[mask], CONTOUR_PERCENTILES)
    if (len(np.unique(levels)) != len(CONTOUR_PERCENTILES)
            or levels[0] <= smooth[mask].min() or levels[-1] >= smooth[mask].max()):
        raise ValueError("Não há níveis distintos de contorno na imagem.")

    with _render_lock:
        figure = Figure(figsize=(width / 100, height / 100), dpi=100, facecolor="none")
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_axes((0, 0, 1, 1), facecolor="none")
        axis.set_xlim(-0.5, width - 0.5)
        axis.set_ylim(height - 0.5, -0.5)
        axis.set_aspect("equal")
        scale = width / 600
        axis.contour(np.ma.masked_where(~mask, smooth), levels=levels,
                     colors=CONTOUR_COLORS, linewidths=1.1 * scale)
        handles = [Line2D([0], [0], color=color, linewidth=1.1 * scale) for color in CONTOUR_COLORS]
        axis.legend(handles, [f"P{p} — {v:.2f}" for p, v in zip(CONTOUR_PERCENTILES, levels)],
                    title="Brilho relativo", loc="lower right", fontsize=8.33 * scale,
                    title_fontsize=10 * scale)
        axis.set_axis_off()
        output = BytesIO()
        canvas.print_png(output)
    with Image.open(BytesIO(output.getvalue())) as overlay:
        rendered = Image.alpha_composite(visible.convert("RGBA"), overlay.convert("RGBA"))
    return _png_data_url(rendered), tuple(levels)
