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


def _mirror_file(splice, image):
    Image.fromarray(np.ascontiguousarray(splice.donor[:, ::-1])).save(image)


class TestSkippedTargets:
    def test_clean_match_reports_none_skipped(self, splice, tmp_path):
        _indexed_bundle(splice, tmp_path)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded.match(splice.tampered).stats["skipped_targets"] == []

    def test_changed_target_is_reported(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path)
        _mirror_file(splice, image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        result = loaded.match(splice.tampered)
        assert result.stats["skipped_targets"] == [
            {"image_id": "donor", "reason": "hash_mismatch"}
        ]
        json.dumps(result.stats)  # stays serialisable

    def test_missing_target_is_reported(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path)
        image.unlink()
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded.match(splice.tampered).stats["skipped_targets"] == [
            {"image_id": "donor", "reason": "file_missing"}
        ]

    def test_thorough_reports_each_target_once(self, splice, tmp_path):
        image = _indexed_bundle(splice, tmp_path, thorough=True)
        _mirror_file(splice, image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded.match(splice.tampered).stats["skipped_targets"] == [
            {"image_id": "donor", "reason": "hash_mismatch"}
        ]

    def test_report_distinguishes_incomplete_search(self, splice, tmp_path):
        from splicetrail.report import build_report

        image = _indexed_bundle(splice, tmp_path)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        clean = build_report(result=loaded.match(splice.tampered), config=loaded.config)
        assert clean["result"]["all_targets_checked"] is True
        assert clean["result"]["skipped_targets"] == []

        _mirror_file(splice, image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        report = build_report(
            result=loaded.match(splice.tampered), config=loaded.config
        )
        assert report["result"]["all_targets_checked"] is False
        assert report["result"]["skipped_targets"] == [
            {"image_id": "donor", "reason": "hash_mismatch"}
        ]

    @pytest.mark.parametrize("command", ["search", "scan"])
    def test_cli_warns_when_targets_skipped(self, splice, tmp_path, command):
        from click.testing import CliRunner

        from splicetrail.cli import cli

        image = _indexed_bundle(splice, tmp_path)
        source = tmp_path / "source.png"
        Image.fromarray(splice.tampered).save(source)
        args = {
            "search": ["search", str(source), str(tmp_path / "bundle")],
            "scan": ["scan", str(tmp_path / "bundle"), str(source)],
        }[command]
        ok = CliRunner().invoke(cli, args)
        assert ok.exit_code == 0, ok.output
        assert "Warning" not in ok.output

        _mirror_file(splice, image)
        out = CliRunner().invoke(cli, args)
        assert out.exit_code == 0, out.output
        assert "Warning: 1 indexed target(s) could not be checked" in out.output
        assert "donor (hash_mismatch)" in out.output


class TestTargetsSnapshot:
    def test_snapshot_reads_captured_targets(self, splice, tmp_path):
        engine = ForensicsEngine()
        engine.index_target(splice.donor, "mem")
        engine.index_target(
            splice.donor, "gone", image_path=str(tmp_path / "missing.png")
        )
        engine._targets["gone"].levels = None  # as if loaded from a bundle
        snapshot = engine.targets_snapshot()
        engine.remove_target("mem")  # later changes don't affect it
        assert snapshot == [("mem", (96, 96), True), ("gone", (96, 96), False)]


class TestEviction:
    def test_index_target_records_evicted_ids(self, splice):
        from splicetrail import Config

        engine = ForensicsEngine(Config(max_targets=2))
        for image_id in ("a", "b"):
            engine.index_target(splice.donor, image_id)
            assert engine.last_evicted == []
        engine.index_target(splice.donor, "c")
        assert engine.last_evicted == ["a"]
        assert engine.target_ids == ["b", "c"]
        engine.remove_target("b")
        engine.index_target(splice.donor, "d")  # room again: nothing evicted
        assert engine.last_evicted == []


class TestLegacyThorough:
    def test_legacy_thorough_bundle_loads_and_warns_once(
        self, splice, tmp_path, caplog
    ):
        _indexed_bundle(splice, tmp_path, thorough=True)
        _make_legacy(tmp_path)
        _make_legacy(tmp_path, "bundle.rotated")
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        assert loaded._rotated._targets["donor"].sha256 is None
        with caplog.at_level(logging.WARNING, logger="splicetrail.engine"):
            assert loaded.match(splice.tampered).significant_regions
        notes = [r for r in caplog.records if "by hash" in r.getMessage()]
        assert len(notes) == 1


class TestResidual:
    def test_changed_target_without_candidates_is_not_listed(self, splice, tmp_path):
        # Documented residual: a changed file is noticed only when the search
        # needs its pixels. A source with nothing like the target never does.
        image = _indexed_bundle(splice, tmp_path)
        _mirror_file(splice, image)
        loaded = ForensicsEngine.load(str(tmp_path / "bundle"))
        flat = np.full((64, 64, 3), 128, dtype=np.uint8)
        assert loaded.match(flat).stats["skipped_targets"] == []


@pytest.mark.parametrize("config", [{}, {"thorough": True}])
@pytest.mark.parametrize("step", ["index", "file"])
def test_failed_indexing_leaves_the_id_free(
    splice, tmp_path, monkeypatch, config, step
):
    from splicetrail import Config
    from splicetrail.search.index import ANNIndex

    engine = ForensicsEngine(Config(max_targets=2, **config))
    engine.index_target(splice.tampered, "other")
    size = engine.index.size

    def out_of_memory(*args):
        raise MemoryError

    with monkeypatch.context() as patched:
        if step == "index":  # the vectors are in, then training runs out of memory
            patched.setattr(ANNIndex, "_train_ivfpq", out_of_memory)
            engine.index._trained, engine.index.train_size = False, 1
        else:
            patched.setattr("splicetrail.engine.sha256_file", out_of_memory)
        with pytest.raises(MemoryError):
            engine.index_target(splice.donor, "donor", image_path="donor.png")
    engine.index._trained = True
    assert engine.target_ids == engine.index.image_ids == ["other"]
    assert engine.index.size == engine.index._index.ntotal == size
    engine.index_target(splice.donor, "donor")
    assert engine.match(splice.tampered, target_ids=["donor"]).significant_regions
