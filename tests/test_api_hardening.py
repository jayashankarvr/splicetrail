"""Tests for the API's exposure guards: auth, limits, timeouts, persistence."""

import asyncio
import io
import logging
import os
import subprocess
import sys
import threading
import time
from unittest import mock

import numpy as np
import pytest
from PIL import Image

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from splicetrail import Config, ForensicsEngine  # noqa: E402
import splicetrail.api as api  # noqa: E402
from splicetrail.api import create_app  # noqa: E402
from splicetrail.bench.synthetic import make_recolored_splice  # noqa: E402
from splicetrail.search.index import ANNIndex  # noqa: E402

KEY = "test-key-123"


@pytest.fixture(autouse=True)
def _plain_server(monkeypatch):
    for name in (
        "SPLICETRAIL_API_KEY",
        "SPLICETRAIL_INDEX_DIR",
        "SPLICETRAIL_MAX_TARGETS",
        "SPLICETRAIL_MAX_IMAGE_PIXELS",
        "SPLICETRAIL_LOCK_TIMEOUT",
        "SPLICETRAIL_PHOTODNA_KEY",
        "SPLICETRAIL_CORS_ORIGINS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def sample():
    return make_recolored_splice(seed=0, image_size=96, fragment_size=24)


def _png(array):
    buf = io.BytesIO()
    Image.fromarray(array).save(buf, format="PNG")
    return ("image.png", buf.getvalue(), "image/png")


# --- 1. API key --------------------------------------------------------------


def test_api_key_required_when_set(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    client = TestClient(create_app())
    for path in ("/", "/health", "/targets", "/config", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 401, path
        assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(path, headers={"X-API-Key": KEY}).status_code == 200, path
    r = client.post("/index", files={"file": ("x.png", b"x", "image/png")})
    assert r.status_code == 401
    assert client.delete("/targets/x").status_code == 401
    # Probes stay open so container health checks work.
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200


def test_no_api_key_means_open():
    client = TestClient(create_app())
    assert client.get("/targets").status_code == 200


def test_api_key_uses_constant_time_compare(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    client = TestClient(create_app())
    with mock.patch.object(api.hmac, "compare_digest", return_value=True) as cmp:
        assert client.get("/targets", headers={"X-API-Key": "x"}).status_code == 200
    cmp.assert_called_once_with(b"x", KEY.encode())


# --- 2. bind -----------------------------------------------------------------


@pytest.mark.parametrize(
    "host,loopback",
    [("127.0.0.1", True), ("::1", True), ("localhost", True), ("0.0.0.0", False)],
)
def test_is_loopback(host, loopback):
    assert api._is_loopback(host) is loopback


def _run_server_logs(caplog, host):
    with mock.patch.dict(sys.modules, {"uvicorn": mock.MagicMock()}):
        with caplog.at_level(logging.WARNING, logger="splicetrail.api"):
            api.run_server(host=host)
    return caplog.text


def test_public_bind_without_key_warns(caplog):
    assert "without SPLICETRAIL_API_KEY" in _run_server_logs(caplog, "0.0.0.0")


def test_bind_warning_reaches_stderr_without_logging_setup():
    code = (
        "import sys\n"
        "from unittest import mock\n"
        "sys.modules['uvicorn'] = mock.MagicMock()\n"
        "import splicetrail.api as a\n"
        "a.run_server(host='0.0.0.0')\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPLICETRAIL_")}
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "without SPLICETRAIL_API_KEY" in done.stderr


def test_loopback_or_keyed_bind_does_not_warn(caplog, monkeypatch):
    assert "without SPLICETRAIL_API_KEY" not in _run_server_logs(caplog, "127.0.0.1")
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    assert "without SPLICETRAIL_API_KEY" not in _run_server_logs(caplog, "0.0.0.0")


def test_serve_defaults_to_loopback(monkeypatch):
    pytest.importorskip("click")
    from click.testing import CliRunner

    from splicetrail.cli import cli

    with mock.patch.object(api, "run_server") as run:
        assert CliRunner().invoke(cli, ["serve"]).exit_code == 0
    assert run.call_args.kwargs["host"] == "127.0.0.1"

    from splicetrail import __main__ as entry

    monkeypatch.setattr(sys, "argv", ["splicetrail", "serve"])
    with mock.patch.object(api, "run_server") as run:
        entry.main()
    assert run.call_args.kwargs["host"] == "127.0.0.1"


# --- 3. no stalls ------------------------------------------------------------


def test_busy_engine_gives_503_and_health_stays_up(sample, monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_LOCK_TIMEOUT", "0.2")
    client = TestClient(create_app())
    started, release = threading.Event(), threading.Event()

    def slow_index(self, *args, **kwargs):
        started.set()
        release.wait(10)
        return 1

    results = {}
    with mock.patch.object(ForensicsEngine, "index_target", slow_index):
        worker = threading.Thread(
            target=lambda: results.setdefault(
                "index", client.post("/index", files={"file": _png(sample.donor)})
            )
        )
        worker.start()
        try:
            assert started.wait(10)
            t0 = time.monotonic()
            assert client.get("/health/live").status_code == 200
            assert client.get("/health").status_code == 200
            assert time.monotonic() - t0 < 2
            r = client.post("/match", files={"file": _png(sample.tampered)})
            assert r.status_code == 503
            assert r.headers["Retry-After"] == "1"
        finally:
            release.set()
            worker.join(10)
    assert results["index"].status_code == 200


def test_pixel_cap(sample, monkeypatch):
    client = TestClient(create_app())
    big = np.zeros((800, 800, 3), dtype=np.uint8)  # 640k > default 500k
    r = client.post("/index", files={"file": _png(big)})
    assert r.status_code == 413 and "Maximum 500000 pixels" in r.json()["detail"]
    assert client.post("/match", files={"file": _png(big)}).status_code == 413

    monkeypatch.setenv("SPLICETRAIL_MAX_IMAGE_PIXELS", "1000")  # sample is 96x96
    client = TestClient(create_app())
    assert client.post("/index", files={"file": _png(sample.donor)}).status_code == 413


# --- 4. early size rejection -------------------------------------------------


def _drive(guard, headers, chunks):
    """Run an ASGI request through ``guard``; return (status, chunks pulled)."""
    pulled, sent = [], []
    queue = list(chunks)

    async def receive():
        body = queue.pop(0)
        pulled.append(body)
        return {"type": "http.request", "body": body, "more_body": bool(queue)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/index", "headers": headers}
    asyncio.run(guard(scope, receive, send))
    return sent[0]["status"], pulled


async def _drain_app(scope, receive, send):
    while (await receive()).get("more_body"):
        pass
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_content_length_rejected_before_reading():
    inner = mock.AsyncMock()
    guard = api._RequestGuard(inner, api_key=None, body_limit=100)
    status, pulled = _drive(guard, [(b"content-length", b"101")], [b"x" * 101])
    assert status == 413 and pulled == [] and not inner.called


def test_streamed_body_cut_off_at_limit():
    guard = api._RequestGuard(_drain_app, api_key=None, body_limit=100)
    status, pulled = _drive(guard, [], [b"x" * 60] * 10)
    assert status == 413 and len(pulled) == 2  # stopped at the chunk past 100
    status, _ = _drive(guard, [], [b"x" * 50, b"x" * 50])
    assert status == 200


def test_chunked_upload_over_limit_is_413(monkeypatch):
    monkeypatch.setattr(api, "MULTIPART_OVERHEAD", 0)
    monkeypatch.setattr(api, "MAX_FILE_SIZE", 10_000)
    client = TestClient(create_app())

    def body():
        yield (
            b"--B\r\nContent-Disposition: form-data; name=file; filename=x.png\r\n"
            b"Content-Type: image/png\r\n\r\n"
        )
        for _ in range(100):
            yield b"x" * 1000
        yield b"\r\n--B--\r\n"

    r = client.post(
        "/index",
        content=body(),
        headers={"Content-Type": "multipart/form-data; boundary=B"},
    )
    assert r.status_code == 413


def test_upload_read_stops_at_limit_plus_one():
    class Upload:
        def __init__(self, size):
            self.left, self.read_total = size, 0

        async def read(self, n):
            n = min(n, self.left)
            self.left -= n
            self.read_total += n
            return b"x" * n

    upload = Upload(5_000_000)
    with pytest.raises(api.HTTPException) as e:
        asyncio.run(api.read_upload(upload, limit=1000))
    assert e.value.status_code == 413 and upload.read_total == 1001
    assert len(asyncio.run(api.read_upload(Upload(1000), limit=1000))) == 1000


# --- 5. bounded growth -------------------------------------------------------


def test_default_target_cap():
    client = TestClient(create_app())
    assert client.get("/health").json()["index"]["max_targets"] == 1000
    client = TestClient(create_app(Config(max_targets=None)))
    assert client.get("/health").json()["index"]["max_targets"] == 1000


def test_target_cap_evicts_oldest(sample, monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_MAX_TARGETS", "2")
    client = TestClient(create_app())
    for name, image in (
        ("a", sample.donor),
        ("b", sample.tampered),
        ("c", sample.donor[::-1].copy()),
    ):
        r = client.post(
            "/index", params={"image_id": name}, files={"file": _png(image)}
        )
        assert r.status_code == 200
    ids = [t["image_id"] for t in client.get("/targets").json()["targets"]]
    assert ids == ["b", "c"]


# --- 6. PIL global -----------------------------------------------------------


def test_import_leaves_pil_limit_alone():
    code = (
        "from PIL import Image\n"
        "before = Image.MAX_IMAGE_PIXELS\n"
        "import splicetrail.api\n"
        "print(before == Image.MAX_IMAGE_PIXELS)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "True"


def test_decompression_bomb_is_413(monkeypatch):
    buf = io.BytesIO()
    Image.new("RGB", (100, 100)).save(buf, format="PNG")
    # PIL raises DecompressionBombError at open past twice its own limit.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(api.HTTPException) as e:
        api.decode_image(buf.getvalue(), max_pixels=10**9)
    assert e.value.status_code == 413


def test_size_checked_before_decoding():
    buf = io.BytesIO()
    Image.new("RGB", (100, 100)).save(buf, format="PNG")
    with mock.patch.object(Image.Image, "convert") as convert:
        with pytest.raises(api.HTTPException) as e:
            api.decode_image(buf.getvalue(), max_pixels=9999)
    assert e.value.status_code == 413 and not convert.called


# --- 7. no leaking internals -------------------------------------------------


def test_500_is_generic_and_logged_with_request_id(sample, caplog):
    client = TestClient(create_app(), raise_server_exceptions=False)
    with mock.patch.object(
        ForensicsEngine, "match", side_effect=RuntimeError("secret /srv/path")
    ):
        with caplog.at_level(logging.ERROR, logger="splicetrail.api"):
            r = client.post("/match", files={"file": _png(sample.tampered)})
    assert r.status_code == 500
    body = r.json()
    assert body["detail"] == "Internal server error" and "secret" not in r.text
    assert r.headers["X-Request-ID"] == body["request_id"]
    assert body["request_id"] in caplog.text and "secret /srv/path" in caplog.text


def test_health_reports_counts_not_ids(sample):
    client = TestClient(create_app())
    client.post(
        "/index", params={"image_id": "hidden"}, files={"file": _png(sample.donor)}
    )
    r = client.get("/health")
    assert r.json()["index"]["target_count"] == 1 and "hidden" not in r.text


def test_targets_hide_server_paths(sample, tmp_path, monkeypatch):
    client = _persistent_app(monkeypatch, tmp_path)
    client.post(
        "/index", params={"image_id": "donor"}, files={"file": _png(sample.donor)}
    )
    r = client.get("/targets")
    (target,) = r.json()["targets"]
    assert set(target) == {"image_id", "shape", "image_available"}
    assert target["shape"] == {"height": 96, "width": 96}
    assert str(tmp_path) not in r.text and ".png" not in r.text


def test_match_400_uses_our_message_only(sample):
    from splicetrail.exceptions import InvalidImageError

    client = TestClient(create_app(), raise_server_exceptions=False)
    with mock.patch.object(
        ForensicsEngine, "match", side_effect=InvalidImageError("Image is all black")
    ):
        r = client.post("/match", files={"file": _png(sample.tampered)})
    assert r.status_code == 400 and r.json()["detail"] == "Image is all black"

    # A bare ValueError is not a validation message: it never reaches the client.
    with mock.patch.object(
        ForensicsEngine, "match", side_effect=ValueError("secret /srv/path")
    ):
        r = client.post("/match", files={"file": _png(sample.tampered)})
    assert r.status_code == 500 and "secret" not in r.text


def test_hash_errors_are_fixed_messages(caplog):
    from splicetrail import hashing
    from splicetrail.exceptions import DependencyError

    client = TestClient(create_app())
    image = {"file": _png(np.zeros((8, 8, 3), np.uint8))}
    with mock.patch.object(
        hashing._ALGORITHMS["pdq"],
        "compute",
        side_effect=DependencyError("secret /opt/lib missing"),
    ):
        r = client.post("/hash", params={"algorithm": "pdq"}, files=image)
    assert r.status_code == 501 and "secret" not in r.text
    assert 'pip install "splicetrail[hash]"' in r.json()["detail"]

    with mock.patch.object(
        hashing._ALGORITHMS["pdq"], "compute", side_effect=RuntimeError("secret boom")
    ):
        with caplog.at_level(logging.ERROR, logger="splicetrail.api"):
            r = client.post("/hash", params={"algorithm": "pdq"}, files=image)
    assert r.status_code == 502 and "secret" not in r.text
    request_id = r.headers["X-Request-ID"]
    assert request_id in r.json()["detail"] and "pdq" in r.json()["detail"]
    assert request_id in caplog.text and "secret boom" in caplog.text


def test_photodna_errors_are_fixed_messages(monkeypatch, caplog):
    from splicetrail import photodna

    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    monkeypatch.setenv("SPLICETRAIL_PHOTODNA_KEY", "secret-key")
    client = TestClient(create_app())
    call = dict(
        params={"algorithm": "photodna"},
        files={"file": _png(np.zeros((8, 8, 3), np.uint8))},
        headers={"X-API-Key": KEY},
    )
    with mock.patch(
        "splicetrail.photodna.PhotoDnaClient",
        side_effect=photodna.PhotoDnaError("secret endpoint http://10.0.0.1"),
    ):
        r = client.post("/hash", **call)
    assert r.status_code == 501 and "secret" not in r.text
    assert 'pip install "splicetrail[hash]"' in r.json()["detail"]

    with mock.patch("splicetrail.photodna.PhotoDnaClient") as client_cls:
        client_cls.return_value.match.side_effect = photodna.PhotoDnaError(
            "secret HTTP 401"
        )
        with caplog.at_level(logging.ERROR, logger="splicetrail.api"):
            r = client.post("/hash", **call)
    assert r.status_code == 502 and "secret" not in r.text
    detail = r.json()["detail"]
    assert "Upstream hashing service" in detail
    assert r.headers["X-Request-ID"] in detail
    assert "secret HTTP 401" in caplog.text


def test_lifespan_sets_start_time():
    with TestClient(create_app()) as client:
        assert client.get("/health").json()["uptime_seconds"] >= 0


# --- 8. PhotoDNA gated -------------------------------------------------------


def test_photodna_needs_api_key(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_PHOTODNA_KEY", "secret-key")
    client = TestClient(create_app())
    with mock.patch("splicetrail.photodna.PhotoDnaClient") as client_cls:
        r = client.post(
            "/hash",
            params={"algorithm": "photodna"},
            files={"file": _png(np.zeros((8, 8, 3), np.uint8))},
        )
    assert r.status_code == 403 and "SPLICETRAIL_API_KEY" in r.json()["detail"]
    client_cls.assert_not_called()


# --- 9. persistence ----------------------------------------------------------


def _persistent_app(monkeypatch, directory, **kwargs):
    monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(directory))
    return TestClient(create_app(), **kwargs)


def test_index_dir_never_deletes_other_files(sample, tmp_path, monkeypatch):
    ours = [
        tmp_path / "images" / f"target-{'0' * 32}.png",
        tmp_path / f"snap-{'0' * 32}" / "engine.index",
    ]
    others = [
        tmp_path / "images" / "evidence1.png",
        tmp_path / "images" / f"{'0' * 32}.png",  # named by its MD5, say
        tmp_path / "images" / "notes.txt",
        tmp_path / "snap-2024-evidence" / "photo.jpg",
    ]
    for path in ours + others:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    client = _persistent_app(monkeypatch, tmp_path)
    r = client.post(
        "/index", params={"image_id": "a"}, files={"file": _png(sample.donor)}
    )
    assert r.status_code == 200
    assert client.delete("/targets/a").status_code == 200
    assert all(p.read_text() == "x" for p in others)
    assert not any(p.exists() for p in ours)  # leftovers of an earlier run


def test_images_named_by_an_older_server_are_still_cleaned_up(
    sample, tmp_path, monkeypatch
):
    # Up to 0.4.1 the server's images were named <32 hex digits>.png.
    with monkeypatch.context() as m:
        old = str(tmp_path / "images" / f"{'a' * 32}.png")
        m.setattr("splicetrail.api.IndexStore.new_image_path", lambda self: old)
        first = _persistent_app(monkeypatch, tmp_path)
        r = first.post(
            "/index", params={"image_id": "a"}, files={"file": _png(sample.donor)}
        )
        assert r.status_code == 200 and os.path.exists(old)
    second = _persistent_app(monkeypatch, tmp_path)
    assert second.delete("/targets/a").status_code == 200
    assert os.listdir(tmp_path / "images") == []


def test_second_server_on_the_same_index_dir_is_refused(tmp_path, monkeypatch):
    script = "from splicetrail.api import create_app; create_app()"
    env = {**os.environ, "SPLICETRAIL_INDEX_DIR": str(tmp_path)}

    def start():
        return subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True
        )

    assert start().returncode == 0
    assert start().returncode == 0  # the first one's lock went with it
    _persistent_app(monkeypatch, tmp_path)
    second = start()
    assert second.returncode != 0
    assert "in use by another SpliceTrail server" in second.stderr


def test_lock_file_that_cannot_be_opened(tmp_path, monkeypatch):
    (tmp_path / ".lock").mkdir()  # fails for root too, unlike a mode of 000
    monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="can't open .lock"):
        create_app()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_only_one_forked_worker_writes(tmp_path):
    # What a preloading server does: set the app up, then fork the workers.
    script = """
import io, os
import numpy as np
from PIL import Image
from fastapi.testclient import TestClient
from splicetrail.api import create_app

app = create_app()
buffer = io.BytesIO()
pixels = np.random.RandomState(0).randint(0, 256, (40, 40, 3)).astype(np.uint8)
Image.fromarray(pixels).save(buffer, "PNG")

def index(name):
    return TestClient(app).post(
        "/index", params={"image_id": name}, files={"file": buffer.getvalue()}
    ).status_code

done, wait = os.pipe()
release, let_go = os.pipe()
if os.fork() == 0:
    os.close(let_go)
    os.write(wait, b"%d" % index("first"))
    os.read(release, 1)  # stay alive, holding the lock
    os._exit(0)
print("first", os.read(done, 3).decode())
if os.fork() == 0:
    print("second", index("second"), flush=True)
    os._exit(0)
os.wait()
os.close(let_go)
os.wait()
if os.fork() == 0:  # replaces the first, with a memory from before its write
    print("replacement", index("third"), flush=True)
    os._exit(0)
os.wait()
print("after", TestClient(create_app()).get("/targets").json()["count"])
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "SPLICETRAIL_INDEX_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    lines = [line for line in done.stdout.splitlines() if line]
    assert "first 200" in lines and "second 503" in lines, done.stderr
    assert "replacement 503" in lines
    assert "after 1" in lines


def test_index_survives_restart_and_delete_persists(sample, tmp_path, monkeypatch):
    first = _persistent_app(monkeypatch, tmp_path)
    r = first.post(
        "/index", params={"image_id": "donor"}, files={"file": _png(sample.donor)}
    )
    assert r.status_code == 200

    second = _persistent_app(monkeypatch, tmp_path)
    body = second.post("/match", files={"file": _png(sample.tampered)}).json()
    assert body["detected"] and body["coherent_regions"][0]["image_id"] == "donor"

    assert second.delete("/targets/donor").status_code == 200
    third = _persistent_app(monkeypatch, tmp_path)
    assert third.get("/targets").json()["count"] == 0
    assert os.listdir(tmp_path / "images") == []
    assert len([d for d in os.listdir(tmp_path) if d.startswith("snap-")]) == 1


def test_crash_mid_save_keeps_previous_state(sample, tmp_path, monkeypatch):
    client = _persistent_app(monkeypatch, tmp_path, raise_server_exceptions=False)
    client.post(
        "/index", params={"image_id": "donor"}, files={"file": _png(sample.donor)}
    )

    real_save = ForensicsEngine.save

    def crashing_save(self, path, **kwargs):
        real_save(self, path, **kwargs)
        with open(f"{path}.engine.json", "w") as f:
            f.write("{half")  # torn write, then the process dies
        raise OSError("disk went away")

    with mock.patch.object(ForensicsEngine, "save", crashing_save):
        r = client.post(
            "/index",
            params={"image_id": "other"},
            files={"file": _png(sample.tampered)},
        )
    assert r.status_code == 500
    # The failed id isn't left half-indexed in memory either.
    assert [t["image_id"] for t in client.get("/targets").json()["targets"]] == [
        "donor"
    ]

    restarted = _persistent_app(monkeypatch, tmp_path)
    assert [t["image_id"] for t in restarted.get("/targets").json()["targets"]] == [
        "donor"
    ]
    body = restarted.post("/match", files={"file": _png(sample.tampered)}).json()
    assert body["detected"]


def test_unreadable_saved_index_stops_startup(tmp_path, monkeypatch):
    (tmp_path / "CURRENT").write_text("snap-missing")
    monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="saved index"):
        create_app()


def test_ready_checks_index_dir(tmp_path, monkeypatch):
    assert "storage_free_mb" not in TestClient(create_app()).get("/health/ready").json()

    client = _persistent_app(monkeypatch, tmp_path)
    assert client.get("/health/ready").json()["storage_free_mb"] >= 0
    with mock.patch.object(api.os, "access", return_value=False):
        assert client.get("/health/ready").status_code == 503


def _index(client, image_id, image):
    r = client.post(
        "/index", params={"image_id": image_id}, files={"file": _png(image)}
    )
    assert r.status_code == 200, r.text


def test_moved_index_dir_keeps_images(sample, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    _index(_persistent_app(monkeypatch, a), "t0", sample.donor)
    os.rename(a, b)

    client = _persistent_app(monkeypatch, b)
    _index(client, "t1", sample.tampered)
    assert len(os.listdir(b / "images")) == 2

    restarted = _persistent_app(monkeypatch, b)
    body = restarted.post(
        "/match", params={"target_ids": "t0"}, files={"file": _png(sample.tampered)}
    ).json()
    assert body["detected"] and body["coherent_regions"][0]["image_id"] == "t0"


def test_snapshot_stores_image_names_not_paths(sample, tmp_path, monkeypatch):
    import json

    _index(_persistent_app(monkeypatch, tmp_path), "t0", sample.donor)
    snap = (tmp_path / "CURRENT").read_text()
    targets = json.loads((tmp_path / snap / "engine.engine.json").read_text())[
        "targets"
    ]
    assert not os.path.isabs(targets[0][1])
    assert os.sep not in targets[0][1]


def test_snapshot_keeps_image_hash_across_restart_and_move(
    sample, tmp_path, monkeypatch
):
    import hashlib
    import json

    a, b = tmp_path / "a", tmp_path / "b"
    _index(_persistent_app(monkeypatch, a), "t0", sample.donor)

    def rows(root):
        snap = (root / "CURRENT").read_text()
        return json.loads((root / snap / "engine.engine.json").read_text())["targets"]

    name = rows(a)[0][1]
    digest = hashlib.sha256((a / "images" / name).read_bytes()).hexdigest()
    assert rows(a)[0][5] == digest
    os.rename(a, b)
    client = _persistent_app(monkeypatch, b)
    _index(client, "t1", sample.tampered)  # loads, rebases, saves again
    assert {r[0]: r[5] for r in rows(b)}["t0"] == digest


def test_legacy_absolute_paths_rebase_onto_moved_dir(sample, tmp_path, monkeypatch):
    import json

    a, b = tmp_path / "a", tmp_path / "b"
    _index(_persistent_app(monkeypatch, a), "t0", sample.donor)
    # Rewrite the snapshot the way 0.2 stored it: absolute paths under a/.
    bundle = a / (a / "CURRENT").read_text() / "engine.engine.json"
    state = json.loads(bundle.read_text())
    for row in state["targets"]:
        row[1] = str(a / "images" / row[1])
    bundle.write_text(json.dumps(state))
    os.rename(a, b)

    client = _persistent_app(monkeypatch, b)
    _index(client, "t1", sample.tampered)  # saves and prunes
    assert len(os.listdir(b / "images")) == 2
    body = client.post(
        "/match", params={"target_ids": "t0"}, files={"file": _png(sample.tampered)}
    ).json()
    assert body["detected"]


def test_changed_target_image_is_listed_unavailable(sample, tmp_path, monkeypatch):
    _index(_persistent_app(monkeypatch, tmp_path), "t0", sample.donor)
    (name,) = os.listdir(tmp_path / "images")
    mirrored = np.ascontiguousarray(sample.donor[:, ::-1])
    Image.fromarray(mirrored).save(tmp_path / "images" / name)

    client = _persistent_app(monkeypatch, tmp_path)
    body = client.post("/match", files={"file": _png(sample.tampered)}).json()
    assert body["unavailable_targets"] == ["t0"]
    assert body["stats"]["skipped_targets"] == [
        {"image_id": "t0", "reason": "hash_mismatch"}
    ]
    # The file is still there, so /targets can't tell; /match is what reports it.
    assert client.get("/targets").json()["targets"][0]["image_available"] is True


def test_missing_target_image_is_reported(sample, tmp_path, monkeypatch, caplog):
    _index(_persistent_app(monkeypatch, tmp_path), "t0", sample.donor)
    for name in os.listdir(tmp_path / "images"):
        os.remove(tmp_path / "images" / name)

    with caplog.at_level(logging.WARNING, logger="splicetrail"):
        client = _persistent_app(monkeypatch, tmp_path)
    assert "t0" in caplog.text and "image file" in caplog.text
    (target,) = client.get("/targets").json()["targets"]
    assert target["image_available"] is False
    body = client.post("/match", files={"file": _png(sample.tampered)}).json()
    assert not body["detected"]
    assert body["unavailable_targets"] == ["t0"]


def test_unwritable_index_dir_stops_startup_with_clear_message(tmp_path, monkeypatch):
    with mock.patch.object(
        api.os, "makedirs", side_effect=PermissionError(13, "Permission denied")
    ):
        monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(tmp_path / "data"))
        with pytest.raises(ValueError, match="index dir .*Permission denied.*writable"):
            create_app()

    with mock.patch.object(api.os, "access", return_value=False):
        monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(tmp_path))
        with pytest.raises(ValueError, match="index dir .*permission denied"):
            create_app()


def test_serve_reports_unwritable_index_dir_without_traceback(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from splicetrail.cli import cli

    monkeypatch.setenv("SPLICETRAIL_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr("uvicorn.run", mock.Mock(side_effect=AssertionError("ran")))
    with mock.patch.object(api.os, "access", return_value=False):
        result = CliRunner().invoke(cli, ["serve"])
    assert result.exit_code == 1
    assert "Can't use index dir" in result.output
    assert "Traceback" not in result.output


def test_ready_hides_details_without_key(sample, tmp_path, monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    client = _persistent_app(monkeypatch, tmp_path)
    assert client.get("/health/ready").json() == {"status": "ready"}
    wrong = client.get("/health/ready", headers={"X-API-Key": "nope"})
    assert wrong.json() == {"status": "ready"}
    full = client.get("/health/ready", headers={"X-API-Key": KEY}).json()
    assert full["status"] == "ready" and "storage_free_mb" in full
    assert "target_count" in full

    monkeypatch.delenv("SPLICETRAIL_API_KEY")
    assert "target_count" in TestClient(create_app()).get("/health/ready").json()


@pytest.mark.parametrize("path", ["/health/live", "/health/ready"])
def test_probes_accept_head(path, monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    r = TestClient(create_app()).head(path)
    assert r.status_code == 200 and r.content == b""


def test_match_unknown_target_ids_is_404(sample):
    client = TestClient(create_app())
    _index(client, "t0", sample.donor)
    r = client.post(
        "/match",
        params={"target_ids": "t0,nope,gone"},
        files={"file": _png(sample.tampered)},
    )
    assert r.status_code == 404
    assert "nope" in r.json()["detail"] and "gone" in r.json()["detail"]
    assert "t0" not in r.json()["detail"]
    ok = client.post(
        "/match", params={"target_ids": "t0, "}, files={"file": _png(sample.tampered)}
    )
    assert ok.status_code == 200 and ok.json()["detected"]


# --- 10. CORS ----------------------------------------------------------------

ORIGIN = "https://app.example.com"


def _preflight(client, origin=ORIGIN, path="/index"):
    return client.options(
        path,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key",
        },
    )


def test_cors_off_by_default():
    client = TestClient(create_app())
    r = client.get("/health/live", headers={"Origin": ORIGIN})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers
    pre = _preflight(client)
    assert pre.status_code != 200
    assert not any(h.startswith("access-control-") for h in pre.headers)


@pytest.mark.parametrize("raw", ["", " , "])
def test_cors_empty_value_is_off(monkeypatch, raw):
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", raw)
    r = TestClient(create_app()).get("/health/live", headers={"Origin": ORIGIN})
    assert "access-control-allow-origin" not in r.headers


def test_cors_allowed_origin(monkeypatch):
    monkeypatch.setenv(
        "SPLICETRAIL_CORS_ORIGINS", f" {ORIGIN} , ,http://localhost:3000"
    )
    client = TestClient(create_app())
    r = client.get("/health/live", headers={"Origin": "http://localhost:3000"})
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    r = client.get("/health/live", headers={"Origin": ORIGIN})
    assert r.headers["access-control-allow-origin"] == ORIGIN
    assert "access-control-allow-credentials" not in r.headers


def test_cors_preflight_needs_no_key(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", ORIGIN)
    client = TestClient(create_app())
    for path in ("/index", "/match", "/targets/t0", "/health"):
        pre = _preflight(client, path=path)
        assert pre.status_code == 200, path
        assert pre.headers["access-control-allow-origin"] == ORIGIN
        assert "x-api-key" in pre.headers["access-control-allow-headers"].lower()
        methods = pre.headers["access-control-allow-methods"]
        assert {"GET", "POST", "DELETE", "HEAD"} <= set(methods.split(", "))


def test_cors_disallowed_origin(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", ORIGIN)
    client = TestClient(create_app())
    r = client.get("/health/live", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers
    pre = _preflight(client, origin="https://evil.example")
    assert pre.status_code != 200
    assert "access-control-allow-origin" not in pre.headers


def test_cors_request_still_needs_key(monkeypatch, sample):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", ORIGIN)
    client = TestClient(create_app())
    r = client.post(
        "/index", headers={"Origin": ORIGIN}, files={"file": _png(sample.donor)}
    )
    assert r.status_code == 401
    # The browser can read the 401 instead of seeing an opaque CORS failure.
    assert r.headers["access-control-allow-origin"] == ORIGIN
    ok = client.post(
        "/index",
        headers={"Origin": ORIGIN, "X-API-Key": KEY},
        files={"file": _png(sample.donor)},
    )
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == ORIGIN


def test_cors_wildcard_without_key(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", "*")
    r = TestClient(create_app()).get("/health/live", headers={"Origin": ORIGIN})
    assert r.headers["access-control-allow-origin"] == "*"


def test_cors_wildcard_with_key_fails_at_startup(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_API_KEY", KEY)
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", f"{ORIGIN},*")
    with pytest.raises(ValueError, match=r"CORS_ORIGINS=\*.*API_KEY"):
        create_app()


@pytest.mark.parametrize(
    "bad",
    [
        "app.example.com",
        "https://app.example.com/",
        "https://app.example.com/api",
        "https://app.example.com?x=1",
        "https://app.example.com#x",
        "https://user@app.example.com",
        "https://app.example.com:",
        "https://app.example.com:99999",
        "https://app.example.com:http",
        "ftp://app.example.com",
        "https://",
        "null",
    ],
)
def test_cors_malformed_origin_fails_at_startup(monkeypatch, bad):
    monkeypatch.setenv("SPLICETRAIL_CORS_ORIGINS", f"{ORIGIN},{bad}")
    with pytest.raises(ValueError, match="Bad origin"):
        create_app()


def test_targets_listing_is_consistent_with_concurrent_delete(sample):
    # /targets doesn't take the engine lock. Force the race deterministically:
    # the target disappears between being listed and being looked up.
    client = TestClient(create_app())
    for image_id in ("a", "b"):
        _index(client, image_id, sample.donor)
    real = ForensicsEngine.get_target_shape

    def deleted_meanwhile(self, image_id):
        self.remove_target(image_id)
        return real(self, image_id)

    with mock.patch.object(ForensicsEngine, "get_target_shape", deleted_meanwhile):
        rows = client.get("/targets").json()["targets"]
    assert [r["image_id"] for r in rows] == ["a", "b"]
    assert all(r["shape"] == {"height": 96, "width": 96} for r in rows)


def test_index_response_lists_evicted_targets(sample, tmp_path, monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_MAX_TARGETS", "1")
    client = _persistent_app(monkeypatch, tmp_path)

    def index(image_id):
        r = client.post(
            "/index", params={"image_id": image_id}, files={"file": _png(sample.donor)}
        )
        assert r.status_code == 200, r.text
        return r.json()

    assert index("first")["evicted"] == []
    assert index("second")["evicted"] == ["first"]
    assert [t["image_id"] for t in client.get("/targets").json()["targets"]] == [
        "second"
    ]
    assert len(os.listdir(tmp_path / "images")) == 1  # its saved image is dropped


def test_health_answers_while_a_search_holds_the_index_lock(sample):
    # The index lock is held for the whole nearest-neighbour search. One client
    # context means one event loop, as in a real server: a handler that waits
    # for that lock stalls the others too.
    started, release = threading.Event(), threading.Event()
    real = ANNIndex._resolve

    def slow_resolve(self, *args):
        started.set()
        release.wait(5)
        return real(self, *args)

    took = {}

    def probe(path):
        t0 = time.monotonic()
        assert client.get(path).status_code == 200, path
        took[path] = time.monotonic() - t0

    with TestClient(create_app()) as client:
        _index(client, "a", sample.donor)
        with mock.patch.object(ANNIndex, "_resolve", slow_resolve):
            match = threading.Thread(
                target=client.post,
                args=("/match",),
                kwargs={"files": {"file": _png(sample.tampered)}},
            )
            match.start()
            assert started.wait(10)
            probes = [
                threading.Thread(target=probe, args=(path,))
                for path in ("/health/ready", "/health", "/health/live", "/")
            ]
            for thread in probes:
                thread.start()
            for thread in probes:
                thread.join(20)
            release.set()
            match.join(20)
    assert len(took) == 4
    assert all(seconds < 2 for seconds in took.values()), took


# --- 10. a failed save leaves memory as it is on disk ------------------------


def _ids(client):
    return [t["image_id"] for t in client.get("/targets").json()["targets"]]


def _files(directory):
    return sorted(
        str(p.relative_to(directory)) for p in directory.rglob("*") if p.is_file()
    )


def _failing_save():
    return mock.patch.object(
        ForensicsEngine, "save", side_effect=OSError("disk is full")
    )


def _post(client, image_id, image):
    return client.post(
        "/index", params={"image_id": image_id}, files={"file": _png(image)}
    )


@pytest.fixture
def full_index(sample, tmp_path, monkeypatch):
    """A server at its cap of two targets, a (the oldest) and b."""
    monkeypatch.setenv("SPLICETRAIL_MAX_TARGETS", "2")
    client = _persistent_app(monkeypatch, tmp_path, raise_server_exceptions=False)
    _index(client, "a", sample.donor)
    _index(client, "b", sample.donor[::-1].copy())
    return client


def _finds_a(client, sample):
    body = client.post(
        "/match", params={"target_ids": "a"}, files={"file": _png(sample.tampered)}
    ).json()
    return body["detected"] and body["unavailable_targets"] == []


def test_delete_that_cannot_be_saved_is_undone(
    full_index, sample, tmp_path, monkeypatch, caplog
):
    before = _files(tmp_path)
    with _failing_save():
        assert full_index.delete("/targets/a").status_code == 500
    assert "disk is full" in caplog.text
    assert _ids(full_index) == ["a", "b"]
    assert _finds_a(full_index, sample)
    assert _files(tmp_path) == before
    assert _ids(_persistent_app(monkeypatch, tmp_path)) == ["a", "b"]
    assert full_index.delete("/targets/a").status_code == 200
    assert _ids(_persistent_app(monkeypatch, tmp_path)) == ["b"]


@pytest.mark.parametrize("failing", ["save", "index"])
def test_failed_index_brings_evicted_targets_back(
    failing, full_index, sample, tmp_path, monkeypatch, caplog
):
    before = _files(tmp_path)
    broken = (
        _failing_save()
        if failing == "save"
        # Runs after the eviction.
        else mock.patch.object(ANNIndex, "add", side_effect=OSError("disk is full"))
    )
    with broken:
        assert _post(full_index, "c", sample.tampered).status_code == 500
    assert "disk is full" in caplog.text
    assert _ids(full_index) == ["a", "b"]
    assert _finds_a(full_index, sample)
    assert _files(tmp_path) == before
    assert _ids(_persistent_app(monkeypatch, tmp_path)) == ["a", "b"]
    # Still the same order, so the same target goes next.
    assert _post(full_index, "c", sample.tampered).json()["evicted"] == ["a"]
    assert _ids(full_index) == ["b", "c"]
    assert _ids(_persistent_app(monkeypatch, tmp_path)) == ["b", "c"]


def test_index_is_only_reloaded_when_targets_were_lost(
    full_index, sample, tmp_path, monkeypatch
):
    monkeypatch.setenv("SPLICETRAIL_MAX_TARGETS", "3")
    client = _persistent_app(monkeypatch, tmp_path, raise_server_exceptions=False)
    before = _files(tmp_path)
    with mock.patch.object(api.IndexStore, "load") as load:
        assert _post(client, "a", sample.donor).status_code == 409
        assert client.post("/index", files={"file": ("x.png", b"x")}).status_code == 400
        assert client.delete("/targets/nope").status_code == 404
        with _failing_save():
            assert _post(client, "c", sample.tampered).status_code == 500
    assert not load.called
    assert _ids(client) == ["a", "b"]
    assert _files(tmp_path) == before  # the new target's image is gone too


def test_image_that_cannot_be_written_leaves_no_file(full_index, sample, tmp_path):
    before = _files(tmp_path)

    def half_written(self, path, **kwargs):
        with open(path, "wb") as f:
            f.write(b"half")
        raise OSError("disk is full")

    upload = _png(sample.tampered)
    with mock.patch.object(Image.Image, "save", half_written):
        r = full_index.post("/index", files={"file": upload})
    assert r.status_code == 500
    assert _files(tmp_path) == before
    assert _ids(full_index) == ["a", "b"]


def test_queued_match_uses_the_reloaded_index(full_index, sample):
    # The match arrives while a delete is failing; the target it asks for is
    # out of memory at that moment and back when the match gets its turn.
    saving, release = threading.Event(), threading.Event()

    def slow_failing_save(self, *args, **kwargs):
        saving.set()
        release.wait(10)
        raise OSError("disk is full")

    results = {}

    def run(name, call, *args, **kwargs):
        thread = threading.Thread(
            target=lambda: results.setdefault(name, call(*args, **kwargs))
        )
        thread.start()
        return thread

    queued = threading.Event()
    real_decode = api._decode_with_rotation

    def decode(*args):
        queued.set()
        return real_decode(*args)

    upload = {"file": _png(sample.tampered)}
    with mock.patch.object(ForensicsEngine, "save", slow_failing_save):
        with mock.patch.object(api, "_decode_with_rotation", decode):
            delete = run("delete", full_index.delete, "/targets/a")
            assert saving.wait(10)
            matches = [
                run("all", full_index.post, "/match", files=upload),
                run(
                    "only",
                    full_index.post,
                    "/match",
                    params={"target_ids": "a"},
                    files=upload,
                ),
            ]
            assert queued.wait(10)
            time.sleep(0.5)  # both are waiting for the engine now
            release.set()
            for thread in [delete, *matches]:
                thread.join(30)
    assert results["delete"].status_code == 500
    for name in ("all", "only"):
        assert results[name].status_code == 200, name
        body = results[name].json()
        assert body["detected"], name
        assert body["coherent_regions"][0]["image_id"] == "a"


@pytest.mark.parametrize("write", ["delete", "index"])
@pytest.mark.parametrize("trouble", ["unreadable", "gone"])
def test_writes_wait_until_the_saved_index_can_be_reloaded(
    write, trouble, full_index, sample, tmp_path, monkeypatch, caplog
):
    before = _files(tmp_path)
    pointer = tmp_path / "CURRENT"
    if trouble == "unreadable":
        broken = mock.patch.object(
            api.IndexStore, "load", side_effect=OSError("can't read it back")
        )
    else:  # as when the volume is unmounted: not the same as "nothing saved yet"
        broken = mock.patch.object(api.IndexStore, "_current", return_value=None)

    with broken:
        with _failing_save():
            r = (
                full_index.delete("/targets/a")
                if write == "delete"
                else _post(full_index, "c", sample.tampered)
            )
        # The error that started it is the one reported.
        assert r.status_code == 500
        reported = [m for m in caplog.records if m.getMessage().startswith("request ")]
        assert len(reported) == 1
        assert "disk is full" in str(reported[0].exc_info[1])

        # Matches go on from memory; the disk works again, but a save now would
        # make the loss permanent.
        assert _ids(full_index) == ["b"]
        r = full_index.post("/match", files={"file": _png(sample.tampered)})
        assert r.status_code == 200
        assert full_index.delete("/targets/b").status_code == 503
        assert _post(full_index, "d", sample.donor).status_code == 503
        assert _ids(full_index) == ["b"]
        assert _files(tmp_path) == before and pointer.exists()

    assert full_index.delete("/targets/b").status_code == 200
    assert _ids(full_index) == ["a"]
    assert _finds_a(full_index, sample)
    assert _ids(_persistent_app(monkeypatch, tmp_path)) == ["a"]
    assert "reload" in caplog.text


def test_failed_cleanup_does_not_fail_a_committed_save(
    full_index, sample, tmp_path, monkeypatch, caplog
):
    with mock.patch.object(
        api.IndexStore, "_prune", side_effect=PermissionError("can't list it")
    ):
        r = _post(full_index, "c", sample.tampered)
        assert r.status_code == 200 and r.json()["evicted"] == ["a"]
        assert full_index.delete("/targets/b").status_code == 200
    assert "can't list it" in caplog.text
    assert _ids(full_index) == ["c"]
    restarted = _persistent_app(monkeypatch, tmp_path)
    assert restarted.get("/targets").json()["targets"][0]["image_available"]
    assert _ids(restarted) == ["c"]
    # The next save catches up on the cleanup.
    _index(full_index, "d", sample.donor)
    assert len(os.listdir(tmp_path / "images")) == 2
