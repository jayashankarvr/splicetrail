"""Reading image files and picking them out of a folder."""

import numpy as np
import pytest
from PIL import Image

from splicetrail import ForensicsEngine
from splicetrail.images import as_rgb, find_images, load_image
from splicetrail.report import _pixels_to_hash


def test_sixteen_bit_greyscale_keeps_its_tones(tmp_path):
    ramp = np.linspace(0, 65535, 256).astype(np.uint16)
    for suffix in ("png", "tif"):
        path = tmp_path / f"ramp.{suffix}"
        Image.fromarray(np.tile(ramp, (20, 1))).save(path)
        loaded = load_image(str(path))
        assert loaded.shape == (20, 256, 3) and loaded.dtype == np.uint8
        np.testing.assert_array_equal(loaded[0, :, 0], np.arange(256))


@pytest.mark.parametrize("dtype", [">u2", "<u2"])
def test_either_byte_order(dtype):
    pixels = np.array([[0, 257, 65535]], dtype=dtype)
    mode = "I;16B" if dtype == ">u2" else "I;16"
    image = Image.frombytes(mode, (3, 1), pixels.tobytes())
    assert as_rgb(image)[0, :, 0].tolist() == [0, 1, 255]


def test_other_deep_modes():
    # Mode I is how older Pillow versions open a 16-bit PNG.
    wide = Image.fromarray(np.array([[0, 257, 65535]], dtype=np.int32))
    assert as_rgb(wide)[0, :, 0].tolist() == [0, 1, 255]
    floats = Image.fromarray(np.array([[0.0, 0.5, 1.0]], dtype=np.float32))
    assert as_rgb(floats)[0, :, 0].tolist() == [0, 128, 255]
    with pytest.raises(ValueError):
        as_rgb(Image.fromarray(np.array([[0, 70000]], dtype=np.int32)))


def test_ordinary_modes_unchanged():
    rgb = np.random.RandomState(0).randint(0, 256, (8, 9, 3)).astype(np.uint8)
    for mode in ("RGB", "RGBA", "L", "P", "1"):
        image = Image.fromarray(rgb).convert(mode)
        np.testing.assert_array_equal(as_rgb(image), np.array(image.convert("RGB")))


def test_index_of_a_sixteen_bit_target_reloads(tmp_path):
    rng = np.random.RandomState(0)
    path = tmp_path / "scan.png"
    Image.fromarray(rng.randint(0, 65536, (80, 80)).astype(np.uint16)).save(path)
    engine = ForensicsEngine()
    engine.index_target(load_image(str(path)), "scan", image_path=str(path))
    engine.save(str(tmp_path / "idx"))
    loaded = ForensicsEngine.load(str(tmp_path / "idx"))
    result = loaded.match(load_image(str(path))[10:60, 10:60])
    assert result.significant_regions and not result.stats["skipped_targets"]


def test_find_images(tmp_path):
    names = ["a.jpeg", "b.JPG", "c.Png", "d.webp", "e.tiff", "f.png", "g.bmp"]
    for name in names + ["notes.txt", "sub/h.jpg", "sub/i.JPG"]:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).touch()
    (tmp_path / "folder.png").mkdir()

    def found(pattern=None):
        return [str(p.relative_to(tmp_path)) for p in find_images(tmp_path, pattern)]

    assert found() == names
    assert found("*.jpg, *.PNG") == ["b.JPG", "c.Png", "f.png"]
    assert found("sub/*.jpg") == ["sub/h.jpg", "sub/i.JPG"]
    assert len(found("**/*.jpg")) == 3


@pytest.mark.parametrize("bits", [8, 10, 12, 14, 16])
def test_copy_found_in_sixteen_bit_files_that_use_fewer_bits(tmp_path, bits):
    rng = np.random.RandomState(0)
    donor, questioned = rng.rand(100, 100), rng.rand(100, 100)
    questioned[20:60, 30:70] = donor[40:80, 10:50]
    paths = [str(tmp_path / f"{name}.png") for name in ("donor", "questioned")]
    for path, image in zip(paths, (donor, questioned)):
        Image.fromarray((image * (2**bits - 1)).astype(np.uint16)).save(path)
    engine = ForensicsEngine()
    engine.index_target(load_image(paths[0]), "donor", image_path=paths[0])
    engine.save(str(tmp_path / "idx"))
    loaded = ForensicsEngine.load(str(tmp_path / "idx"))
    assert loaded.match(load_image(paths[1])).significant_regions


def test_hashing_keeps_the_sixteen_bit_scale(tmp_path):
    # PDQ's quality gate has to see that this frame is nearly black.
    path = str(tmp_path / "dark.png")
    Image.fromarray(np.array([[0, 257, 1023]], dtype=np.uint16)).save(path)
    assert load_image(path, fit_depth=False)[0, :, 0].tolist() == [0, 1, 4]
    assert load_image(path)[0, :, 0].tolist() == [0, 64, 255]


@pytest.mark.parametrize(
    "pixels, expected",
    [
        ([0.0, 0.5, 1.02], [0, 128, 255]),
        ([-0.01, 0.5, 1.0], [0, 128, 255]),
        ([-3.0, 100.0, 255.4], [0, 100, 255]),
        ([0.0, 32768.0, 65535.0], [0, 128, 255]),
        ([0.0, 511.5, 1023.0], [0, 128, 255]),
    ],
)
def test_float_files_may_overshoot_a_little(pixels, expected):
    image = Image.fromarray(np.array([pixels], dtype=np.float32))
    assert as_rgb(image)[0, :, 0].tolist() == expected


@pytest.mark.parametrize(
    "pixels", [[-0.5, 1.0], [0.0, 1.2], [0.0, 90000.0], [0.0, np.nan]]
)
def test_float_files_with_no_clear_scale_are_refused(pixels):
    with pytest.raises(ValueError):
        as_rgb(Image.fromarray(np.array([pixels], dtype=np.float32)))


@pytest.mark.parametrize("mode", ["L", "I;16", "F", "RGB", "RGBA", "CMYK"])
def test_rotated_tiff_is_read_turned(tmp_path, mode):
    # Pillow turns TIFFs while decoding. Opened by name, 13 scrambles uncompressed
    # ones; 9.x gives the old size until the pixels are loaded.
    channels = {"RGB": (3,), "RGBA": (4,), "CMYK": (4,)}.get(mode, ())
    dtype = {"I;16": np.uint16, "F": np.float32}.get(mode, np.uint8)
    stored = np.random.RandomState(0).randint(0, 256, (20, 40, *channels))
    stored = stored.astype(dtype) * (200 if mode == "I;16" else 1)

    def save(name, pixels, **options):
        kwargs = {"mode": "CMYK"} if mode == "CMYK" else {}
        path = str(tmp_path / name)
        Image.fromarray(pixels, **kwargs).save(path, **options)
        return path

    turned = save("turned.tif", stored, tiffinfo={0x0112: 6})
    plain = save("plain.tif", np.rot90(stored, -1).copy())
    pixels = load_image(turned)
    np.testing.assert_array_equal(pixels, load_image(plain))
    np.testing.assert_array_equal(
        _pixels_to_hash(turned, pixels), load_image(plain, fit_depth=False)
    )


def test_unreadable_file_is_named_in_the_error(tmp_path):
    path = tmp_path / "notes.png"
    path.write_text("not an image")
    with pytest.raises(OSError, match="cannot identify image file '.*notes.png'"):
        load_image(str(path))
