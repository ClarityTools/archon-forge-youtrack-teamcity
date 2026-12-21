"""archon_forge/inbound/teamcity_sender.py: the optional push from a TeamCity build step."""

import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inbound"))
import teamcity_sender as tc
import webhook_signing as ws

SECRET = (
    "whsec_"
    + base64.b64encode(
        bytes.fromhex("31f290f6bf06298aab4f08d43c3f082cf648a362da2da4b0")
    ).decode()
)
FIELDS = {
    "repository": "github.com/acme/widgets",
    "revision": "0123456789abcdef0123456789abcdef01234567",
    "branch": "refs/heads/dev",
    "build_id": "4711",
    "build_type": "Example_PrCheck",
    "status": "SUCCESS",
}


def test_body_is_stable_whatever_the_argument_order():
    first = tc.build_body(**FIELDS)
    second = tc.build_body(**dict(reversed(list(FIELDS.items()))))
    assert first == second
    assert json.loads(first) == {
        "repository": "github.com/acme/widgets",
        "revision": FIELDS["revision"],
        "branch": "refs/heads/dev",
        "buildId": "4711",
        "buildType": "Example_PrCheck",
        "status": "SUCCESS",
    }
    assert first == first.strip() and b"\n" not in first


def test_delivery_id_is_build_id_plus_state():
    assert tc.delivery_id("4711", "SUCCESS") == "teamcity-4711@success"
    assert tc.delivery_id("4711", "FAILURE") != tc.delivery_id("4711", "SUCCESS")


@pytest.mark.parametrize("bad", ["", "a b", "a\nb", "x" * 201])
def test_delivery_id_refuses_what_a_header_cannot_carry(bad):
    with pytest.raises(tc.SenderError):
        tc.delivery_id(bad, "SUCCESS")


@pytest.mark.parametrize("field", list(FIELDS))
def test_an_empty_field_is_refused(field):
    with pytest.raises(tc.SenderError):
        tc.build_body(**{**FIELDS, field: ""})


class Recorder:
    """A send function that records each attempt and answers from a script."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, headers, body):
        self.calls.append((url, dict(headers), body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def deliver(recorder, clock, **extra):
    ticks = iter(clock)
    return tc.deliver(
        url="http://receiver.example.test:3090/webhooks/sources/teamcity",
        secret=SECRET,
        send=recorder,
        now=lambda: next(ticks),
        sleep=lambda _seconds: None,
        **FIELDS,
        **extra,
    )


def test_a_retry_replays_the_same_id_and_body_with_a_fresh_timestamp():
    recorder = Recorder([503, ConnectionError("boom"), 200])
    assert deliver(recorder, [1000, 1005, 1010]) == 200
    assert len(recorder.calls) == 3
    bodies = {call[2] for call in recorder.calls}
    ids = {call[1]["webhook-id"] for call in recorder.calls}
    stamps = [call[1]["webhook-timestamp"] for call in recorder.calls]
    assert len(bodies) == 1 and ids == {"teamcity-4711@success"}
    assert stamps == ["1000", "1005", "1010"]
    for _url, headers, body in recorder.calls:
        assert headers["webhook-signature"] == ws.sign(
            SECRET, headers["webhook-id"], headers["webhook-timestamp"], body
        )


@pytest.mark.parametrize("status", [400, 401, 409, 413])
def test_a_client_error_is_final_and_not_retried(status):
    recorder = Recorder([status])
    with pytest.raises(tc.SenderError) as raised:
        deliver(recorder, [1000])
    assert str(status) in str(raised.value)
    assert len(recorder.calls) == 1


def test_gives_up_after_the_attempts_and_says_so():
    recorder = Recorder([500, 500, 500])
    with pytest.raises(tc.SenderError):
        deliver(recorder, [1, 2, 3], attempts=3)
    assert len(recorder.calls) == 3


@pytest.mark.parametrize(
    "url", ["ftp://x/y", "receiver.example.test/hook", "http://u:p@host/x", ""]
)
def test_a_url_that_is_not_plain_http_or_https_is_refused(url):
    with pytest.raises(tc.SenderError):
        tc.deliver(url=url, secret=SECRET, send=Recorder([200]), **FIELDS)


def run_main(monkeypatch, capsys, args, env=None, send=None):
    for name, value in (env if env is not None else {"TC_SECRET": SECRET}).items():
        monkeypatch.setenv(name, value)
    code = tc.main(
        args, send=send or Recorder([200]), now=lambda: 1000, sleep=lambda _s: None
    )
    return code, capsys.readouterr()


ARGS = [
    "--url", "http://receiver.example.test:3090/webhooks/sources/teamcity",
    "--repository", FIELDS["repository"],
    "--revision", FIELDS["revision"],
    "--branch", FIELDS["branch"],
    "--build-id", FIELDS["build_id"],
    "--build-type", FIELDS["build_type"],
    "--status", FIELDS["status"],
    "--secret-env", "TC_SECRET",
]  # fmt: skip


def test_the_secret_is_never_printed_on_success(monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, ARGS)
    assert code == 0
    for text in (out.out, out.err):
        assert SECRET not in text and SECRET[6:] not in text
    assert "teamcity-4711@success" in out.out


def test_the_secret_is_never_printed_on_failure(monkeypatch, capsys):
    leaky = ConnectionError(f"could not reach with {SECRET}")
    code, out = run_main(monkeypatch, capsys, ARGS, send=Recorder([leaky] * 4))
    assert code == 1
    # The leaky error was the last one seen, so only its type may be reported.
    assert "gave up after 4 attempts; last: ConnectionError" in out.err
    for text in (out.out, out.err):
        assert SECRET not in text and SECRET[6:] not in text


def test_a_bad_secret_names_the_variable_not_its_value(monkeypatch, capsys):
    code, out = run_main(
        monkeypatch, capsys, ARGS, env={"TC_SECRET": "whsec_%%%leaky%%%"}
    )
    assert code == 1
    assert "TC_SECRET" in out.err and "leaky" not in out.err + out.out


def test_a_missing_secret_variable_is_an_error(monkeypatch, capsys):
    monkeypatch.delenv("TC_SECRET", raising=False)
    code, out = run_main(monkeypatch, capsys, ARGS, env={})
    assert code == 1 and "TC_SECRET" in out.err


def test_dry_run_prints_body_and_id_but_no_signature_and_sends_nothing(
    monkeypatch, capsys
):
    recorder = Recorder([])
    code, out = run_main(monkeypatch, capsys, ARGS + ["--dry-run"], send=recorder)
    assert code == 0 and recorder.calls == []
    assert "teamcity-4711@success" in out.out
    assert "v1," not in out.out and SECRET not in out.out + out.err
