"""Tests for CLI parameter validation."""

import json

import click
import numpy as np
import pytest
from click.testing import CliRunner
from PIL import Image

from splicetrail import Config, ForensicsEngine
from splicetrail.cli import build_config, cli, validate_params


class TestValidateParams:
    def test_accepts_full_patch_size_range(self):
        for ps in (3, 4, 8, 12, 16):
            validate_params(0.5, ps, 2.5)  # should not raise

    def test_rejects_patch_size_out_of_range(self):
        for ps in (2, 17, 32):
            with pytest.raises(click.BadParameter, match="between 3 and 16"):
                validate_params(0.5, ps, 2.5)

    def test_rejects_bad_threshold(self):
        with pytest.raises(click.BadParameter, match="threshold"):
            validate_params(1.5, 3, 2.5)

    def test_rejects_negative_entropy(self):
        with pytest.raises(click.BadParameter, match="entropy"):
            validate_params(0.5, 3, -1.0)

    def test_none_means_config_default(self):
        validate_params(None, None, 0.0)
        config = build_config(None, None, 0.0)
        assert config.entropy_threshold is None

    def test_build_config_rejects_unreachable_entropy(self):
        with pytest.raises(click.BadParameter, match="nothing would pass"):
            build_config(None, 3, 3.0)

    def test_entropy_env_not_overridden_when_flag_absent(self, monkeypatch):
        monkeypatch.setenv("SPLICETRAIL_ENTROPY_THRESHOLD", "1.5")
        assert build_config(None, None, None).entropy_threshold == 1.5
        # an explicit -e 0 still disables it
        assert build_config(None, None, 0.0).entropy_threshold is None


class TestFilesAreHandledSafely:
    """Nothing skipped in silence, and never an input image overwritten."""

    @pytest.fixture
    def folder(self, tmp_path):
        rng = np.random.RandomState(0)
        for name in ("a.jpeg", "b.JPG", "c.webp", "d.png"):
            pixels = rng.randint(3, 252, (40, 40, 3)).astype(np.uint8)
            Image.fromarray(pixels).save(tmp_path / name)
        return tmp_path

    def test_index_and_provenance_take_every_image_type(self, folder):
        result = CliRunner().invoke(
            cli, ["index", str(folder), "-o", str(folder / "i")]
        )
        assert result.exit_code == 0 and "Found 4 images" in result.output
        result = CliRunner().invoke(cli, ["provenance", str(folder)])
        assert result.exit_code == 0 and "among 4 image(s)" in result.output

    @pytest.mark.parametrize("option", ["-o", "--json", "--html"])
    def test_match_wont_overwrite_an_input(self, folder, option):
        source, target = str(folder / "d.png"), str(folder / "a.jpeg")
        before = (folder / "d.png").read_bytes()
        result = CliRunner().invoke(cli, ["match", source, target, option, source])
        assert result.exit_code != 0 and "is the input image" in result.output
        assert (folder / "d.png").read_bytes() == before

    def test_one_bad_file_doesnt_stop_a_batch(self, folder):
        CliRunner().invoke(cli, ["index", str(folder), "-o", str(folder / "i")])
        (folder / "bad.png").write_bytes(b"not an image")
        good, bad = str(folder / "d.png"), str(folder / "bad.png")

        result = CliRunner().invoke(cli, ["scan", str(folder / "i"), bad, good])
        assert result.exit_code == 1
        assert f"{good}: " in result.output and "1 of 2 image(s)" in result.output

        links = folder / "links.json"
        result = CliRunner().invoke(
            cli, ["provenance", str(folder), "--json", str(links)]
        )
        assert result.exit_code == 1 and links.exists()
        assert (
            "among 4 image(s)" in result.output and "1 of 5 image(s)" in result.output
        )


@pytest.mark.parametrize("thorough", [False, True])
def test_search_warns_about_an_index_thinned_by_an_older_version(tmp_path, thorough):
    pixels = np.random.RandomState(0).randint(3, 252, (60, 60, 3)).astype(np.uint8)
    image, index = str(tmp_path / "a.png"), str(tmp_path / "idx")
    Image.fromarray(pixels).save(image)
    engine = ForensicsEngine(Config(stride=2, thorough=thorough))
    engine.index_target(pixels, "a", image_path=image)
    engine.save(index)
    for args in (["search", image, index], ["scan", index, image]):
        assert "Re-index" not in CliRunner().invoke(cli, args).output

    # 0.4.0 thinned the index as well and didn't record a stride of its own.
    bundles = sorted(tmp_path.glob("idx*.engine.json"))
    assert len(bundles) == (2 if thorough else 1)
    for bundle in bundles:
        state = json.loads(bundle.read_text())
        del state["index_stride"]
        bundle.write_text(json.dumps(state))
    for args in (["search", image, index], ["scan", index, image]):
        assert "Re-index the images" in CliRunner().invoke(cli, args).output


def _textures(folder, *names):
    pixels = np.random.RandomState(0).randint(3, 252, (60, 60, 3)).astype(np.uint8)
    for name in names:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(pixels).save(folder / name)


def test_index_wants_a_directory(tmp_path):
    _textures(tmp_path, "a.png")
    result = CliRunner().invoke(cli, ["index", str(tmp_path / "a.png")])
    assert result.exit_code == 2 and "is a file" in result.output


def test_provenance_with_equal_names_in_different_folders(tmp_path):
    _textures(tmp_path, "x/a.png", "y/a.png")
    result = CliRunner().invoke(cli, ["provenance", str(tmp_path), "-p", "*/a.png"])
    assert result.exit_code == 0, result.output
    assert "x/a.png <-> y/a.png" in result.output
