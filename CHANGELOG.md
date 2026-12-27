# Changelog

All notable changes to SpliceTrail will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Matches on repeated content are marked as not judged.** Text, blurred areas and textures fit in many places, so unrelated images holding them matched with a very low NFA. Across images, each region now gets a second score against the best competing place in the target: `CoherentRegion.rival_log10_nfa`, and `CoherentRegion.repeated` for a significant region that doesn't pass it. The CLI, HTML report and provenance graph show "repeated, printed or smooth content, not judged"; the JSON report (schema 2.5), `/match` and the provenance JSON have both fields. A piece pasted into the target more than once is marked too; `provenance` searches both ways and keeps the direction that isn't. Nothing is left out, and `log10_nfa`, `significant` and `detected` are what they were.
- **Benchmark set of unrelated images that look alike** (`splicetrail.bench.runner --dataset lookalikes`): text pages, blurred images, smooth shading and weaves, next to true copies of the first three, with alarms and copies found per kind. All 20 unrelated text pairs and all 20 blurred pairs match at NFA < 10^-3; all of those regions are now marked, and all 20 real copies of each still pass. The test suite runs the same pairs.

## [0.4.3] - 2026-12-27

### Added
- **Every result says what it doesn't show.** Unrelated images can match with a very low NFA where both hold text, repeating patterns, or blurred or smooth areas, and finding nothing doesn't show that nothing was copied. `match`, `search`, `scan` and `provenance` print that with the result, the `--dot` graph and the HTML report show it too, and the JSON report (schema 2.4) and `/match` have it in a new `caveats` list.
- Regions with an NFA above 10^-3 are marked as candidates: `(candidate)` in the CLI, the HTML report and the `--dot` graph, `candidate` per region in the JSON report, `/match` and the provenance JSON, `CoherentRegion.candidate` in Python.
- A warning for images with an EXIF rotation tag. It isn't applied, so copies can be missed and coordinates are for the unturned image; save such images with the rotation applied and index them again. The CLI prints one line per run on stderr, `/index` and `/match` have a new `warnings` list, and the JSON report records `exif_orientation` for the input.

### Fixed
- `splicetrail index` with a file instead of a directory, `splicetrail serve` with a lock file it can't open, and `splicetrail provenance` with equal file names in different folders ended in a traceback. The first two say what's wrong; provenance names images by their path within the directory.
- `splicetrail hash --json` wrote nothing when every image failed. It writes the failures now, unless the file already exists: an earlier result is still kept, and a message says so.
- Float TIFFs slightly outside 0..1 or 0..255, as resampling leaves them, were refused, and one just above 1 was read as almost black. Up to 5% outside is clipped, and 0..65535 is accepted. A maximum between 1.05 and 8 is refused with a message instead of being read as black.
- Workers forked from one server, as with gunicorn's `--preload`, deleted each other's targets in `SPLICETRAIL_INDEX_DIR`. Only the first to write may; the others, and a worker that replaces it, answer 503 until the server is restarted.
- The warning for a target that this version reads differently than the one that indexed it said the image had changed on disk.
- `/health`, `/health/ready` and with them every other request stood still while a search was running, long enough for a container to be restarted. They keep answering now, with pauses under a second.
- With `SPLICETRAIL_INDEX_DIR`, a delete that couldn't be saved, or an `/index` that failed after evicting targets to make room, left those targets out of memory though they were still saved, and the next save lost them for good. They're put back. If the saved index can't be read at that moment, matching goes on without them and writes answer 503 until it can.
- An `/index` that couldn't be saved left its image file in `SPLICETRAIL_INDEX_DIR/images`, so retries filled a full disk further.
- A save that worked was answered with 500 when cleaning up the older files failed. It's a warning in the log now.
- **TIFFs with a rotation tag that turns them by 90 degrees** could be scrambled: with Pillow 13 uncompressed greyscale, palette, RGBA and CMYK ones, with Pillow 9 16-bit, 32-bit and float greyscale ones. Re-index such images.
- When indexing an image failed at the last step, for example when memory ran out, its id couldn't be used again: `/index` said it existed, a delete said it didn't.
- `splicetrail provenance --dot` wrote a broken graph for file names with a backslash.
- A `/match` waiting for a delete to finish checked its `target_ids` too early. It checks them when its turn comes, so an unknown id is also answered only then.

### Changed
- **Texts that scripts may read:** results are called matching regions, not copied regions. The CLI prints `No significant matching region found` instead of `No significant copied region found`, and can add ` (candidate)` after the NFA. The HTML report's heading is "Matching-region report" (page title "SpliceTrail matching-region report"), its verdict reads "1 matching region found", its NFA column is "Chance estimate (NFA)", and the box for nothing found is no longer green.
- The documentation no longer calls the NFA conservative or a rate of coincidences, gives upper bounds next to results without false alarms, and lists the known limits in one place. It also says that `match_found` in the JSON report is true for unrelated images too (use `detected`), that scores depend on which other images are indexed, and how much each save writes with `SPLICETRAIL_INDEX_DIR`.
- Copy-move search is faster on images with much repetition, and a search that finds many versions of one image needs fewer rounds.
- A target whose file changed or can't be read is remembered until the file changes again, so it no longer slows down every search.

## [0.4.2] - 2026-12-27

### Fixed
- **16-bit files holding 8, 10 or 12-bit data** kept only a few grey levels when loaded, so copies in them were missed; 8 and 10-bit ones had stopped matching in 0.4.1. They're scaled by the bit depth they use. Re-index such images, and 14-bit ones, which an index made by 0.4.1 now skips. Hashes, also those in reports, still read them as full 16-bit.
- The API could still delete a user's PNG from `SPLICETRAIL_INDEX_DIR/images` if it was named with 32 hex digits, like an MD5. The server's own images are now called `target-<id>.png`, and one with an old name is only deleted if a saved index listed it.
- Targets whose image file is missing, changed or unreadable could take all the `k_neighbors` places and hide copies from the others. The search leaves them out.

## [0.4.1] - 2026-12-26

### Fixed
- **Rotated copies were missed depending on the order images were indexed in.** In rotation mode (and so `thorough`) one limit of 100 candidate regions was shared by every target, and the first textured images used it up. Each target has its own now.
- **`target_ids` didn't limit the search.** Hits from other targets took the `k_neighbors` places first and were dropped afterwards, so in a large index a search for one target could find nothing. The nearest-neighbour search itself is limited now, which provenance profits from too.
- **Many versions of one image hid each other.** Once a region is found, its area is searched again without the targets already reported, until nothing new turns up; with 60 versions indexed, all 60 are reported instead of 22. Each extra round is counted in the NFA.
- **Three or more copies in one image** were reported as one pair, because the test for repeating texture took the other copies for texture. The other pairs are reported once one of them passes that test. Evenly spaced copies can still be listed as fewer pairs, though the mask covers them all.
- **`stride` above 1 missed most copies.** It thinned the index too, so only copies whose shift was a multiple of the stride lined up. It applies to the questioned image alone now. Indexes made with a larger stride still load, with a warning to re-index them (`search` and `scan` print it too).
- **Images with a colour channel at 0 or 255 throughout** (no blue at all, say) never matched anything.
- One source found at two places in a target was reported once instead of twice with `flip_invariant`, `query_scales` or `thorough`.
- `match_self` counted regions in `stats` that it had filtered out.
- **The API deleted files it hadn't created.** With `SPLICETRAIL_INDEX_DIR` set to a directory that already had an `images` folder, the first `/index` emptied that folder and removed every `snap-*` directory. Only files with the server's own names are deleted now.
- Two servers on one `SPLICETRAIL_INDEX_DIR` deleted each other's targets. The second one refuses to start.
- **16-bit greyscale and float images** were clipped to white when loaded. They're scaled to 8 bits. Re-index such images.
- `splicetrail hash --against` printed "no match" and `/hash` returned an empty `matches` when nothing had been compared: the list had no hashes of that algorithm, or (`/hash`) the image's quality was too low. Both say so now, in `not_in_list` in the CLI's JSON and `not_compared` in the API's. A list without any hashes is refused.
- `index` and `provenance` skipped `.jpeg`, `.webp`, `.tif`, `.bmp` and mixed-case names like `.Png`. By default they take every image type the API does, and `--pattern` ignores case.
- `match -o/--json/--html`, `hash --json` and `provenance --json/--dot` refuse to overwrite an input image.
- One unreadable image no longer stops `hash`, `scan` or `provenance`. The rest are checked, the failures are listed (`failed` in the hash JSON) and the exit code is 1.
- A PhotoDNA reply that arrives as HTTP 200 but whose `Status.Code` isn't 3000 was passed on as a verdict. It's an error now; in a batch, the other images are still checked.
- `splicetrail serve` without the `api` extra, or without one of its packages, crashed with a traceback instead of saying what to install.
- README: links to other files work on PyPI too.
- README: the synthetic JPEG q85 benchmark row was from before the engine allowed for JPEG rounding error.

### Changed
- `faiss-cpu` 1.8.0 or later is required.

## [0.4.0] - 2026-12-05

### Added
- `/index` responses list the targets evicted to stay under `SPLICETRAIL_MAX_TARGETS` in a new `evicted` field (empty by default), so a capped index no longer drops targets silently. In Python, `ForensicsEngine.last_evicted` holds the ids the last `index_target` call evicted.
- **Opt-in CORS**: `SPLICETRAIL_CORS_ORIGINS` (comma-separated exact origins) lets browser pages on those origins call the API with `GET`, `POST`, `DELETE` and `HEAD` and the `X-API-Key` and `Content-Type` headers, without credentials. Unset or empty sends no CORS headers, as before. Preflights need no API key; real requests still do. A malformed origin, or `*` together with `SPLICETRAIL_API_KEY`, stops startup.

### Changed
- Searches report which indexed targets they couldn't check and why: `MatchResult.stats["skipped_targets"]` lists `{image_id, reason}` (`file_missing`, `hash_mismatch`, `patch_count_mismatch`, `unreadable`). `/match` adds changed and unreadable targets to `unavailable_targets` (previously only missing files, checked before the search), `splicetrail search` and `scan` print a warning naming them, and the JSON report (schema 2.3) gains `result.skipped_targets` and `result.all_targets_checked`, so "no match" is distinguishable from "not every target was checked".
- Saved index bundles (`{path}.engine.json`, format version 2) record the SHA-256 of each target's image file. On reload a file whose hash differs is skipped with a warning naming the target and asking to re-index it, instead of being compared against descriptors from the old image. Version 1 bundles still load; their targets fall back to the old patch-count check, logged once per target. Version 2 bundles can't be read by 0.3.x.

### Fixed
- `GET /targets` listed ids and then looked each one up again without the engine lock, so a target deleted in between came back with `"shape": null`. It now reads one snapshot (`ForensicsEngine.targets_snapshot()`), still without waiting for the engine lock.
- A float image with negative values was accepted by the Python API: float32 with max <= 1 went through unchanged and float64 was divided by its max, leaving negatives outside [0, 1] (an image in [-1, 0] lost a self-copy match). Float or signed-integer images with any value below 0 now raise `InvalidImageError` ("expected values in [0, 1] or [0, 255]"); valid inputs are unchanged.
- Numeric settings accepted NaN and infinity: comparison-based checks let them through, and `noise_sigma=nan` made every match return nothing without an error. Every numeric `Config` field (and each element of `query_scales` and `pyramid_scales`) must now be finite, and a float environment variable such as `SPLICETRAIL_NOISE_SIGMA=nan` is rejected with the variable's name.
- A changed target image with the same number of textured patches as the indexed one (for example the same image mirrored) passed the reload check, and its pixels were compared against the old descriptors, so real copies could be missed silently. The content hash above catches it. A target file that can't be decoded is now skipped instead of failing the whole match.

## [0.3.2] - 2026-12-05

### Fixed
- **REST API returned 500 on every request on fresh installs.** FastAPI's built-in telemetry calls `opentelemetry-api` in a way that version 1.46.0 rejects (`TypeError: get_logger() takes 1 positional argument`), so a new `pip install "splicetrail[api]"` gave a server that failed even `/health/live`. The `api` and `full` extras now require `opentelemetry-api<1.46`.

### Changed
- The PyPI publish workflow authenticates with the `PYPI_API_TOKEN` secret of the `pypi` environment, falling back to trusted publishing when it is absent.

## [0.3.1] - 2026-11-15

### Added
- PyPI publishing workflow (`.github/workflows/publish.yml`): publishing a GitHub release builds the sdist and wheel, checks the tag against the package version and uploads to PyPI with trusted publishing. Release steps are in CONTRIBUTING.md.

### Fixed
- The benchmark downloader sent requests' default User-Agent, which Kaggle answers with 404 with or without a token, so every token looked revoked. It now sends a `splicetrail` User-Agent and the download works.

### Changed
- README benchmark tables re-measured on 0.3.0 (CASIA v2 and copy-move rows).

## [0.3.0] - 2026-11-13

This release reworks the matching pipeline and makes the REST API safe to
expose. On the synthetic benchmark
(`python -m splicetrail.bench.runner --n 20 --negatives 20`) localization IoU goes from
0.48 to 0.85, detection AUC from 0.74 to 0.96, and time per image from 41 s to
0.6 s. With JPEG q85 it reaches IoU 0.78 / AUC 0.95.

### Breaking changes
- **Descriptor rework**: patches are described by their normalized luminance pattern instead of the composite descriptor. Index files from 0.2.x can't be loaded; re-index.
- **Per-patch `probability` is now `fit_p_value`** (API `best_match`, JSON report). It is a goodness-of-fit pre-filter, not a match probability; decisions are made per region by NFA.
- **JSON report schema 2.2** (`fit_p_value`, per-region `log10_nfa`/`significant`, `localization.detection_score` is `-log10(NFA)`, input hashes); readers of the earlier 1.x schema need updating.
- **Python 3.8 is no longer supported**; 3.9 to 3.13 are.
- **`splicetrail serve` binds to `127.0.0.1` by default** (was `0.0.0.0`). Pass `--host 0.0.0.0` and set `SPLICETRAIL_API_KEY` to serve other machines.
- The API caps `/index` and `/match` uploads at 500,000 pixels by default (was 50 megapixels; `SPLICETRAIL_MAX_IMAGE_PIXELS`), keeps at most 1000 targets unless `SPLICETRAIL_MAX_TARGETS` says otherwise, no longer lists target ids in `/health` or file paths in `/targets`, and refuses `photodna` without an API key.
- `scoring_mode="bayes"`, the LSH pre-filter, `ShardedIndex`, `LearnedDescriptor`, the GPU path and their config fields are removed (see Removed).

### Security
- **API key**: with `SPLICETRAIL_API_KEY` set, every endpoint except `/health/live` and `/health/ready` needs a matching `X-API-Key` header (401 otherwise), including `/docs` and `/openapi.json`. Starting on a non-loopback address without a key logs a warning.
- Uploads over 50 MB are refused from `Content-Length` before the body is read, and cut off while streaming when there is none (413). The pixel cap is checked before decoding, and PIL's process-wide decompression-bomb limit is no longer changed on import.
- A request waits at most `SPLICETRAIL_LOCK_TIMEOUT` seconds (default 30) for the engine, then gets 503 with `Retry-After`; image decoding runs off the event loop too.
- `/hash?algorithm=photodna` is refused (403) unless both `SPLICETRAIL_API_KEY` and `SPLICETRAIL_PHOTODNA_KEY` are set, so only key holders can send images to Microsoft.
- Unexpected errors return a fixed message and a request id (also in `X-Request-ID`); details go to the server log only. `/hash` no longer echoes exception text, and `/match` returns only its own input-check messages as 400.
- With `SPLICETRAIL_API_KEY` set, `/health/ready` (which needs no key) returns only its status to callers without the key; target count, index size and free space need the key.
- Docker: compose publishes the API on the host's `127.0.0.1` only and passes `SPLICETRAIL_API_KEY` through; nginx allows 51 MB bodies for multipart framing.

### Added (release)
- **Persistent API index**: `SPLICETRAIL_INDEX_DIR` loads the index at startup and saves it after every index and delete, as a complete snapshot switched in atomically; indexed images are kept there as lossless PNGs. The Docker image sets it to `/data`. `/health/ready` checks that the directory is writable and reports free space; `/health` reports `max_targets` and `persistent`. Snapshots name images relative to the directory, so it can be moved or copied. A target whose image file is missing at startup is logged, shown with `image_available: false` in `/targets` and listed in `/match`'s `unavailable_targets`. An index directory the server can't write to stops startup with a one-line message naming it (create a bind-mounted `./data` before `docker run`; Docker makes a missing one owned by root).
- Benchmark runner `--query-scales` and `--thorough`, and `python -m splicetrail.bench.index_size` (flat vs IVF-PQ size and search time), so the README's numbers can be reproduced.
- Python 3.9 to 3.13 support; CI tests every version with every extra, plus lint (ruff, black, mypy with pinned versions) and build (`twine check`) jobs. mypy is clean.

### Changed (release)
- `python -m splicetrail test` explains that it needs a source checkout and pytest, and exits 1, instead of failing with a traceback. `python -m splicetrail match` no longer suggests a nonexistent `[cli]` extra.
- Install hints quote extras (`pip install "splicetrail[hash]"`), which zsh needs.
- Packaging: SPDX license metadata (`license = "Apache-2.0"`, `license-files`), `setuptools>=77`; the unused `requirements-lock.txt` is gone.
- The API uses a lifespan handler instead of the deprecated `on_event`.
- Docs: API key, server settings, persistence and status codes in `docs/API.md` and the README; Kubernetes example runs one replica (the index is per process); every benchmark number names its reproducing command; `thorough` measured at about 9x the default time (was stated as 13x); IVF-PQ re-measured (3.6x smaller, about 45x faster search on 200,000 descriptors); SECURITY.md reports go through GitHub private vulnerability reporting.
- `/match` with `target_ids` naming a target that isn't indexed returns 404 listing the unknown ids (was 200 with `detected: false`).
- `/health/live` and `/health/ready` accept `HEAD` (was 405).
- Benchmark runner table header no longer runs `det_auc` and `sec_per_image` together.

### Fixed
- **Targets indexed before PCA training were unmatchable.** PCA was fitted part-way through indexing, so earlier targets kept random-projection descriptors while queries used PCA. The descriptor no longer has any trained state.
- **`splicetrail index` + `splicetrail search` compared descriptors from different spaces**, because the trained projection wasn't saved with the index. Indexes are now saved as a bundle (`ForensicsEngine.save` / `ForensicsEngine.load`) that includes the config.
- **Deleting a target didn't delete anything.** `remove_target`, LRU eviction and `DELETE /targets/{id}` left the vectors in FAISS, where they kept using nearest-neighbour slots. The index now uses `IndexIDMap2` and really removes them.
- **The default entropy filter dropped most patches**, and values of 3.0 or more (as in the old README) dropped all of them, because a 3x3 patch can't reach 3 bits with 8 bins. Entropy filtering is now off by default, and an unreachable threshold is rejected.
- **Per-patch "probability" decided matches**, but a 12-parameter color fit on 27 numbers passes for about half of unrelated textured 3x3 pairs. Decisions are now made per region (see NFA below). The JSON report renames the field to `fit_p_value`.
- **Recolors that clip at 0 or 255** broke the affine model on exactly the copied pixels. Clipped pixel pairs are now left out of the fits and tests.
- **Coherent regions mixed target images** (one offset across different targets formed one cluster) and could chain slowly drifting offsets into one huge cluster. Regions are now formed per target and per pyramid scale, around offset peaks.
- The chi-square tail used `1 - cdf`, which rounds to 0 long before the true value. It now uses the survival function.
- The REST API ran indexing and matching on the event loop, which blocked health checks; they now run in a worker thread. Auto-generated image ids (`img_{count}`) collided after deletions; they're now random.
- Index files are written with `os.replace` from the same directory (actually atomic). The old version deleted the existing files first, and loading still supported pickle.
- API docs and README sent `image_id`, `target_ids` and `return_heatmap` as form fields, which the API ignored; they're query parameters.
- `python -m splicetrail.bench.download` with an expired or revoked Kaggle token retries once without the token and otherwise exits with a message saying how to refresh the token, instead of a raw HTTP 404.
- The `bench` and `full` extras install `six`, which `kaggle` 2.2.x imports without declaring; without it the kaggle client failed with `No module named 'six'`.

### Added
- **Perceptual image hashes for checking images against known-hash lists** (`splicetrail.hashing`, `splicetrail hash`, `POST /hash`). PDQ (Meta's `pdqhash`, the format of ThreatExchange lists), pHash (`imagehash`) and, if you install libpHash yourself (GPLv3, never shipped), libpHash's `ph_dct_imagehash` as `phash-lib`. Lists are CSV (`algorithm,hash,id`); matches are within 31 bits for PDQ and 10 for pHash, PDQ hashes below quality 50 are skipped, and `--thorough` also hashes the eight rotations and flips. PDQ is checked against Meta's published reference hashes. Optional extra: `pip install "splicetrail[hash]"`.
- `python -m splicetrail.bench.hash_robustness`: how far the hashes move under resizing, JPEG 70, a colour grade and a 5% crop on the benchmark photos, and how close unrelated photos come. On these 13 photos pHash's edited copies stay within 2 bits and unrelated photos are at least 20 apart; PDQ stays within its published 31 except on the brick texture halved in size (58). Numbers in the README.
- Optional PhotoDNA lookups (`splicetrail.photodna`, `--algorithm photodna`) for PhotoDNA licensees with a Cloud Service key in `SPLICETRAIL_PHOTODNA_KEY`. The image is sent to Microsoft, only when `photodna` is named. Tested against a mocked service only.
- `splicetrail.hashing` takes uint8, uint16, other integer, bool and float arrays without stretching them: floats are read as 0..1 or 0..255, uint16 as 0..65535, and anything outside those ranges is refused. Stretching would let a dark frame pass PDQ's quality check. `splicetrail hash --json` names the field `hash`, as `/hash` and the report do, and replaces the output file only once the new one is fully written.
- The JSON forensic report (schema 2.2) records each input image's perceptual hashes next to its SHA-256.
- **Region-level verification with an a-contrario NFA** (`splicetrail.verification.nfa`). Each cluster gets one 3x3 color transform fitted over all its pixels, keeps the patches that agree with it, and is scored by its Number of False Alarms. `MatchResult.significant_regions`, `CoherentRegion.log10_nfa`, `.significant`, `.color_M`, `.color_b`, `Config.max_nfa`.
- `MatchResult.localization`: footprint of the significant regions in source coordinates.
- `Match.target_scale`: pyramid level a match came from. Pyramid matches cluster in that level's coordinates, so downscaled copies form proper regions.
- `ANNIndex.remove`, batched `ANNIndex.search`.

### Changed
- **Descriptor**: normalized luminance pattern (`LuminanceDescriptor`), vectorized. It replaces the five-part composite plus 256-d random projection or PCA. It beat the composite under JPEG in the comparison behind this change and costs far less. Flat patches are always dropped.
- The per-patch pre-filter fits grey-level gain and offset (2 parameters) in one batched call instead of a Python IRLS loop per candidate.
- Defaults chosen by benchmark: `patch_size=5`, `k_neighbors=8`, `distance_threshold=0.5`, `min_probability=0.01`, `entropy_threshold=None`.
- JSON report schema 2.0: `fit_p_value`, per-region `log10_nfa` and `significant`, `result.detected`; `localization.detection_score` is now `-log10(NFA)` of the best region (area moved to `area_fraction`).
- Heatmaps paint each match's footprint instead of a single pixel.
- Entropy is computed with one `bincount` instead of a per-patch loop.
- CLI: `splicetrail index -o PREFIX` writes a bundle; `splicetrail search` loads it and reloads patches from the indexed files. `match`/`search` print significant regions with their NFA.
- CLI `-e/--entropy` now defaults to the config (so `SPLICETRAIL_ENTROPY_THRESHOLD` applies); pass `-e 0` to turn the filter off explicitly.

### Removed
- **Bayes-factor pipeline** (`scoring_mode="bayes"`: `engine_bayes`, Bayes-factor scorer, natural-image priors, 4-D Hough, persistence peaks, loopy BP, RG-trajectory term, Zernike and persistence descriptors, `scripts/train_priors.py`, `scripts/benchmark.py`, `scripts/synthetic_corpus.py`). The "calibrated" Bayes factor compared densities from different spaces with no Occam penalty, its BP graph construction was quadratic in Python, and the NFA replaces it.
- **LSH pre-filter** (`HybridIndex`, `datasketch`): MinHash/Jaccard is the wrong similarity for real-valued vectors, and exact FAISS search on 25-dimensional descriptors is faster anyway.
- **`ShardedIndex`**: local mode spun up a thread pool per query patch, and remote mode had no server to talk to.
- **`LearnedDescriptor`** (ImageNet ResNet on upscaled 3x3 patches; no photometric invariance) and the `learned`/`phase3` extras.
- **GPU path** (`splicetrail.acceleration`, `use_gpu`): only the entropy step ran on the GPU.
- Config fields `descriptor_dim`, `descriptor_spatial_pooling`, `auto_train_pca`, `pca_train_samples`, `scale_weights`, `lsh_*`, `use_gpu`, `use_learned_descriptors`, `learned_model`, `distributed_enabled`, `num_shards`, `scoring_mode`, `aggregation_mode`, `priors_dir`. `SpatialAggregator.find_regions`, `SpatialCoherenceVerifier(min_cluster_probability=...)`.
- Index files from earlier versions can't be loaded (they were in a different descriptor space anyway); re-index.

### Added (measurement and evidence)
- **Real-data benchmarks** (`splicetrail.bench.datasets`): splices between real photos (scikit-image's public-domain set), CASIA v2 cross-image splices with their actual donor images (donor vs host decided from pixels, never by SpliceTrail), and a CSV manifest for your own data. `python -m splicetrail.bench.download casia2` fetches CASIA v2 from Kaggle.
- **NFA calibration** (`splicetrail.bench.calibration`, `runner --calibrate`): false regions per image pair against the NFA threshold, next to recall, from a single pass.
- **False discovery rate across searches**: `splicetrail.verification.nfa.fdr_select` (Benjamini-Hochberg over every region hypothesis) and `splicetrail scan INDEX IMAGES... --fdr Q`. Regions carry `n_tests` and `log10_p`; results carry `stats["n_tests"]`.
- Tried and dropped because they didn't hold up on the calibration benchmark: per-patch "rarity" chance rates in the NFA (either lost half the recall on JPEG photos or broke the false-alarm guarantee) and a sensor-noise residual check (JPEG removes chroma noise; luminance residuals are already correlated by the matching itself).

### Added (geometry and photometry)
- **Copy-move within one image**: `ForensicsEngine.match_self(image)`. A region-level ratio test (the best competing offset's support sets the chance rate) keeps repetitive texture from passing as copies: on real-photo copy-moves at JPEG 90, false regions fell from 1.4 to 0.02 per image at NFA < 10^-3, detection AUC rose from 0.86 to 0.94, recall is about 0.5. Synthetic benchmark: IoU 0.83, detection AUC 1.0. Two-image search doesn't use the ratio test (there it only cost recall).
- **JPEG-aware noise**: `splicetrail.jpeg.quantization_sigma` reads a file's quantization tables; pairs are tested against base noise plus both sides' rounding error. `index_target(..., jpeg_sigma=)` (read from `image_path` when omitted), `match(..., jpeg_sigma=)`; CLI and API do it automatically. Photo splices at JPEG 75: IoU 0.72 -> 0.76 with no false regions.
- **Rotation-invariant matching (experimental, off by default)**: `Config(rotation_invariant=True)` - first with a canonical patch orientation (intensity centroid), since replaced by rings (see above), plus rigid-transform clustering; `Match.rotation`, `CoherentRegion.rotation`. About 2/3 of arbitrarily rotated photo copies found, 5-30 s per image (rigid clustering made ~4x faster: no per-seed de-duplication, 64 seeds per round).
- Benchmark: `--task copymove`, `--rotation`, `--flip`, `--curve` (tone curves) options; CASIA v2 `Tp_S` copy-moves.
- Tried and dropped: isotonic tone-curve fitting (the affine fit already handles strong Curves/gamma edits as well or better).

### Added (collections and review)
- **Mirrored copies** (on by default at first, now part of `thorough`): the mirrored query is searched too (`Match.mirrored`, `CoherentRegion.mirrored`; `Config(flip_invariant=False)` to disable). Photo splices with half the fragments mirrored: recall 0.45 -> 0.90, AUC 0.80 -> 0.96, false regions unchanged; copy-move on real photos: no extra false alarms. Doubles search time.
- **Fast default, thorough on request.** The default checks the common edits (cut out or cropped, recolored, recompressed, shrunk); mirroring is now off by default (2.1 s instead of 3.3 s per 192 px photo pair). `Config(thorough=True)` / `--thorough` / `SPLICETRAIL_THOROUGH` adds mirrored and enlarged copies and a second, ring-based search for rotated ones, combined into one result with every NFA multiplied by the number of searches. Photo splices (20 + 20), found at NFA 1e-3: ordinary 95% default / 90% thorough; rotated and mirrored 0% default / 50% thorough (75% at NFA 1, IoU 0.70); no false regions in any run, nor on 60 more unrelated pairs with thorough. Thorough takes about 27 s per pair. Copy-move under thorough adds mirroring but no rotation or scaling; rotation combined with rescaling isn't searched. One copy found by several passes is reported once (overlapping regions on the same target are merged, strongest kept), the forensic report records `thorough`, and indexes saved before this change load as not thorough even with `SPLICETRAIL_THOROUGH` set (they keep the mirroring they were saved with).
- **Rotation mode compares rings, not reoriented squares.** Each patch is colour samples on four rings around its centre; the descriptor is the rings' angular Fourier magnitudes (unchanged by rotation), each match's turn is measured by aligning the rings, and the target is read at that turn for the fits. Tracing rotated photo splices showed the old design (each patch resampled in its own intensity-centroid orientation, from a 10 px disc that ran into host pixels near a fragment's edge) put the true partner in the 8 nearest neighbours for 36% of interior patches; rings give 58%, and the measured angle is within 10 degrees for 99% of true matches (82% before). Rotated photo splices (20 + 20): found at NFA 1e-3 50% -> 60%, IoU 0.34 -> 0.51, AUC 0.84 -> 0.995, no false regions; none on 60 more unrelated pairs. Matches carry the rings' footprint, so regions reach the copy's edges; copy-move drops regions turning about a point inside both copies (round objects with a radial pattern); bundles record their descriptor, so an index built with the other one is refused.
- **Copies drowned by chance matches at the same offset.** An offset cluster held the copy plus stray matches anywhere else in the image that happened to share its offset; the region's box then spanned half the image and the copy's NFA came out like chance (found while looking at exact 47x47 translation copies CoMoFoD missed). Each cluster is now split into spatially connected parts, scored separately, in cross-image search, and the test count includes the region-size choice that splitting makes (about log2(w) x log2(h) more hypotheses): CASIA splices (20 + 20) found at NFA 1e-3 40% -> 50%, AUC 0.72 -> 0.84, false regions 0.025 -> 0. Copy-move search keeps the old behaviour: there, splitting also found objects that genuinely repeat within a photo (identical printed coasters, rows of windows) and flagged 12-28% of untouched CoMoFoD and COVERAGE originals. A rule dropping regions whose content backs a second offset fixed CoMoFoD but cut photo copy-move recall from 72% to 43%, so it was reverted; telling a copy from a repeated object needs a better model.
- Benchmarks: **COVERAGE** (copy-moves next to similar but genuine objects; originals as negatives) and **CoMoFoD** (120 base cases, `--category`). COVERAGE's Kaggle copy has no masks, so the mask is the exact difference from the original: it marks the pasted copy only, so these runs report recall of the copy rather than IoU, and a region counts as found when either half is on the copy (CASIA copy-moves get the same treatment).
- **The copy-move "false alarm" was a real duplicate in a benchmark photo.** scikit-image's `grass` already contains a cloned area (rows 47-77 reappear 162 px lower, correlation 0.91), and SpliceTrail found it in crops that covered both copies. A copy-move search over every benchmark photo at full size found one more (`gravel`, a strip repeated 273 px lower). Copy-move samples now skip both. Splices are unaffected (donor and host are always different photos).
- **Symmetric objects no longer read as mirrored copy-moves.** The same scan flagged the retina photo: its circular rim matched its own mirror image. `match_self` now drops mirrored regions whose two halves sit side by side on the same rows, the way the halves of a left-right symmetric object do (faces, facades, round objects). A mirrored copy pasted right next to its source at the same height looks exactly like that and is missed: 1 of 40 in the mirrored copy-move benchmark (found at NFA 1e-3: 72.5% -> 70%; false regions stay at 0).
- `splicetrail.bench.download` also reads the token from `KAGGLE_ACCESS_TOKEN`.
- **Matching is 2-2.5x faster, same results.** Candidates stay as arrays: offset clustering runs on integer cell keys with one searchsorted for the neighbours, only the clusters that get scored are built, and `MatchResult.matches` is a `MatchList` that makes a `Match` object only when one is read (a CASIA pair verifies ~1.9M chance matches; building an object for each cost more than the search). Source-side grey levels and clip masks are computed once per patch, and the plain and mirrored search passes run on two threads. One CASIA pair: 61 s -> 26 s; region outputs on a fixed set of searches are identical.
- Bundles saved before JPEG-aware noise (4 fields per target) failed to load; they load again, with no JPEG noise for those targets.
- `Config(rotation_invariant=True)` raised once the pyramid became the default. Rotation mode now turns the pyramid off with a warning.
- JSON report schema 2.1: regions carry `mirrored`, `source_scale` and `rotation_degrees`, and `offset` is null for mirrored or rescaled regions (it was in search-pass coordinates, so it didn't map source to target). The recorded config now includes the search settings (`flip_invariant`, `query_scales`, `pyramid_scales`, `rotation_invariant`, `index_type`, `ivf_nprobe`). The API's region info gets the same fields.
- With mirroring on, a search that formed no region returned no heatmap; it falls back to the best matches again. The per-pass heatmaps that were thrown away aren't computed any more.
- Target patches are cut from the uint8 pixels and only the selected ones converted, instead of converting a whole pyramid level per lookup.
- `ForensicsEngine.load(..., ivf_nprobe=N)` now reaches the loaded index, and `config.index_type` reports the index actually loaded.
- **Donor pyramid on by default**, at scales 1, 0.75 and 0.5 (was off, at 1/0.5/0.25/0.125). CASIA v2, 60 + 60 pairs: IoU 0.27 -> 0.37, recall 0.29 -> 0.39, AUC 0.72 -> 0.77, false regions unchanged, +17% time. `splicetrail serve` no longer forces it off unless `--no-pyramid` is given.
- `Config.query_scales`: also search the questioned image shrunk, for copies that were enlarged before pasting (`Match.source_scale`). Off by default: on 14 resized CASIA v2 splices it found 5 instead of 4 at 1.7x the time.
- **Visual HTML report**: `splicetrail.visual.render_html`, `splicetrail match --html report.html` - verdict, both images with matching region outlines, region table with NFA and color transform, heatmap, cues, input hashes; self-contained, light/dark.
- **Provenance graph**: `splicetrail.provenance.build_provenance` and `splicetrail provenance DIR [--copy-moves] [--json] [--dot]` - which images share regions, under FDR control across the collection. Links are undirected on purpose.
- **Compressed index for large collections, on by default**: `index_type="ivfpq"` - FAISS IVF-PQ, trained once `ivf_train_size` (50,000) patches are in, exact until then; deletes and save/load supported. 200k descriptors: 5x smaller, 22x faster search. Real-photo splices with it forced on: identical IoU, recall and false-alarm rate to the exact index. `index_type="flat"` stays exact.
- Tried and removed: a sparse "seed" index (every 4th target position, regions filled in densely). Sparsifying the target changes the statistics the NFA relies on, and none of three chance models held up on real photos (2-13 false regions per pair against 0 for the dense index). Compressing the dense index keeps the statistics intact instead.
- Targets now store their pixels (uint8, per pyramid level) instead of a float32 patch per position: about 100x less memory per indexed image.
- Copy-move's ratio test vectorized (about 3x faster `match_self`).
- Saved bundles now refuse overrides of `index_type` and `rotation_invariant` on load (they shape the stored index).
- Tried and removed: a closed-form learned linear descriptor (LDA-style projection of the luminance pattern). It won on isolated patch pairs (recall at 0.1% false matches 0.64 -> 0.75 at 5x5) but not end to end: 8 dimensions lost recall (0.90 -> 0.825 at JPEG 75), 16 tied. Nearest-neighbour retrieval, not pair separation, is what the engine needs.
- Donor-free tampering cues (TruFor, Noiseprint++) not integrated: their licence forbids profit-oriented use and their weights host was unreachable, so nothing could be tested.

### Measured on real data
- **CASIA v2** cross-image splices (60 + 60 pairs): SpliceTrail IoU 0.27, precision 0.98, recall 0.29, AUC 0.72; RootSIFT + RANSAC IoU 0.18, precision 0.95, recall 0.19, AUC 0.82. One false region across 120 pairs. Much harder than the generated benchmarks; resized/rotated splices are the likely gap.
- Tried and not kept: a copy-move ratio test restricted to a region's own agreeing patches (photo copy-moves: recall 0.47 -> 0.37, AUC 0.96 -> 0.88).

### Added (before the rework)
- **JSON forensic report** (`splicetrail.report`): versioned, audit-defensible report with input SHA-256s, config, localization, the recovered affine color transform `(M,b)`, and image-level `cues`. Written via `splicetrail match -j report.json`. Schema 1.1.
- **Scale-inconsistency forensic cue** (`splicetrail.scale`): native-scale (effective-resolution) estimation plus a resize/resampling-detection signal, surfaced in the report under `cues.scale_inconsistency` with an anomaly bounding box.
- **Spatial-density localization** (`splicetrail.aggregation.localize`): keep the largest connected component of the matched footprints; the component's area fraction is the image-level detection score.
- **Larger-patch support**: `Config.descriptor_spatial_pooling` (compute descriptors directly on the whole patch instead of pooling 3x3 sub-patches - much faster at larger sizes); `patch_size` range widened from 3-6 to 3-16.
- **Benchmark harness** (`splicetrail.bench`): synthetic recolored-splice generator, localization/detection metrics, RootSIFT+RANSAC baseline, and a runner (`python -m splicetrail.bench.runner`). Requires the `bench` extra.

### Changed (before the rework)
- `Match` now carries the recovered affine color transform `(M, b)` (previously computed for scoring then discarded).
- CLI `match`/`serve` `--patch-size` now accepts 3-16.

## [0.2.1] - 2026-06-05

### Fixed
- **Affine verifier crash**: `_solve_huber` could raise `UnboundLocalError` on a singular system (e.g. constant patch with regularization disabled) because `rss` was assigned only after the matrix inversion; it is now initialized from the L2 solution and fails gracefully.
- **Non-deterministic sharding**: `ShardedIndex` used the built-in `hash()`, which is salted per process (`PYTHONHASHSEED`), so the same `image_id` could map to different shards across runs. Now uses a stable md5-based hash.
- **CLI duplicate indexing**: `splicetrail index` globbed both lowercase and uppercase patterns, indexing every image twice on case-insensitive filesystems. Globbed files are now de-duplicated.
- **API decompression-bomb gap**: the megapixel check only inspected the header before decoding; PIL's `Image.MAX_IMAGE_PIXELS` is now set so the cap is enforced at decode time too.
- **API error mapping**: the `/match` endpoint reported genuine server faults as HTTP 400; it now returns 400 only for `ValueError` and 500 otherwise, matching `/index`.

### Changed
- Validation exceptions (`ConfigurationError`, `InvalidImageError`, `ImageSizeError`, `ImageFormatError`) now subclass `ValueError` in addition to `SpliceTrailError`, restoring backward-compatible `except ValueError` handling.
- Renamed the internal `IndexError` exception to `IndexStoreError` to stop shadowing the Python built-in.

### Known limitations
- In `scoring_mode="bayes"`, `max_targets` LRU eviction is not enforced (the Bayes engine keeps its own target stores). To be addressed in the v1 redesign.

## [0.2.0]

### Added
- **Image Pyramids**: Multi-scale analysis with configurable pyramid levels (1x, 0.5x, 0.25x, 0.125x) for scale-invariant matching
- **256-dimensional descriptors**: Upgraded from 128-dim for better discrimination
- **LSH Pre-filtering**: Optional Locality Sensitive Hashing for sublinear search time on large indexes (requires `datasketch`)
- **REST API**: FastAPI-based web service with endpoints for indexing, matching, and target management
- **Spatial Coherence Verification**: Clusters matches by translation consistency to dramatically reduce false positives
- `splicetrail serve` CLI command to start the API server
- Hybrid index combining LSH pre-filtering with FAISS search
- `CoherentRegion` dataclass with bounding boxes and confidence scores

### Changed
- Default descriptor dimension increased from 128 to 256
- Improved coordinate mapping for pyramid-indexed targets
- Enhanced match results include coherent regions

### Technical Details
- `ImagePyramid` class for multi-resolution image processing
- `PyramidPatchCollection` with original coordinate mapping
- `LSHPreFilter` using MinHash for fast candidate selection
- `HybridIndex` combining LSH + FAISS for optimal speed/accuracy tradeoff
- FastAPI endpoints with Pydantic models for type safety

## [0.1.0]

### Added
- Core patch extraction with entropy-based filtering
- Photometric-invariant descriptors (difference vectors, chromaticity, LBP, rank-order, gradient histogram)
- FAISS-based approximate nearest neighbor search
- Affine color transform verification with Huber loss (robust to JPEG artifacts)
- Chi-square probability model for match scoring
- Spatial aggregation into forensic heatmaps
- CLI commands: `match`, `index`, `search`
- Python API via `ForensicsEngine`
- Auto-train PCA for descriptor dimensionality reduction
- Support for patch sizes 3x3 through 6x6
- JSON metadata storage (secure, replaces pickle)

### Technical Details
- 128-dimensional descriptors (configurable)
- Vectorized patch extraction using numpy stride tricks
- Optimized IRLS solver for Huber loss
- Memory-efficient target storage (patches only, not full images)
