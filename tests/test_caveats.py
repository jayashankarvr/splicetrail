"""What every output says about a result, and the warning for unapplied rotation tags."""

import io
import json

import numpy as np
import pytest
from click.testing import CliRunner
from PIL import Image

from splicetrail import Config
from splicetrail.bench.synthetic import make_negative_pair, make_recolored_splice
from splicetrail.cli import cli
from splicetrail.images import load_image
from splicetrail.verification import coherence
from splicetrail.verification.coherence import CoherentRegion

ORIENTATION = 0x0112


def _region(log10_nfa, max_log10_nfa=0.0, rival=None):
    return CoherentRegion(
        offset=(0, 0),
        matches=[],
        source_bbox=(1, 2, 3, 3),
        target_bbox=(1, 2, 3, 3),
        confidence=0.5,
        image_id="t",
        log10_nfa=log10_nfa,
        max_log10_nfa=max_log10_nfa,
        rival_log10_nfa=rival,
    )


def _save(path, pixels, tag=None):
    """Write an image, with an orientation tag if given, and check the tag is there."""
    extra = {}
    if tag is not None and str(path).endswith((".tif", ".tiff")):
        extra["tiffinfo"] = {ORIENTATION: tag}
    elif tag is not None:
        exif = Image.Exif()
        exif[ORIENTATION] = tag
        extra["exif"] = exif.tobytes()
    if str(path).endswith((".jpg", ".jpeg")):
        extra["quality"] = 95
    Image.fromarray(pixels).save(path, **extra)
    with Image.open(path) as image:
        assert image.getexif().get(ORIENTATION) == tag
    return str(path)


@pytest.fixture(scope="module")
def splice():
    return make_recolored_splice(seed=0, image_size=96, fragment_size=24)


@pytest.fixture
def pair(tmp_path, splice):
    """An edited image and its donor."""
    folder = tmp_path / "pair"
    folder.mkdir()
    return (
        _save(folder / "edited.png", splice.tampered),
        _save(folder / "donor.png", splice.donor),
    )


@pytest.fixture
def unrelated(tmp_path):
    sample = make_negative_pair(seed=300)
    folder = tmp_path / "unrelated"
    folder.mkdir()
    return (
        _save(folder / "a.png", sample.tampered),
        _save(folder / "b.png", sample.donor),
    )


def _run(*args):
    result = CliRunner().invoke(cli, [str(a) for a in args])
    assert result.exit_code == 0, result.output
    assert "copied region" not in result.output.lower()
    return result.output


def test_candidate_is_a_significant_region_above_one_in_a_thousand():
    assert _region(-2.9).candidate and _region(-0.1).candidate
    assert not _region(-3.0).candidate and not _region(-20.0).candidate
    # Not significant, so not reported at all.
    assert not _region(0.5).candidate and not _region(None).candidate
    assert not _region(-2.5, max_log10_nfa=-4.0).candidate


class TestCommandLine:
    def _every_command(self, tmp_path, images):
        source, target = images
        folder, index = tmp_path / images[0].rsplit("/", 2)[1], tmp_path / "idx"
        yield _run("match", source, target)
        only = target.rsplit("/", 1)[1]
        _run("index", folder, "-o", index, "-p", only)
        yield _run("search", source, index)
        yield _run("scan", index, source)
        yield _run("provenance", folder)

    def test_a_match_comes_with_its_caveat(self, tmp_path, pair):
        from splicetrail.report import MATCH_CAVEAT

        for output in self._every_command(tmp_path, pair):
            assert MATCH_CAVEAT in output and "(candidate)" not in output

    def test_nothing_found_comes_with_its_caveat(self, tmp_path, unrelated):
        from splicetrail.report import MATCH_CAVEAT, NO_MATCH_CAVEAT

        for output in self._every_command(tmp_path, unrelated):
            assert NO_MATCH_CAVEAT in output and MATCH_CAVEAT not in output

    def test_candidates_are_marked(self, tmp_path, pair, monkeypatch):
        monkeypatch.setattr(coherence, "CANDIDATE_LOG10_NFA", -1e9)
        for output in self._every_command(tmp_path, pair):
            assert "(candidate)" in output

    def test_provenance_json_stays_a_list(self, tmp_path, pair):
        links = tmp_path / "links.json"
        _run("provenance", tmp_path / "pair", "--json", links)
        data = json.loads(links.read_text())
        assert isinstance(data, list)
        assert [r["candidate"] for r in data[0]["regions"]] == [False]


class TestReport:
    def _report(self, regions):
        from splicetrail.engine import MatchResult
        from splicetrail.report import build_report

        result = MatchResult(
            matches=[],
            best_match=None,
            heatmap=None,
            coherent_regions=regions,
            stats={},
        )
        return build_report(result=result, config=Config(), compute_cues=False)

    def test_json_has_caveats_and_candidates(self):
        from splicetrail.report import MATCH_CAVEAT, NO_MATCH_CAVEAT

        report = self._report([_region(-8.0), _region(-1.0), _region(2.0)])
        assert report["schema_version"] == "2.5"
        assert report["caveats"] == [MATCH_CAVEAT]
        regions = report["result"]["coherent_regions"]
        assert [r["candidate"] for r in regions] == [False, True, False]
        assert self._report([])["caveats"] == [NO_MATCH_CAVEAT]
        # Regions, but none significant: nothing was found.
        assert self._report([_region(2.0)])["caveats"] == [NO_MATCH_CAVEAT]

    @pytest.mark.parametrize("old", [False, True])
    def test_html(self, old):
        from splicetrail.report import MATCH_CAVEAT, NO_MATCH_CAVEAT
        from splicetrail.visual import render_html

        blank = np.zeros((16, 16, 3), np.uint8)
        for regions, caveat in (
            ([_region(-8.0), _region(-1.0)], MATCH_CAVEAT),
            ([], NO_MATCH_CAVEAT),
        ):
            report = self._report(regions)
            if old:  # as written before schema 2.4
                report["schema_version"] = "2.3"
                del report["caveats"]
                for region in report["result"]["coherent_regions"]:
                    del region["candidate"], region["repeated"]
            page = render_html(report, blank, blank)
            text = page.lower()
            for claim in ("copied region", "copied-region", "strongest", "no copy"):
                assert claim not in text
            assert "expected by chance" not in text
            assert page.count(caveat) == 1
            # Right under the verdict, ahead of the pictures.
            assert page.index('<p class="verdict') < page.index(caveat)
            assert page.index(caveat) < page.index('<div class="figs">')
            assert page.count("(candidate)") == (1 if regions else 0)
            assert "--ok" not in page  # nothing found isn't a clean bill


class TestRepeatedContent:
    def test_only_a_significant_region_can_be_repeated(self):
        assert _region(-8.0, rival=2.0).repeated
        assert not _region(-8.0, rival=-4.0).repeated
        assert not _region(1.0, rival=2.0).repeated
        assert not _region(-8.0).repeated  # copy-move: no second score
        assert _region(-8.0, rival=-1.0, max_log10_nfa=-3.0).repeated

    def test_more_hypotheses_raise_both_scores(self):
        region = _region(-8.0, rival=-0.2)
        region.n_tests = 10.0
        region.scale_tests(2.0)
        assert region.n_tests == 20.0
        assert region.log10_nfa == pytest.approx(-8 + np.log10(2))
        assert region.rival_log10_nfa == pytest.approx(-0.2 + np.log10(2))
        assert region.repeated

    def test_report_and_page_keep_the_region_and_say_so(self):
        from splicetrail.report import REPEATED_CAVEAT, REPEATED_LABEL
        from splicetrail.visual import render_html

        report = TestReport()._report([_region(-8.0, rival=2.0), _region(-7.0)])
        assert report["result"]["detected"]
        first, second = report["result"]["coherent_regions"]
        assert first["repeated"] and first["significant"]
        assert first["rival_log10_nfa"] == 2.0
        assert not second["repeated"] and second["rival_log10_nfa"] is None
        assert report["caveats"][1:] == [REPEATED_CAVEAT]
        blank = np.zeros((16, 16, 3), np.uint8)
        page = render_html(report, blank, blank)
        assert page.count(f"({REPEATED_LABEL})") == 1
        assert "1 not judged" in page and REPEATED_CAVEAT in page

    def test_provenance_marks_a_link_only_when_no_region_stands_out(self):
        from splicetrail.provenance import Link, to_dict, to_dot
        from splicetrail.report import REPEATED_LABEL

        weak, good = _region(-8.0, rival=2.0), _region(-7.0, rival=-5.0)
        only, both = Link("a", "b", [weak]), Link("a", "c", [weak, good])
        assert [x["repeated"] for x in to_dict([only, both])] == [True, False]
        # The FDR can add a region that isn't significant by itself.
        assert Link("a", "b", [weak, _region(0.1, rival=5.0)]).repeated
        assert not Link("a", "b", [_region(0.1, rival=5.0)]).repeated
        dot = to_dot(iter([only, both]))
        assert dot.count(REPEATED_LABEL) == 1
        assert dot.count('"') % 2 == 0  # the caveat's quotes don't end the label

    def test_cli_names_unrelated_text_as_not_judged(self, tmp_path):
        from splicetrail.bench.lookalikes import make_lookalike

        sample = make_lookalike("text", 3, copy=False)
        a = _save(tmp_path / "a.png", sample.tampered)
        b = _save(tmp_path / "b.png", sample.donor)
        out = _run("match", a, b)
        assert "not judged, see below)" in out
        assert "repeated, printed or smooth content, not judged" in out


class TestRotationTag:
    @pytest.mark.parametrize("suffix", ["jpg", "png", "webp"])
    @pytest.mark.parametrize("tag", [None, 1, 2, 6, 8])
    def test_tag_is_reported_and_pixels_stay_as_stored(self, tmp_path, suffix, tag):
        from splicetrail.images import load_with_rotation

        pixels = np.random.RandomState(0).randint(0, 255, (20, 30, 3), np.uint8)
        path = _save(tmp_path / f"a.{suffix}", pixels, tag)
        loaded, found = load_with_rotation(path)
        assert found == (tag if tag and tag > 1 else None)
        assert loaded.shape == (20, 30, 3)
        np.testing.assert_array_equal(loaded, load_image(path))

    @pytest.mark.parametrize("tag", [2, 3, 6])
    def test_tiff_is_turned_by_pillow_so_there_is_nothing_to_warn_about(
        self, tmp_path, tag
    ):
        from splicetrail.images import load_with_rotation

        pixels = np.random.RandomState(0).randint(0, 255, (20, 30, 3), np.uint8)
        turned = {
            2: np.fliplr(pixels),
            3: np.rot90(pixels, 2),
            6: np.rot90(pixels, -1),
        }
        loaded, found = load_with_rotation(_save(tmp_path / "a.tif", pixels, tag))
        np.testing.assert_array_equal(loaded, turned[tag])
        assert found is None

    @pytest.mark.parametrize("value", [0, 9, "6", None, (6,)])
    def test_odd_values_are_ignored(self, value):
        from splicetrail.images import rotation_tag

        image = Image.new("RGB", (4, 4))
        image.getexif()[ORIENTATION] = value
        assert rotation_tag(image) is None

    def test_unreadable_exif_doesnt_fail_the_image(self, tmp_path, monkeypatch):
        from splicetrail.images import load_with_rotation

        path = _save(tmp_path / "a.jpg", np.zeros((8, 8, 3), np.uint8), 6)

        def boom(self):
            raise SyntaxError("not a TIFF file")

        monkeypatch.setattr(Image.Image, "getexif", boom)
        pixels, found = load_with_rotation(path)
        assert pixels.shape == (8, 8, 3) and found is None

    def test_every_command_warns_once(self, tmp_path, splice):
        folder = tmp_path / "turned"
        folder.mkdir()
        edited = _save(folder / "a.png", splice.tampered, 6)
        donor = _save(folder / "b.png", splice.donor, 3)
        for i in range(3):
            _save(folder / f"c{i}.png", make_negative_pair(seed=i).tampered, 8)
        index = tmp_path / "idx"
        for args, count in (
            (("match", edited, donor), 2),
            (("index", folder, "-o", index), 5),
            (("search", edited, index), 1),
            (("scan", index, edited, donor), 2),
            (("provenance", folder), 5),
        ):
            output = _run(*args)
            lines = [x for x in output.splitlines() if "rotation tag" in x]
            assert len(lines) == 1, output
            assert f"Warning: {count} image" in lines[0] and "a.png" in lines[0]
            assert ("and 2 more" in lines[0]) == (count == 5)

    def test_the_warning_goes_to_stderr(self, capsys):
        from splicetrail.cli import warn_rotated

        warn_rotated([])
        warn_rotated(["a.jpg", "a.jpg"])
        out, err = capsys.readouterr()
        assert out == "" and err.count("a.jpg") == 1 and "Warning: 1 image " in err

    def test_untagged_images_dont_warn(self, pair):
        assert "rotation tag" not in _run("match", *pair)

    def test_report_records_it(self, tmp_path, splice):
        edited = _save(tmp_path / "a.png", splice.tampered, 6)
        donor = _save(tmp_path / "b.png", splice.donor, 1)
        report, page = tmp_path / "r.json", tmp_path / "r.html"
        _run("match", edited, donor, "--json", report, "--html", page)
        data = json.loads(report.read_text())
        assert data["inputs"]["source"]["exif_orientation"] == 6
        assert "exif_orientation" not in data["inputs"]["target"]
        assert len(data["caveats"]) == 2 and "rotation tag" in data["caveats"][1]
        assert data["caveats"][1] in page.read_text()


class TestApi:
    @pytest.fixture
    def client(self, monkeypatch):
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from fastapi.testclient import TestClient
        from splicetrail.api import create_app

        for name in ("SPLICETRAIL_API_KEY", "SPLICETRAIL_INDEX_DIR"):
            monkeypatch.delenv(name, raising=False)
        return TestClient(create_app())

    def _post(self, client, path, pixels, tag=None, **params):
        buf = io.BytesIO()
        exif = Image.Exif()
        if tag is not None:
            exif[ORIENTATION] = tag
        Image.fromarray(pixels).save(buf, "PNG", exif=exif.tobytes())
        files = {"file": ("photo.png", buf.getvalue(), "image/png")}
        response = client.post(path, files=files, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    def test_match_has_caveats_and_candidates(self, client, splice, monkeypatch):
        from splicetrail.report import MATCH_CAVEAT, NO_MATCH_CAVEAT

        body = self._post(client, "/index", splice.donor, image_id="donor")
        assert body["warnings"] == []
        body = self._post(client, "/match", splice.tampered)
        assert body["caveats"] == [MATCH_CAVEAT] and body["warnings"] == []
        assert body["coherent_regions"][0]["candidate"] is False
        monkeypatch.setattr(coherence, "CANDIDATE_LOG10_NFA", -1e9)
        body = self._post(client, "/match", splice.tampered)
        assert body["coherent_regions"][0]["candidate"] is True
        body = self._post(client, "/match", make_negative_pair(seed=300).tampered)
        assert body["detected"] is False and body["caveats"] == [NO_MATCH_CAVEAT]

    def test_rotation_tags_are_warned_about(self, client, splice):
        for path in ("/index", "/match"):
            (warning,) = self._post(client, path, splice.donor, 6)["warnings"]
            assert "rotation tag" in warning and "rotation applied" in warning
            assert self._post(client, path, splice.donor, 1)["warnings"] == []
