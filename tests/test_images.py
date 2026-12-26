"""Reading image files and picking them out of a folder."""

import numpy as np
import pytest
from PIL import Image

from splicetrail import ForensicsEngine
from splicetrail.images import as_rgb, find_images, load_image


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
