"""A saved index must notice when a target's image file no longer is the indexed image."""

import hashlib
import json
import logging

import numpy as np
import pytest
from PIL import Image

from splicetrail import ForensicsEngine
from splicetrail.bench.synthetic import make_recolored_splice


@pytest.fixture(scope="module")
def splice():
    return make_recolored_splice(seed=0, image_size=96, fragment_size=24)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _indexed_bundle(splice, tmp_path, **config):
    from splicetrail import Config

    image = tmp_path / "donor.png"
    Image.fromarray(splice.donor).save(image)
    engine = ForensicsEngine(Config(**config) if config else None)
    engine.index_target(splice.donor, "donor", image_path=str(image))
    engine.save(str(tmp_path / "bundle"))
    return image


def _make_legacy(tmp_path, name="bundle"):
    """Rewrite a bundle the way 0.3.x stored it: version 1, no hash column."""
    meta = tmp_path / f"{name}.engine.json"
    state = json.loads(meta.read_text())
    state["version"] = 1
    state["targets"] = [row[:5] for row in state["targets"]]
    meta.write_text(json.dumps(state))


class TestContentHash:
    def test_hash_recorded_and_saved(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path)
        state = json.loads((tmp_path / "bundle.engine.json").read_text())
        assert state["targets"][0][5] == _sha(image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded._targets["donor"].sha256 == _sha(image)

    def test_in_memory_target_has_no_hash(self, splice):
        engine = ForensicsEngine()
        engine.index_target(splice.donor, "donor")
        assert engine._targets["donor"].sha256 is None

    def test_mirrored_file_with_same_patch_count_is_skipped(
        self, splice, tmp_path, caplog
    ):
        image = _indexed_bundle(splice, tmp_path)
        intact = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert intact.match(splice.tampered).significant_regions

        # Same pixels mirrored: same patch count, so the old check passed it.
        Image.fromarray(np.ascontiguousarray(splice.donor[:, ::-1])).save(image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        with caplog.at_level(logging.WARNING, logger="splicetrail.engine"):
            assert loaded._load_target("donor") is None
        assert "donor" in caplog.text and "re-index" in caplog.text

    def test_hash_survives_load_match_save(self, splice, tmp_path):
        # The API reloads, matches and re-saves on every /index.
        image = _indexed_bundle(splice, tmp_path)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded.match(splice.tampered).significant_regions
        loaded.save(str(tmp_path / "again"))
        again = ForensicsEngine.load(str(tmp_path / "again"))
        assert again._targets["donor"].sha256 == _sha(image)

    def test_hash_survives_rebase(self, splice, tmp_path):
        image = tmp_path / "images" / "donor.png"
        image.parent.mkdir()
        Image.fromarray(splice.donor).save(image)
        engine = ForensicsEngine()
        engine.index_target(splice.donor, "donor", image_path=str(image))
        engine.save(str(tmp_path / "bundle"), image_root=str(image.parent))
        moved = tmp_path / "moved"
        image.parent.rename(moved)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        loaded.rebase_images(str(moved))
        assert loaded._targets["donor"].sha256 == _sha(moved / "donor.png")
        assert loaded.match(splice.tampered).significant_regions

    def test_unreadable_file_is_skipped_not_raised(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path)
        _make_legacy(tmp_path)  # no hash: decoding is what fails
        image.write_bytes(b"not an image")
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        result = loaded.match(splice.tampered)
        assert not result.significant_regions

    def test_thorough_rotation_index_keeps_hash(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path, thorough=True)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded._rotated is not None
        assert loaded._rotated._targets["donor"].sha256 == _sha(image)
        Image.fromarray(np.ascontiguousarray(splice.donor[:, ::-1])).save(image)
        again = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert again._load_target("donor") is None
        assert again._rotated._load_target("donor") is None


class TestLegacyBundle:
    def test_bundle_without_hash_still_loads_and_matches(
        self, splice, tmp_path, caplog
    ):
        _indexed_bundle(splice, tmp_path)
        _make_legacy(tmp_path)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded._targets["donor"].sha256 is None
        with caplog.at_level(logging.WARNING, logger="splicetrail.engine"):
            assert loaded.match(splice.tampered).significant_regions
            loaded._targets["donor"].levels = None  # force a second reload
            loaded.match(splice.tampered)
        notes = [r for r in caplog.records if "by hash" in r.getMessage()]
        assert len(notes) == 1 and "donor" in notes[0].getMessage()

    def test_legacy_count_check_still_applies(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path)
        _make_legacy(tmp_path)
        Image.fromarray(np.zeros_like(splice.donor) + 128).save(image)  # flat
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded._load_target("donor") is None
