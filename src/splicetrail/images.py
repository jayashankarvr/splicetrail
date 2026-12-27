"""Reading image files into 8-bit RGB, the same way everywhere."""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union

import numpy as np
from PIL import Image, UnidentifiedImageError

# What a folder scan picks up; the REST API accepts the same formats.
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")
_ORIENTATION = 0x0112  # EXIF tag; ExifTags has no name for it in Pillow 9.1


def to_uint8(image: np.ndarray) -> np.ndarray:
    """Convert to uint8 without changing the picture's brightness scale.

    PDQ's quality score is absolute, so stretching a dark frame to full range
    would let it past the quality gate. Floats are read as 0..1 when nothing
    exceeds 1, else as 0..255; uint16 as 0..65535; other integers and bool
    as 0..255. Anything outside those ranges is refused rather than guessed.
    """
    if image.dtype == bool:
        return image.astype(np.uint8) * 255
    if image.dtype == np.uint16:
        return ((image.astype(np.uint32) + 128) // 257).astype(np.uint8)
    if np.issubdtype(image.dtype, np.integer):
        if image.size and (image.min() < 0 or image.max() > 255):
            raise ValueError(
                "integer pixels must be within 0..255 (or use uint8/uint16)"
            )
        return image.astype(np.uint8)
    if not np.issubdtype(image.dtype, np.floating):
        raise ValueError(f"unsupported pixel type {image.dtype}")
    if image.size and not np.isfinite(image).all():
        raise ValueError("pixel values must be finite")
    low, top = (image.min(), image.max()) if image.size else (0.0, 0.0)
    if low < 0 or top > 255:
        raise ValueError("float pixels must be within 0..1 or 0..255")
    scale = np.float32(255.0 if top <= 1.0 else 1.0)
    return np.asarray(
        np.rint(image.astype(np.float32, copy=False) * scale).astype(np.uint8)
    )


def _fit_depth(grey: np.ndarray) -> np.ndarray:
    """uint8 from uint16, scaled by the fewest bits (8, 10, ... 16) that hold the maximum.

    Scanners and cameras store 10 and 12-bit data in 16-bit files. Read as
    0..65535 those keep a handful of grey levels, too few to match anything.
    """
    peak = int(grey.max()) if grey.size else 0
    top = next(t for t in (2**bits - 1 for bits in (8, 10, 12, 14, 16)) if peak <= t)
    scaled = (grey.astype(np.uint32) * 255 + top // 2) // top
    return np.asarray(scaled.astype(np.uint8))


def _float_grey(grey: np.ndarray) -> np.ndarray:
    """uint8, or uint16 for 16-bit data, from a float image file.

    Resampling and denoising overshoot, so up to 5% outside 0..1, 0..255 or
    0..65535 is clipped. Further out the scale would be a guess.
    """
    if grey.size and not np.isfinite(grey).all():
        raise ValueError("pixel values must be finite")
    low, top = (float(grey.min()), float(grey.max())) if grey.size else (0.0, 0.0)
    for full in (1, 255, 65535):
        if top <= 1.05 * full:
            break
    if top > 1.05 * full or low < -0.05 * full:
        raise ValueError("float pixels must be within 0..1, 0..255 or 0..65535")
    if 1.05 < top <= 8:  # HDR data, say; as 0..255 it would be black
        raise ValueError(
            f"float pixels go up to {top:.3g}, which is neither 0..1 nor 0..255"
        )
    grey = np.clip(grey, 0, full)
    if full == 65535:
        return np.asarray(np.rint(grey).astype(np.uint16))
    return np.asarray(np.rint(grey * np.float32(255 // full)).astype(np.uint8))


def as_rgb(image: Image.Image, fit_depth: bool = True) -> np.ndarray:
    """(H, W, 3) uint8 pixels of an opened image.

    Pillow's own conversion clips 16-bit and float greyscale at 255, which
    turns an ordinary 16-bit scan white, so those are scaled here instead.
    ``fit_depth=False`` reads 16-bit files as 0..65535 whatever range they use;
    hashing needs that, see ``to_uint8``.
    """
    image.load()  # turns a TIFF with a rotation tag; Pillow 9 has its old size until then
    if image.mode.startswith("I") or image.mode == "F":
        grey = np.asarray(image)
        if image.mode.startswith("I;16"):
            grey = grey.astype(np.uint16)  # drops a big-endian byte order
        elif image.mode == "I" and grey.size and grey.max() > 255:
            # Older Pillow versions open 16-bit PNGs in this 32-bit mode.
            if grey.min() < 0 or grey.max() > 65535:
                raise ValueError("32-bit integer images aren't supported")
            grey = grey.astype(np.uint16)
        elif image.mode == "F":
            grey = _float_grey(grey)
        fit = fit_depth and grey.dtype == np.uint16
        pixels = _fit_depth(grey) if fit else to_uint8(grey)
        return np.repeat(pixels[..., None], 3, axis=2)
    return np.array(image.convert("RGB"))


def load_image(path: str, fit_depth: bool = True) -> np.ndarray:
    """Load an image file as an RGB uint8 array; ``fit_depth`` as in ``as_rgb``."""
    return load_with_rotation(path, fit_depth)[0]


def load_with_rotation(
    path: str, fit_depth: bool = True
) -> Tuple[np.ndarray, Optional[int]]:
    """``load_image`` plus the file's ``rotation_tag``."""
    # Not Image.open(path): given a name, Pillow 13 maps uncompressed TIFFs into
    # memory and scrambles the ones with a rotation tag.
    with open(path, "rb") as f:
        try:
            image = Image.open(f)
        except UnidentifiedImageError:  # its message names the file object
            raise UnidentifiedImageError(
                f"cannot identify image file {str(path)!r}"
            ) from None
        with image:
            return as_rgb(image, fit_depth), rotation_tag(image)


def rotation_tag(image: Image.Image) -> Optional[int]:
    """The EXIF orientation (2..8) a viewer would apply to these pixels, else None.

    SpliceTrail reads pixels as stored and only warns about the tag: turning them
    would put them out of step with the indexes people already have.
    """
    # Pillow turns TIFFs itself while decoding, and older versions leave the tag in.
    if image.format == "TIFF":
        return None
    try:
        tag = image.getexif().get(_ORIENTATION)
    except Exception:  # damaged EXIF raises all sorts, and the pixels are fine
        return None
    return tag if isinstance(tag, int) and 2 <= tag <= 8 else None


def rotation_warning(names: Sequence[str]) -> str:
    """One line about images whose rotation tag isn't applied, naming a few."""
    shown = ", ".join(names[:3])
    if len(names) > 3:
        shown += f" and {len(names) - 3} more"
    count = "1 image has" if len(names) == 1 else f"{len(names)} images have"
    return (
        f"{count} an EXIF rotation tag, which isn't applied: {shown}. Pixels are read "
        "as stored, so copies can be missed and coordinates are for the unturned "
        "image. Save such images with the rotation applied, then index and match again."
    )


def find_images(
    directory: Union[str, Path], pattern: Optional[str] = None
) -> List[Path]:
    """Image files in ``directory``, sorted; upper and lower case are the same.

    ``pattern`` is a comma-separated list of globs (``*.jpg,scans/*.tif``).
    Without one, every file with a suffix in ``IMAGE_SUFFIXES`` counts.
    """
    root = Path(directory)
    if pattern is None:
        return sorted(
            p
            for p in root.iterdir()
            if p.suffix.lower() in IMAGE_SUFFIXES and p.is_file()
        )
    found = set()
    for glob in filter(None, (g.strip() for g in pattern.split(","))):
        folder, _, name = glob.rpartition("/")
        for p in root.glob(f"{folder}/*" if folder else "*"):
            if fnmatchcase(p.name.lower(), name.lower()) and p.is_file():
                found.add(p)
    return sorted(found)
