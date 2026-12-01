"""Relative-brightness contours for the live all-sky image."""

import base64
from functools import lru_cache
from io import BytesIO
import threading

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
import numpy as np
from PIL import Image, ImageFilter


_render_lock = threading.Lock()
CONTOUR_PERCENTILES = (25, 50, 75)
CONTOUR_COLORS = ("deepskyblue", "gold", "orangered")


@lru_cache(maxsize=2)
def render_allsky_contours(image_bytes):
    """Return a PNG data URL and relative brightness levels for a JPEG."""
    with Image.open(BytesIO(image_bytes)) as image:
        gray = image.convert("L")
    width, height = gray.size
    y, x = np.ogrid[:height, :width]
    mask = (((x - 0.52 * width) / (0.39 * width)) ** 2
            + ((y - 0.50 * height) / (0.39 * height)) ** 2 <= 1)
    if not mask.any():
        raise ValueError("A máscara não contém pixels.")

    median = np.asarray(gray.filter(ImageFilter.MedianFilter(5)), dtype=np.float32)
    low, high = np.percentile(median[mask], (2, 98))
    if high <= low:
        raise ValueError("Não há variação suficiente para ajustar o contraste.")

    contrast = np.clip((median - low) / (high - low), 0, 1)
    filtered = Image.fromarray(np.round(contrast * 255).astype(np.uint8))
    radius = max(1.0, min(height, width) * 0.01)
    smooth = np.asarray(filtered.filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32) / 255
    levels = np.percentile(smooth[mask], CONTOUR_PERCENTILES)
    if (len(np.unique(levels)) != len(CONTOUR_PERCENTILES)
            or levels[0] <= smooth[mask].min() or levels[-1] >= smooth[mask].max()):
        raise ValueError("Não há níveis distintos de contorno na imagem.")

    visible = np.clip((np.asarray(gray, dtype=np.float32) - low) / (high - low), 0, 1)
    with _render_lock:
        figure = Figure(figsize=(width / 100, height / 100), dpi=100, facecolor="black")
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_axes((0, 0, 1, 1), facecolor="black")
        axis.imshow(np.ma.masked_where(~mask, visible), cmap="gray", vmin=0, vmax=1)
        axis.contour(np.ma.masked_where(~mask, smooth), levels=levels,
                     colors=CONTOUR_COLORS, linewidths=1.1)
        axis.set_axis_off()
        output = BytesIO()
        canvas.print_png(output)
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii"), tuple(levels)
