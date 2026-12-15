"""Every option Flow's composer offers, with the locale-proof handle that selects it.

Handles are icon ligatures or locale-neutral tokens (``16:9``, ``x2``, ``720p``) and model
names, which Flow does not translate. Measured on flow.google.com on 2026-10-10.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class OptionError(ValueError):
    """A combination Flow does not offer."""


class ImageModel(Enum):
    NANO_BANANA_3 = "nano-banana-3"
    NANO_BANANA_2_1 = "nano-banana-2.1"
    NANO_BANANA_2_LITE = "nano-banana-2-lite"

    @property
    def label(self) -> str:
        return {
            ImageModel.NANO_BANANA_3: "Nano Banana 3",
            ImageModel.NANO_BANANA_2_1: "Nano Banana 2.1",
            ImageModel.NANO_BANANA_2_LITE: "Nano Banana 2 Lite",
        }[self]

    @property
    def resolutions(self) -> tuple[str, ...]:
        return ('1K', '2K') if self is ImageModel.NANO_BANANA_3 else ()

    @property
    def efforts(self) -> tuple[str, ...]:
        return ('low', 'medium', 'high') if self is not ImageModel.NANO_BANANA_2_LITE else ()


class VideoModel(Enum):
    OMNI_FLASH = "omni-flash"
    OMNI_FLASH_2 = "omni-flash-2"
    VEO_LITE = "veo-lite"
    VEO_FAST = "veo-fast"
    VEO_QUALITY = "veo-quality"

    @property
    def label(self) -> str:
        return {
            VideoModel.OMNI_FLASH: "Omni 1.1 Flash",
            VideoModel.OMNI_FLASH_2: "Omni 1.2 Flash",
            VideoModel.VEO_LITE: "Veo 3.1 - Lite",
            VideoModel.VEO_FAST: "Veo 3.1 - Fast",
            VideoModel.VEO_QUALITY: "Veo 3.1 - Quality",
        }[self]

    @property
    def has_length_and_resolution(self) -> bool:
        """Only Omni offers duration and resolution choices; Veo shows neither."""
        return self in (VideoModel.OMNI_FLASH, VideoModel.OMNI_FLASH_2)

    @property
    def duration_control(self) -> str:
        """1.1 renders fixed duration chips; 1.2 exposes a continuous 3-15 s slider."""
        return 'slider' if self is VideoModel.OMNI_FLASH_2 else 'radio'

    @property
    def duration_range(self) -> tuple[int, int] | None:
        return (3, 15) if self is VideoModel.OMNI_FLASH_2 else None

    @property
    def offered(self) -> bool:
        """Only Omni 1.2 is active in the public catalog; retain older IDs for history."""
        return self is VideoModel.OMNI_FLASH_2


class Aspect(Enum):
    LANDSCAPE = "16:9"
    LANDSCAPE_4_3 = "4:3"
    SQUARE = "1:1"
    PORTRAIT_3_4 = "3:4"
    PORTRAIT = "9:16"
    WIDE_BANNER = "8:1"
    PANORAMA = "4:1"
    CINEMA = "21:9"
    PHOTO = "3:2"
    PRINT = "5:4"
    SKYSCRAPER = "1:8"
    TALL_BANNER = "1:4"
    POSTER = "2:3"
    SOCIAL = "4:5"

    @property
    def icon(self) -> str | None:
        return {
            Aspect.LANDSCAPE: "crop_16_9",
            Aspect.LANDSCAPE_4_3: "crop_landscape",
            Aspect.SQUARE: "crop_square",
            Aspect.PORTRAIT_3_4: "crop_portrait",
            Aspect.PORTRAIT: "crop_9_16",
        }.get(self)


VIDEO_ASPECTS = (Aspect.LANDSCAPE, Aspect.PORTRAIT)


def image_models():
    return [{'id': model.value, 'label': model.label, 'aspects': [a.value for a in Aspect],
             'resolutions': list(model.resolutions), 'efforts': list(model.efforts)}
            for model in ImageModel]


class VideoMode(Enum):
    FRAMES = "frames"
    INGREDIENTS = "ingredients"

    @property
    def icon(self) -> str:
        return {VideoMode.FRAMES: "crop_free", VideoMode.INGREDIENTS: "chrome_extension"}[self]


RESOLUTIONS = ("360p", "720p")
DURATIONS = tuple(range(3, 16))
COUNTS = (1, 2, 3, 4)


def _parse_enum[E: Enum](kind: type[E], value: E | str) -> E:
    if isinstance(value, kind):
        return value
    text = str(value).strip().lower()
    for member in kind:
        if text in (str(member.value).lower(), member.name.lower()):
            return member
    choices = ", ".join(str(m.value) for m in kind)
    raise OptionError(f"unknown {kind.__name__} {value!r}; choose one of: {choices}")


@dataclass(frozen=True)
class ImageOptions:
    model: ImageModel = ImageModel.NANO_BANANA_2_1
    aspect: Aspect = Aspect.LANDSCAPE
    count: int = 1
    resolution: str | None = None
    effort: str | None = None

    @classmethod
    def build(
        cls,
        model: ImageModel | str = ImageModel.NANO_BANANA_2_1,
        aspect: Aspect | str = Aspect.LANDSCAPE,
        count: int = 1,
        *,
        resolution: str | None = None,
        effort: str | None = None,
    ) -> ImageOptions:
        if count not in COUNTS:
            raise OptionError(f"count must be one of {COUNTS}, got {count}")
        model = _parse_enum(ImageModel, model)
        if resolution is not None and resolution not in model.resolutions:
            raise OptionError(f'{model.label} does not support {resolution!r} image resolution')
        if effort is not None and effort not in model.efforts:
            raise OptionError(f'{model.label} does not support {effort!r} image thinking effort')
        if model is ImageModel.NANO_BANANA_3:
            resolution = resolution or '1K'
            effort = effort or 'medium'
        return cls(model, _parse_enum(Aspect, aspect), count, resolution, effort)


@dataclass(frozen=True)
class VideoOptions:
    model: VideoModel = VideoModel.OMNI_FLASH_2
    mode: VideoMode = VideoMode.FRAMES
    aspect: Aspect = Aspect.LANDSCAPE
    resolution: str | None = "720p"
    duration: int | None = 8
    count: int = 1

    @classmethod
    def build(
        cls,
        model: VideoModel | str = VideoModel.OMNI_FLASH_2,
        mode: VideoMode | str = VideoMode.FRAMES,
        aspect: Aspect | str = Aspect.LANDSCAPE,
        resolution: str | None = "720p",
        duration: int | None = 8,
        count: int = 1,
    ) -> VideoOptions:
        model_ = _parse_enum(VideoModel, model)
        if model_ is VideoModel.OMNI_FLASH:
            raise OptionError("当前 Flow 菜单未提供 Omni 1.1 Flash，请选择 Omni 1.2 Flash。")
        aspect_ = _parse_enum(Aspect, aspect)
        if aspect_ not in VIDEO_ASPECTS:
            raise OptionError(f"video aspect must be 16:9 or 9:16, got {aspect_.value}")
        if count not in COUNTS:
            raise OptionError(f"count must be one of {COUNTS}, got {count}")
        if model_.has_length_and_resolution:
            if resolution not in RESOLUTIONS:
                raise OptionError(f"resolution must be one of {RESOLUTIONS}, got {resolution}")
            span = model_.duration_range
            if span:
                if not isinstance(duration, int) or not span[0] <= duration <= span[1]:
                    raise OptionError(f"duration must be within {span[0]}..{span[1]} s for {model_.label}, got {duration}")
            elif duration not in (4, 6, 8, 10):
                raise OptionError(f"duration must be one of (4, 6, 8, 10) s, got {duration}")
        else:
            resolution, duration = None, None
        return cls(model_, _parse_enum(VideoMode, mode), aspect_, resolution, duration, count)


def duration_pattern(seconds: int) -> re.Pattern[str]:
    """Matches a duration radio in any locale ("8s", "8 sn.", "8 Sek.")."""
    return re.compile(rf"^\s*{seconds}(?!\d)")


def count_pattern(count: int) -> re.Pattern[str]:
    return re.compile(rf"^\s*x{count}\s*$")
