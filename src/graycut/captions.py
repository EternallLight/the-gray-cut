from __future__ import annotations

from .export_srt import SubtitleStyle, caption_cues

LOOKS = (
    {"id": "punch", "name": "Punch", "font": "Avenir Next", "weight": 800, "size": 0.068,
     "fill": "#FFFFFF", "outline": {"color": "#000000", "width": 0.14},
     "shadow": {"color": "#00000080", "blur": 0.10, "y": 0.04}, "box": None,
     "spoken_color": "#FFD60A", "spoken_scale": 1.12, "capitals": True,
     "line_length": 16, "line_count": 2, "lower_y": 0.70},
    {"id": "boxed", "name": "Boxed", "font": "Helvetica Neue", "weight": 700, "size": 0.056,
     "fill": "#FFFFFF", "outline": None, "shadow": None,
     "box": {"color": "#000000B8", "padding": 0.30, "radius": 0.22},
     "spoken_color": "#5AC8FA", "spoken_scale": 1.0, "capitals": False,
     "line_length": 24, "line_count": 2, "lower_y": 0.72},
    {"id": "clean", "name": "Clean", "font": "Avenir Next", "weight": 600, "size": 0.060,
     "fill": "#FFFFFFB8", "outline": None, "shadow": {"color": "#000000BF", "blur": 0.18, "y": 0.05}, "box": None,
     "spoken_color": "#FFFFFF", "spoken_scale": 1.0, "capitals": False,
     "line_length": 30, "line_count": 1, "lower_y": 0.74},
)
DEFAULT_LOOK = "punch"
STYLES = ("default", *(item["id"] for item in LOOKS))


def look(style: str) -> dict:
    by_id = {item["id"]: item for item in LOOKS}
    return by_id.get(style, by_id[DEFAULT_LOOK])


def subtitle_style(item: dict) -> SubtitleStyle:
    return SubtitleStyle(max_chars=item["line_length"], lines=item["line_count"])


def captions_wire(setting: dict, segments, by_asset) -> dict | None:
    if not setting["on"]:
        return None
    item = look(setting["style"])
    return {"style": setting["style"], "look": item, "cues": caption_cues(segments, by_asset, subtitle_style(item))}
