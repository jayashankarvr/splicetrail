"""Tests for the provenance graph."""

import numpy as np

from splicetrail import ForensicsEngine
from splicetrail.bench.synthetic import (
    make_copy_move,
    make_negative_pair,
    make_recolored_splice,
)
from splicetrail.provenance import Link, build_provenance, to_dict, to_dot
from splicetrail.report import MATCH_CAVEAT, NO_MATCH_CAVEAT
from splicetrail.verification.coherence import CoherentRegion


def test_links_shared_regions_and_copy_moves():
    splice = make_recolored_splice(seed=0)
    images = {
        "donor": splice.donor,
        "edited": splice.tampered,
        "unrelated": make_negative_pair(seed=300).tampered,
        "cm": make_copy_move(seed=1).tampered,
    }
    engine = ForensicsEngine()
    for name, image in images.items():
        engine.index_target(image, name)
    links = build_provenance(
        engine, {k: (v, 0.0) for k, v in images.items()}, copy_moves=True
    )

    pairs = {frozenset((link.a, link.b)) for link in links}
    assert frozenset(("donor", "edited")) in pairs
    assert frozenset(("cm",)) in pairs  # duplicated within itself
    assert not any("unrelated" in p for p in pairs)
    assert links == sorted(links, key=lambda link: link.log10_nfa)

    dot = to_dot(links)
    assert dot.startswith("graph provenance")
    assert '"donor" -- "edited"' in dot or '"edited" -- "donor"' in dot
    record = to_dict(links)[0]
    assert {"a", "b", "log10_nfa", "regions"} <= set(record)


def test_dot_graph_carries_the_caveat_and_marks_candidates():
    def link(a, b, log10_nfa):
        region = CoherentRegion(
            (0, 0), [], (0, 0, 9, 9), (0, 0, 9, 9), 1.0, log10_nfa=log10_nfa
        )
        return Link(a=a, b=b, regions=[region])

    def caption(dot):
        line = next(x for x in dot.splitlines() if x.startswith("  label="))
        return line[len('  label="') : -len('";')].replace("\\n", " ")

    dot = to_dot([link("x", "y", -20.0), link("y", "z", -1.0)])
    edges = [x for x in dot.splitlines() if " -- " in x]
    assert ["candidate" in e for e in edges] == [False, True]
    assert caption(dot) == MATCH_CAVEAT
    assert caption(to_dot([])) == NO_MATCH_CAVEAT
    assert r'"x\\" -- "y"' in to_dot([link("x\\", "y", -20.0)])


def test_a_piece_pasted_twice_is_judged_by_the_direction_that_can():
    # Each paste is the other's rival when searching from the donor, but both
    # lead to one place when searching from the edited image.
    rng = np.random.RandomState(0)
    donor, host = rng.randint(0, 255, (2, 128, 128, 3), np.uint8)
    host[8:56, 8:56] = host[72:120, 64:112] = donor[40:88, 40:88]
    engine = ForensicsEngine()
    engine.index_target(donor, "donor")
    engine.index_target(host, "host")
    found = engine.match(donor, target_ids=["host"], return_heatmap=False)
    assert found.significant_regions
    assert all(r.repeated for r in found.significant_regions)

    (link,) = build_provenance(engine, {"donor": (donor, 0.0), "host": (host, 0.0)})
    assert (link.a, link.b) == ("host", "donor")
    assert not link.repeated
