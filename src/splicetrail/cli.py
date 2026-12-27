"""Command-line interface for SpliceTrail."""

import os
import sys
from typing import Any, Dict, List, Optional
import numpy as np
from PIL import Image

try:
    import click

    CLICK_AVAILABLE = True
except ImportError:
    click = None  # type: ignore[assignment]  # checked via CLICK_AVAILABLE
    CLICK_AVAILABLE = False

from splicetrail import __version__
from splicetrail.engine import ForensicsEngine, Config
from splicetrail.exceptions import ConfigurationError, DependencyError
from splicetrail.images import find_images, load_with_rotation, rotation_warning
from splicetrail.jpeg import quantization_sigma
from splicetrail.report import REPEATED_LABEL, result_caveats
from splicetrail.verification.coherence import is_candidate_nfa


def main():
    """Entry point for CLI."""
    if not CLICK_AVAILABLE:
        print("click required for CLI: pip install click")
        sys.exit(1)
    cli()


@click.group()
@click.version_option(version=__version__)
def cli():
    """SpliceTrail - Image forensics for tiny fragment detection."""
    pass


def validate_params(
    threshold: Optional[float], patch_size: Optional[int], entropy: Optional[float]
) -> None:
    """Validate common CLI parameters (None means "use the Config default")."""
    if threshold is not None and not 0 <= threshold <= 1:
        raise click.BadParameter(f"threshold must be between 0 and 1, got {threshold}")
    if patch_size is not None and not (3 <= patch_size <= 16):
        raise click.BadParameter(
            f"patch-size must be between 3 and 16, got {patch_size}"
        )
    if entropy is not None and entropy < 0:
        raise click.BadParameter(f"entropy must be >= 0, got {entropy}")


THOROUGH_HELP = (
    "Also check mirrored, enlarged and rotated copies, not just copied, recolored and "
    "shrunk ones (rotation across images only, not within one image); about 9x slower"
)


def build_config(
    threshold: Optional[float],
    patch_size: Optional[int],
    entropy: Optional[float],
    thorough: bool = False,
) -> Config:
    """Config from CLI flags; anything left as None keeps its Config/SPLICETRAIL_* default."""
    overrides: Dict[str, Any] = {"thorough": True} if thorough else {}
    if entropy is not None:
        overrides["entropy_threshold"] = entropy if entropy > 0 else None
    if threshold is not None:
        overrides["min_probability"] = threshold
    if patch_size is not None:
        overrides["patch_size"] = patch_size
    try:
        return Config(**overrides)
    except ConfigurationError as e:
        raise click.BadParameter(str(e))


def safe_load_image(
    path: str, fit_depth: bool = True, rotated: Optional[List[str]] = None
) -> np.ndarray:
    """Load image with helpful error messages.

    ``rotated`` collects the paths of images with an unapplied rotation tag.
    """
    try:
        img, tag = load_with_rotation(path, fit_depth)
    except FileNotFoundError:
        raise click.ClickException(f"Image not found: {path}")
    except Exception as e:
        raise click.ClickException(f"Failed to load image {path}: {e}")

    if img.ndim != 3 or img.shape[2] != 3:
        raise click.ClickException(
            f"Image must be RGB, got shape {img.shape}. "
            "Convert grayscale images to RGB first."
        )
    if img.shape[0] < 3 or img.shape[1] < 3:
        raise click.ClickException(
            f"Image too small ({img.shape[1]}x{img.shape[0]}). "
            "Minimum size is 3x3 pixels."
        )
    if tag is not None and rotated is not None:
        rotated.append(path)
    return img


def refuse_overwriting(inputs, outputs) -> None:
    """Stop before any work if an output path is one of the input images."""
    for out in filter(None, outputs):
        for path in inputs:
            if os.path.exists(out) and os.path.samefile(out, path):
                raise click.ClickException(
                    f"Output {out} is the input image {path}; choose another path"
                )


def exit_with_failures(failed: Dict[str, str], total: int) -> None:
    """After a batch: list the images that couldn't be checked and exit 1, if any."""
    if not failed:
        return
    click.echo(f"\n{len(failed)} of {total} image(s) could not be checked:", err=True)
    for path, reason in failed.items():
        click.echo(f"  {path}: {reason}", err=True)
    sys.exit(1)


def open_index(path: str, **overrides) -> ForensicsEngine:
    """Load a saved index, saying so if searches in it can't be trusted."""
    try:
        engine = ForensicsEngine.load(path, **overrides)
    except Exception as e:
        raise click.ClickException(f"Failed to load index: {e}")
    if engine.index_stride > 1:
        click.echo(
            f"Warning: {path} was indexed by an older version with stride "
            f"{engine.index_stride}, which misses most copies. Re-index the images.",
            err=True,
        )
    return engine


def warn_skipped(skipped) -> None:
    """Say which indexed targets a search couldn't check, so no match isn't read as a clean result."""
    if not skipped:
        return
    listed = ", ".join(f"{s['image_id']} ({s['reason']})" for s in skipped)
    click.echo(
        f"\nWarning: {len(skipped)} indexed target(s) could not be checked, so they "
        f"may hold matches not shown here: {listed}. Restore or re-index them.",
        err=True,
    )


def warn_rotated(paths: List[str]) -> None:
    """One line for the whole run about images whose rotation tag isn't applied."""
    if paths:
        warning = rotation_warning(list(dict.fromkeys(paths)))
        click.echo(f"\nWarning: {warning}", err=True)


def nfa_text(log10_nfa: float, repeated: bool = False) -> str:
    mark = " (candidate)" if is_candidate_nfa(log10_nfa) else ""
    if repeated:
        mark = f" ({REPEATED_LABEL})"
    return f"log10 NFA {log10_nfa:.1f}{mark}"


def echo_caveats(regions) -> None:
    for caveat in result_caveats(regions):
        click.echo(f"\n{caveat}")


def echo_regions(result, limit: int = 5) -> None:
    """Print the most significant regions, or say there are none."""
    significant = result.significant_regions
    if not significant:
        click.echo(
            "\nNo significant matching region found (no region with NFA < max_nfa)."
        )
        echo_caveats([])
        return
    unjudged = sum(r.repeated for r in significant)
    note = f" ({unjudged} not judged, see below)" if unjudged else ""
    click.echo(f"\nSignificant regions: {len(significant)}{note}")
    for region in significant[:limit]:
        x, y, w, h = region.source_bbox
        tx, ty, tw, th = region.target_bbox
        click.echo(
            f"  {region.image_id}: source ({x},{y}) {w}x{h} -> target ({tx},{ty}) {tw}x{th}, "
            f"{len(region.matches)} patches, {nfa_text(region.log10_nfa, region.repeated)}"
        )
    echo_caveats(significant)


THRESHOLD_HELP = "Per-patch fit p-value floor (0-1); default from config"


@cli.command()
@click.argument("source", type=click.Path(exists=True))
@click.argument("target", type=click.Path(exists=True))
@click.option("-t", "--threshold", type=float, default=None, help=THRESHOLD_HELP)
@click.option(
    "-p",
    "--patch-size",
    type=int,
    default=None,
    help="Patch size (3-16); default from config",
)
@click.option(
    "-e",
    "--entropy",
    type=float,
    default=None,
    help="Entropy threshold in bits (0 disables); default from config",
)
@click.option("-o", "--output", type=click.Path(), help="Output heatmap image path")
@click.option(
    "-j",
    "--json",
    "json_output",
    type=click.Path(),
    help="Write JSON forensic report to this path",
)
@click.option(
    "--html",
    "html_output",
    type=click.Path(),
    help="Write a visual HTML report to this path",
)
@click.option("--thorough", is_flag=True, help=THOROUGH_HELP)
@click.option("-v", "--verbose", is_flag=True, help="Verbose output")
def match(
    source: str,
    target: str,
    threshold: Optional[float],
    patch_size: Optional[int],
    entropy: Optional[float],
    output: Optional[str],
    json_output: Optional[str],
    html_output: Optional[str],
    thorough: bool,
    verbose: bool,
):
    """Match SOURCE image against TARGET image."""
    validate_params(threshold, patch_size, entropy)
    refuse_overwriting([source, target], [output, json_output, html_output])
    config = build_config(threshold, patch_size, entropy, thorough)

    if verbose:
        click.echo(f"Loading source: {source}")
    rotated: List[str] = []
    source_img = safe_load_image(source, rotated=rotated)

    if verbose:
        click.echo(f"Loading target: {target}")
    target_img = safe_load_image(target, rotated=rotated)
    warn_rotated(rotated)

    engine = ForensicsEngine(config)

    if verbose:
        click.echo("Indexing target...")
    num_patches = engine.index_target(
        target_img, "target", jpeg_sigma=quantization_sigma(target) or 0.0
    )
    if num_patches == 0:
        raise click.ClickException(
            "No textured patches in target. "
            "Try lowering the entropy threshold (-e 0) or using a larger image."
        )
    if verbose:
        click.echo(f"  Indexed {num_patches} patches")
        click.echo("Matching...")
    result = engine.match(source_img, jpeg_sigma=quantization_sigma(source) or 0.0)

    click.echo(f"\nSource patches: {result.stats['source_patches']}")
    click.echo(f"Patch matches: {result.stats['total_matches']}")
    echo_regions(result)

    if output and result.heatmap is not None:
        heatmap_colored = colorize_heatmap(result.heatmap)
        Image.fromarray(heatmap_colored).save(output)
        click.echo(f"\nHeatmap saved to: {output}")

    if json_output or html_output:
        from splicetrail.report import build_report, write_report

        report = build_report(
            result=result,
            config=config,
            source_path=source,
            source_image=source_img,
            target_path=target,
            target_image=target_img,
            heatmap_path=output if (output and result.heatmap is not None) else None,
        )
        if json_output:
            write_report(report, json_output)
            click.echo(f"\nForensic report written to: {json_output}")
        if html_output:
            from splicetrail.visual import render_html

            with open(html_output, "w") as f:
                f.write(render_html(report, source_img, target_img, result.heatmap))
            click.echo(f"\nVisual report written to: {html_output}")


@cli.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False))
@click.option(
    "-o", "--output", default="index.splicetrail", help="Output index path prefix"
)
@click.option(
    "-p",
    "--pattern",
    default=None,
    help="File patterns to include, e.g. '*.jpg,*.png' (default: every JPEG, PNG, BMP, TIFF "
    "and WebP file)",
)
@click.option(
    "--patch-size",
    type=int,
    default=None,
    help="Patch size (3-16); default from config",
)
@click.option(
    "--thorough",
    is_flag=True,
    help=THOROUGH_HELP + " (decided when indexing; search and scan follow the index)",
)
def index(
    directory: str,
    output: str,
    pattern: Optional[str],
    patch_size: Optional[int],
    thorough: bool,
):
    """Index all images in DIRECTORY for later searching."""
    image_files = find_images(directory, pattern)
    if not image_files:
        click.echo("No images found.")
        return

    click.echo(f"Found {len(image_files)} images")

    engine = ForensicsEngine(build_config(None, patch_size, None, thorough))
    total_patches = 0
    rotated: List[str] = []

    with click.progressbar(image_files, label="Indexing") as progress:
        for img_path in progress:
            try:
                img, tag = load_with_rotation(str(img_path))
                # The absolute path lets `splicetrail search` reload patches for verification.
                total_patches += engine.index_target(
                    img, str(img_path), image_path=str(img_path.resolve())
                )
                if tag is not None:
                    rotated.append(str(img_path))
            except Exception as e:
                click.echo(f"\nSkipped {img_path}: {e}")

    click.echo(f"\nIndexed {total_patches} patches from {engine.target_count} images")

    engine.save(output)
    click.echo(f"Index saved to: {output}")
    warn_rotated(rotated)


@cli.command()
@click.argument("source", type=click.Path(exists=True))
@click.argument("index_file")
@click.option("-t", "--threshold", type=float, default=None, help=THRESHOLD_HELP)
@click.option("-k", "--top-k", default=10, help="Number of regions to show")
@click.option("-v", "--verbose", is_flag=True, help="Verbose output")
def search(
    source: str,
    index_file: str,
    threshold: Optional[float],
    top_k: int,
    verbose: bool,
):
    """Search SOURCE image against a saved INDEX_FILE (the prefix given to `splicetrail index -o`)."""
    validate_params(threshold, None, None)

    if verbose:
        click.echo(f"Loading index: {index_file}")
    overrides = {} if threshold is None else {"min_probability": threshold}
    engine = open_index(index_file, **overrides)

    if engine.index.size == 0:
        raise click.ClickException("Index is empty. No images have been indexed.")
    if verbose:
        click.echo(
            f"  {engine.index.size} descriptors from {engine.target_count} images"
        )

    rotated: List[str] = []
    source_img = safe_load_image(source, rotated=rotated)
    warn_rotated(rotated)
    if verbose:
        click.echo("Searching...")
    result = engine.match(
        source_img, return_heatmap=False, jpeg_sigma=quantization_sigma(source) or 0.0
    )

    click.echo(f"\nSource patches: {result.stats['source_patches']}")
    click.echo(f"Patch matches: {result.stats['total_matches']}")
    echo_regions(result, limit=top_k)
    warn_skipped(result.stats.get("skipped_targets"))


@cli.command()
@click.argument("index_file")
@click.argument("sources", nargs=-1, required=True, type=click.Path(exists=True))
@click.option(
    "--fdr",
    default=0.05,
    show_default=True,
    help="False discovery rate across all reported regions",
)
def scan(index_file: str, sources, fdr: float):
    """Search many SOURCES against INDEX_FILE, keeping the false discovery rate at --fdr.

    The NFA is about one search. Across many, this aims at the share of
    reported regions that are wrong instead. Both assume that chance matches are
    spread evenly over the images: text, repeating patterns and blurred or
    smooth areas can push the real share well above --fdr.

    It can also select a region whose NFA is above 1, which a single search
    wouldn't report. Regions marked (candidate) have an NFA above 0.001.
    Those marked "not judged" hold repeated, printed or smooth content that fits
    another place in the matched image about as well.
    """
    from splicetrail.verification.nfa import fdr_select

    if not 0 < fdr < 1:
        raise click.BadParameter(f"fdr must be in (0, 1), got {fdr}")
    engine = open_index(index_file)

    results = {}
    failed: Dict[str, str] = {}
    rotated: List[str] = []
    with click.progressbar(sources, label="Searching") as progress:
        for path in progress:
            try:
                image = safe_load_image(path, rotated=rotated)
            except click.ClickException as e:
                failed[path] = e.message
                continue
            results[path] = engine.match(
                image,
                return_heatmap=False,
                jpeg_sigma=quantization_sigma(path) or 0.0,
            )

    selected = fdr_select(list(results.values()), q=fdr)
    owner = {id(r): path for path, res in results.items() for r in res.coherent_regions}
    click.echo(
        f"\n{len(selected)} region(s) at FDR {fdr} across {len(results)} image(s):"
    )
    for region in selected:
        x, y, w, h = region.source_bbox
        click.echo(
            f"  {owner[id(region)]}: ({x},{y}) {w}x{h} <- {region.image_id}, "
            f"{len(region.matches)} patches, {nfa_text(region.log10_nfa, region.repeated)}"
        )
    echo_caveats(selected)
    skipped = {
        s["image_id"]: s
        for res in results.values()
        for s in res.stats.get("skipped_targets", [])
    }
    warn_skipped(list(skipped.values()))
    warn_rotated(rotated)
    exit_with_failures(failed, len(sources))


@cli.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False))
@click.option(
    "-p",
    "--pattern",
    default=None,
    help="File patterns to include, e.g. '*.jpg,*.png' (default: every JPEG, PNG, BMP, TIFF "
    "and WebP file)",
)
@click.option(
    "--fdr",
    default=0.05,
    show_default=True,
    help="False discovery rate across all reported regions",
)
@click.option(
    "--copy-moves",
    is_flag=True,
    help="Also look for regions duplicated within each image",
)
@click.option(
    "--json", "json_output", type=click.Path(), help="Write the links as JSON"
)
@click.option(
    "--dot", "dot_output", type=click.Path(), help="Write a Graphviz graph of the links"
)
@click.option("--thorough", is_flag=True, help=THOROUGH_HELP)
def provenance(
    directory: str,
    pattern: Optional[str],
    fdr: float,
    copy_moves: bool,
    json_output,
    dot_output,
    thorough: bool,
):
    """Find which images in DIRECTORY share matching regions with which.

    Links are undirected: the pixels don't say which image was the original.
    """
    import json

    from splicetrail.provenance import build_provenance, to_dict, to_dot

    paths = find_images(directory, pattern)
    refuse_overwriting(paths, [json_output, dot_output])
    if len(paths) < 2 and not copy_moves:
        raise click.ClickException("Need at least two images (or --copy-moves).")
    engine = ForensicsEngine(build_config(None, None, None, thorough))
    images = {}
    failed: Dict[str, str] = {}
    rotated: List[str] = []
    with click.progressbar(paths, label="Indexing") as progress:
        for path in progress:
            try:
                image = safe_load_image(str(path), rotated=rotated)
            except click.ClickException as e:
                failed[str(path)] = e.message
                continue
            sigma = quantization_sigma(str(path)) or 0.0
            # With a pattern like '*/*.jpg' two folders can hold the same name.
            name = path.relative_to(directory).as_posix()
            engine.index_target(image, name, jpeg_sigma=sigma)
            images[name] = (image, sigma)
    click.echo("Searching every image against the others...")
    links = build_provenance(engine, images, fdr=fdr, copy_moves=copy_moves)

    click.echo(f"\n{len(links)} link(s) at FDR {fdr} among {len(images)} image(s):")
    for link in links:
        what = "duplicated within" if link.a == link.b else "shared by"
        pair = link.a if link.a == link.b else f"{link.a} <-> {link.b}"
        click.echo(
            f"  {len(link.regions)} region(s) {what} {pair}, best {nfa_text(link.log10_nfa, link.repeated)}"
        )
    echo_caveats([r for link in links for r in link.regions])
    warn_rotated(rotated)
    if json_output:
        with open(json_output, "w") as f:
            json.dump(to_dict(links), f, indent=2)
    if dot_output:
        with open(dot_output, "w") as f:
            f.write(to_dot(links))
    exit_with_failures(failed, len(paths))


@cli.command("hash")
@click.argument(
    "images", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False)
)
@click.option(
    "-a",
    "--algorithm",
    "algorithms",
    multiple=True,
    help="Hash algorithm: pdq, phash, phash-lib, or all (every one available here). "
    "Repeat for several. Default: all. photodna (licensees only, needs "
    "SPLICETRAIL_PHOTODNA_KEY) is used only when named",
)
@click.option(
    "--against",
    "hash_list",
    type=click.Path(exists=True, dir_okay=False),
    help="CSV list of known hashes to match against: algorithm,hash,id rows, "
    "or hash,id / bare hashes when a single --algorithm is given",
)
@click.option(
    "--max-distance",
    type=click.IntRange(min=0),
    default=None,
    help="Largest Hamming distance that counts as a match; default depends on the algorithm",
)
@click.option(
    "--min-quality",
    type=click.IntRange(0, 100),
    default=50,
    show_default=True,
    help="Skip matching PDQ hashes of images with a lower quality score",
)
@click.option(
    "--thorough",
    is_flag=True,
    help="Also hash the eight rotations and flips of each image, to match rotated or flipped copies",
)
@click.option(
    "--json",
    "json_output",
    type=click.Path(),
    help="Write the hashes and matches as JSON",
)
def hash_command(
    images, algorithms, hash_list, max_distance, min_quality, thorough, json_output
):
    """Print perceptual hashes of IMAGES and optionally match them against a list."""
    import json

    from splicetrail.hashing import (
        LOCAL_ALGORITHMS,
        MissingAlgorithmError,
        available_algorithms,
        hash_image,
        load_hash_list,
        match_hashes,
    )

    local = available_algorithms()
    names = []
    use_photodna = False
    for name in algorithms or ("all",):
        name = name.lower()
        if name == "photodna":
            # Only ever on when asked for by name; "all" skips it.
            use_photodna = True
            continue
        for n in (local if name == "all" else [name]):
            if n not in names:
                names.append(n)
    # A named algorithm that isn't installed gets its install hint from hash_image.
    known = set(LOCAL_ALGORITHMS)
    for n in names:
        if n not in known:
            raise click.ClickException(
                f"Unknown algorithm '{n}'; choose from: {', '.join(sorted(known))}, all"
            )
    if not names and not use_photodna:
        raise click.ClickException(
            'No hash algorithm is installed here: pip install "splicetrail[hash]"'
        )

    # A list without an algorithm column holds hashes of the one algorithm named.
    named = {a.lower() for a in algorithms}
    list_algorithm = names[0] if len(names) == 1 and named == {names[0]} else None
    try:
        known_hashes = (
            load_hash_list(hash_list, algorithm=list_algorithm) if hash_list else None
        )
    except MissingAlgorithmError as e:
        raise click.ClickException(
            f"Can't read hash list: {e.path}, line {e.line} has no algorithm column; "
            "add an algorithm column (algorithm,hash,id) or pass a single --algorithm"
        )
    except (ValueError, OSError) as e:
        raise click.ClickException(f"Can't read hash list: {e}")

    refuse_overwriting([*images, *filter(None, [hash_list])], [json_output])

    # Check the output path first so a bad one fails before any image is sent
    # anywhere, without creating or truncating the file until there is a result.
    if json_output:
        target = os.path.abspath(json_output)
        folder = os.path.dirname(target)
        writable = (
            os.path.isdir(folder)
            and os.access(folder, os.W_OK)
            and (not os.path.exists(target) or os.access(target, os.W_OK))
        )
        if os.path.isdir(target) or not writable:
            raise click.ClickException(f"Can't write {json_output}")

    photodna_client = None
    if use_photodna:
        from splicetrail import photodna

        try:
            photodna_client = photodna.PhotoDnaClient()
        except photodna.PhotoDnaError as e:
            raise click.ClickException(str(e))

    report = []
    failed: Dict[str, str] = {}
    for path in images:
        hashes = []
        if names:
            try:
                image = safe_load_image(path, fit_depth=False)
            except click.ClickException as e:
                failed[path] = e.message
                continue
            try:
                hashes = hash_image(image, names, dihedral=thorough)
            except (DependencyError, ValueError) as e:
                raise click.ClickException(str(e))
        verdict = None
        if photodna_client is not None:
            click.echo(f"Sending {path} to the PhotoDNA Cloud Service", err=True)
            try:
                with open(path, "rb") as f:
                    verdict = photodna_client.match(f.read())
            except OSError as e:
                failed[path] = f"Can't read {path}: {e}"
            except photodna.PhotoDnaImageError as e:
                failed[path] = str(e)
            except photodna.PhotoDnaError as e:
                raise click.ClickException(str(e))
        result = (
            match_hashes(
                hashes, known_hashes, max_distance=max_distance, min_quality=min_quality
            )
            if known_hashes is not None
            else None
        )
        report.append((path, hashes, result, verdict))

        for h in hashes:
            line = f"{path} {h.algorithm} {h.hex}"
            if h.quality is not None:
                line += f" quality={h.quality}"
            if thorough:
                line += f" variant={h.variant}"
            click.echo(line)
        if verdict is not None:
            click.echo(f"{path} photodna {json.dumps(verdict, sort_keys=True)}")
        if result is not None:
            for m in result.matches:
                # List ids come from a file we don't control.
                ident = (
                    m.id
                    if m.id.isprintable()
                    else m.id.encode("unicode_escape").decode()
                )
                click.echo(
                    f"  match {ident} ({m.algorithm}) distance={m.distance} variant={m.variant}"
                )
            for algo in result.not_in_list:
                click.echo(f"  not compared: the list has no {algo} hashes")
            if not result.matches:
                comparable = [
                    h for h in hashes if h.algorithm not in result.not_in_list
                ]
                if len(comparable) > len(result.skipped_low_quality):
                    click.echo("  no match")
                elif comparable:
                    click.echo(
                        f"  not compared (all hashes below quality {min_quality})"
                    )
                elif not hashes:
                    click.echo("  no local hashes to compare")
            seen = {(h.algorithm, h.quality) for h in result.skipped_low_quality}
            for algo, quality in sorted(seen):
                click.echo(
                    f"  skipped {algo} hash: quality {quality} is below {min_quality}"
                )

    # A run with nothing but failures doesn't replace an earlier result.
    keep = bool(json_output) and not report and os.path.exists(json_output)
    if keep:
        click.echo(f"{json_output} is from an earlier run and was left alone", err=True)
    elif json_output and (report or failed):

        def hash_dict(h):
            return {
                "algorithm": h.algorithm,
                "hash": h.hex,
                "quality": h.quality,
                "variant": h.variant,
            }

        doc = {
            "images": [
                {
                    "path": path,
                    "hashes": [hash_dict(h) for h in hashes],
                    "matches": [
                        {
                            "id": m.id,
                            "algorithm": m.algorithm,
                            "hash": m.hex,
                            "distance": m.distance,
                            "variant": m.variant,
                        }
                        for m in (result.matches if result else [])
                    ],
                    "skipped_low_quality": [
                        hash_dict(h)
                        for h in (result.skipped_low_quality if result else [])
                    ],
                    "not_in_list": result.not_in_list if result else [],
                }
                for path, hashes, result, verdict in report
            ],
            "failed": [{"path": p, "error": e} for p, e in failed.items()],
        }
        for entry, (_, _, _, verdict) in zip(doc["images"], report):
            if verdict is not None:
                entry["photodna"] = verdict
        # Write beside the target and swap it in, so a failed write never
        # leaves a half-written or emptied report behind.
        import tempfile

        target = os.path.abspath(json_output)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(doc, f, indent=2)
            os.replace(tmp, target)
        except (OSError, TypeError, ValueError) as e:
            os.unlink(tmp)
            raise click.ClickException(f"Can't write {json_output}: {e}")
    exit_with_failures(failed, len(images))


@cli.command()
@click.option(
    "--host",
    default="127.0.0.1",
    help="Host to bind to (0.0.0.0 exposes it on every interface; set SPLICETRAIL_API_KEY first)",
)
@click.option("--port", "-p", default=8000, help="Port to listen on")
@click.option(
    "--patch-size",
    type=int,
    default=None,
    help="Patch size (3-16); default from config",
)
@click.option(
    "--pyramid/--no-pyramid",
    default=None,
    help="Index targets at several scales (default: on)",
)
@click.option("--thorough", is_flag=True, help=THOROUGH_HELP)
@click.option(
    "--hash-list",
    "hash_list",
    envvar="SPLICETRAIL_HASH_LIST",
    type=click.Path(exists=True, dir_okay=False),
    help="CSV of known hashes (algorithm,hash,id) that /hash matches uploads against",
)
def serve(
    host: str,
    port: int,
    patch_size: Optional[int],
    pyramid: Optional[bool],
    thorough: bool,
    hash_list: Optional[str],
):
    """Start the REST API server."""
    try:
        from splicetrail.api import run_server
    except ImportError:
        raise click.ClickException(
            'FastAPI required for API server: pip install "splicetrail[api]"'
        )

    overrides: Dict[str, Any] = {"thorough": True} if thorough else {}
    if pyramid is not None:
        overrides["pyramid_enabled"] = pyramid
    if patch_size is not None:
        overrides["patch_size"] = patch_size
    config = Config(**overrides)

    click.echo(f"Starting SpliceTrail API server on {host}:{port}")
    click.echo(f"  Patch size: {config.patch_size}")
    click.echo(f"  Pyramid: {'enabled' if config.pyramid_enabled else 'disabled'}")
    if hash_list:
        click.echo(f"  Hash list: {hash_list}")
    click.echo(f"\nAPI documentation: http://localhost:{port}/docs\n")

    try:
        run_server(host=host, port=port, config=config, hash_list_path=hash_list)
    except (DependencyError, ValueError) as e:
        raise click.ClickException(str(e))


def colorize_heatmap(heatmap: np.ndarray) -> np.ndarray:
    """Apply hot colormap to heatmap for visualization."""
    h = np.clip(heatmap, 0, 1)

    # Simple hot colormap: black -> red -> yellow -> white
    r = np.clip(h * 3, 0, 1)
    g = np.clip(h * 3 - 1, 0, 1)
    b = np.clip(h * 3 - 2, 0, 1)

    rgb = np.stack([r, g, b], axis=-1)
    return (rgb * 255).astype(np.uint8)


if __name__ == "__main__":
    main()
