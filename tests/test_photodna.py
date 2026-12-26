"""Tests for the PhotoDNA Cloud Service adapter.

Nothing here touches the network: requests.post is always mocked, and the
key is a made-up string.
"""

import base64
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from splicetrail import photodna
from splicetrail.cli import cli
from splicetrail.photodna import PhotoDnaClient, PhotoDnaError

KEY = "sekret-key-0123456789abcdef"
ENDPOINT = "https://photodna.example.test/v1.0/Match"
IMAGE = Path(__file__).parent / "data" / "hashes" / "bridge-1-original.jpg"


def response(status=200, json_body=None, text="", json_error=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    if json_error:
        r.json.side_effect = json_error
    else:
        r.json.return_value = json_body
    return r


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("SPLICETRAIL_PHOTODNA_KEY", raising=False)
    monkeypatch.delenv("SPLICETRAIL_PHOTODNA_ENDPOINT", raising=False)


def test_no_key():
    with pytest.raises(PhotoDnaError) as exc:
        PhotoDnaClient()
    msg = str(exc.value)
    assert "licence" in msg and "Cloud Service key" in msg
    assert "https://www.microsoft.com/en-us/photodna" in msg


def test_key_from_environment(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_PHOTODNA_KEY", KEY)
    monkeypatch.setenv("SPLICETRAIL_PHOTODNA_ENDPOINT", ENDPOINT)
    verdict = {"Status": {"Code": 3000}, "IsMatch": False}
    with patch("requests.post", return_value=response(json_body=verdict)) as post:
        assert PhotoDnaClient().match(b"img") == verdict
    assert post.call_args.args[0] == ENDPOINT
    assert post.call_args.kwargs["headers"]["Ocp-Apim-Subscription-Key"] == KEY


def test_sends_image_and_key_header():
    verdict = {
        "Status": {"Code": 3000},
        "IsMatch": True,
        "MatchDetails": {"MatchFlags": []},
    }
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT, timeout=7.5)
    with patch("requests.post", return_value=response(json_body=verdict)) as post:
        assert client.match(b"\x00\x01image") == verdict
    assert post.call_args.args[0] == ENDPOINT
    kw = post.call_args.kwargs
    assert kw["headers"]["Ocp-Apim-Subscription-Key"] == KEY
    assert kw["json"] == {
        "DataRepresentation": "inline",
        "Value": base64.b64encode(b"\x00\x01image").decode(),
    }
    assert kw["timeout"] == 7.5


def test_default_endpoint():
    client = PhotoDnaClient(key=KEY)
    with patch("requests.post", return_value=response(json_body={})) as post:
        client.match(b"x")
    assert (
        post.call_args.args[0]
        == "https://api.microsoftmoderator.com/photodna/v1.0/Match"
    )


def test_repr_hides_key():
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT)
    assert KEY not in repr(client) and KEY not in str(client)


@pytest.mark.parametrize("outcome", ["timeout", "http500", "html", "connection"])
def test_service_error_hides_key(outcome, caplog):
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT)
    if outcome == "timeout":
        kwargs = {"side_effect": requests.Timeout(f"timed out, header {KEY}")}
    elif outcome == "connection":
        kwargs = {"side_effect": requests.ConnectionError(f"refused for {KEY}")}
    elif outcome == "http500":
        kwargs = {
            "return_value": response(
                500, text=f"boom {KEY}", json_error=ValueError("no json")
            )
        }
    else:
        kwargs = {
            "return_value": response(
                200, text=f"<html>{KEY}</html>", json_error=ValueError("not json")
            )
        }
    with caplog.at_level(logging.DEBUG), patch("requests.post", **kwargs):
        with pytest.raises(PhotoDnaError) as exc:
            client.match(b"img")
    assert KEY not in str(exc.value)
    assert KEY not in repr(exc.value)
    assert KEY not in caplog.text
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_http_500_mentions_status():
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT)
    with patch("requests.post", return_value=response(500, json_error=ValueError())):
        with pytest.raises(PhotoDnaError, match="500"):
            client.match(b"img")


def run(*args):
    return CliRunner().invoke(cli, ["hash", *args])


def test_cli_needs_explicit_name():
    pytest.importorskip("pdqhash")
    fake = MagicMock()
    fake.match.return_value = {"IsMatch": False, "Status": {"Code": 3000}}
    with patch.object(photodna, "PhotoDnaClient", return_value=fake) as ctor:
        plain = run(str(IMAGE))
        every = run(str(IMAGE), "--algorithm", "all")
        assert plain.exit_code == 0 and every.exit_code == 0
        ctor.assert_not_called()

        result = run(str(IMAGE), "--algorithm", "photodna")
    assert result.exit_code == 0, result.output
    assert "photodna" in result.output and "IsMatch" in result.output
    ctor.assert_called_once_with()
    fake.match.assert_called_once_with(IMAGE.read_bytes())


def test_cli_json_and_local_algorithms(tmp_path):
    pytest.importorskip("pdqhash")
    fake = MagicMock()
    fake.match.return_value = {"IsMatch": True}
    out = tmp_path / "out.json"
    with patch.object(photodna, "PhotoDnaClient", return_value=fake):
        result = run(str(IMAGE), "-a", "pdq", "-a", "photodna", "--json", str(out))
    assert result.exit_code == 0, result.output
    import json

    image = json.loads(out.read_text())["images"][0]
    assert image["photodna"] == {"IsMatch": True}
    assert [h["algorithm"] for h in image["hashes"]] == ["pdq"]


def test_cli_without_key_exits_cleanly():
    result = run(str(IMAGE), "--algorithm", "photodna")
    assert result.exit_code != 0
    assert "licence" in result.output
    assert "Traceback" not in result.output


def test_cli_service_error_exits_cleanly():
    fake = MagicMock()
    fake.match.side_effect = PhotoDnaError("PhotoDNA service returned HTTP 500")
    with patch.object(photodna, "PhotoDnaClient", return_value=fake):
        result = run(str(IMAGE), "--algorithm", "photodna")
    assert result.exit_code != 0
    assert "HTTP 500" in result.output


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://photodna.example.test/Match",
        "ftp://photodna.example.test/Match",
        "photodna.example.test/Match",
        f"https://user:{KEY}@photodna.example.test/Match",
        "https://user@photodna.example.test/Match",
    ],
)
def test_bad_endpoint_refused(endpoint):
    with pytest.raises(PhotoDnaError) as exc:
        PhotoDnaClient(key=KEY, endpoint=endpoint)
    assert KEY not in str(exc.value)


def test_bad_endpoint_from_environment_refused(monkeypatch):
    monkeypatch.setenv(
        "SPLICETRAIL_PHOTODNA_ENDPOINT", "http://photodna.example.test/Match"
    )
    with pytest.raises(PhotoDnaError):
        PhotoDnaClient(key=KEY)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:8080/Match",
        "http://localhost/Match",
        "http://[::1]:9/Match",
        "https://photodna.example.test/Match",
    ],
)
def test_good_endpoint_accepted(endpoint):
    assert PhotoDnaClient(key=KEY, endpoint=endpoint).endpoint == endpoint


def test_redirect_refused():
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT)
    with patch(
        "requests.post", return_value=response(302, json_error=ValueError())
    ) as post:
        with pytest.raises(PhotoDnaError, match="302") as exc:
            client.match(b"img")
    assert post.call_args.kwargs["allow_redirects"] is False
    assert KEY not in str(exc.value)


def _stderr_runner():
    # Click 8.2 always keeps stderr apart and dropped mix_stderr; 8.1 (the
    # newest release for Python 3.9) needs it to be asked.
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def test_cli_announces_upload_on_stderr():
    fake = MagicMock()
    fake.match.return_value = {"IsMatch": False}
    with patch.object(photodna, "PhotoDnaClient", return_value=fake):
        result = _stderr_runner().invoke(cli, ["hash", str(IMAGE), "-a", "photodna"])
    assert f"Sending {IMAGE} to the PhotoDNA Cloud Service" in result.stderr
    assert "Sending" not in result.stdout


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost.evil.com/Match",
        "http://127.0.0.1@evil.com/Match",
    ],
)
def test_lookalike_loopback_hosts_refused(endpoint):
    with pytest.raises(PhotoDnaError):
        PhotoDnaClient(key=KEY, endpoint=endpoint)


def test_missing_requests_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(photodna, "requests", None)
    with pytest.raises(PhotoDnaError, match="requests package"):
        photodna.PhotoDnaClient(key=KEY)


@pytest.mark.parametrize("code", [3206, "3206"])
def test_error_status_inside_a_200_isnt_a_verdict(code):
    body = {"Status": {"Code": code, "Description": KEY}, "IsMatch": False}
    client = PhotoDnaClient(key=KEY, endpoint=ENDPOINT)
    with patch("requests.post", return_value=response(json_body=body)):
        with pytest.raises(PhotoDnaError) as exc:
            client.match(b"img")
    assert "didn't check the image" in str(exc.value)
    assert KEY not in str(exc.value)


def test_unchecked_image_doesnt_stop_the_batch(monkeypatch):
    monkeypatch.setenv("SPLICETRAIL_PHOTODNA_KEY", KEY)
    replies = [
        response(json_body={"Status": {"Code": 3206}}),
        response(json_body={"Status": {"Code": 3000}, "IsMatch": False}),
    ]
    images = [str(IMAGE), str(IMAGE.parent / "bridge-2-rotate-90.jpg")]
    with patch("requests.post", side_effect=replies) as post:
        result = CliRunner().invoke(cli, ["hash", *images, "-a", "photodna"])
    assert post.call_count == 2
    assert result.exit_code == 1 and '"IsMatch": false' in result.output
    assert "status code 3206" in result.output
