"""Push one finished TeamCity build to Archon's Standard Webhooks source (optional path).

NOT part of the default design: the default is observe (archon_forge/inbound/README.md).
A TeamCity build step or notifier runs this when a pull request check build finishes. The
body is built the same way on every attempt and the delivery id is the build id plus the
state, so a retry is a replay Archon records once (workflow-triggers.md, "Sign a delivery
from a shell": send fresh timestamps when retrying, keep the id and the exact body).

    python3 teamcity_sender.py --url http://receiver.example.test:PORT/webhooks/sources/ID \
      --repository github.com/OWNER/NAME --revision %build.vcs.number% \
      --branch %teamcity.build.branch% --build-id %teamcity.build.id% \
      --build-type %system.teamcity.buildType.id% --status SUCCESS --secret-env ENV_NAME

The secret is read from the named environment variable and is never printed, logged or
put in an error message. What crosses the wire is the body and a signature of it (never the
secret). Plain http is acceptable only on the private route to the receiving host; use https
anywhere else. A redirect answer is a final failure: the transport never follows one (it is
the plugin's own, `archon_forge/transport.py`), so a signed delivery cannot be sent on
to another address.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Sequence
from pathlib import Path

# Run by path from a build step: the repository root goes on the path so the plugin's one transport imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import webhook_signing

from archon_forge.transport import UrllibHttp

DEFAULT_SECRET_ENV = "ARCHON_TEAMCITY_SIGNING_SECRET"
_ID_PATTERN = re.compile(r"^[A-Za-z0-9._@:-]{1,200}$")
_RETRY_DELAYS = (1.0, 2.0, 4.0)

Send = Callable[[str, dict[str, str], bytes], int]


class SenderError(Exception):
    """A delivery could not be made. The message never holds the secret."""


def build_body(
    *,
    repository: str,
    revision: str,
    branch: str,
    build_id: str,
    build_type: str,
    status: str,
) -> bytes:
    """The JSON body: sorted keys, no spaces, so every attempt sends the same bytes."""
    fields = {
        "repository": repository,
        "revision": revision,
        "branch": branch,
        "buildId": build_id,
        "buildType": build_type,
        "status": status,
    }
    empty = [name for name, value in fields.items() if not value]
    if empty:
        raise SenderError(f"empty field: {', '.join(sorted(empty))}")
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()


def delivery_id(build_id: str, status: str) -> str:
    """The build id plus the state: the same build in the same state is the same delivery."""
    value = f"teamcity-{build_id}@{status.lower()}"
    if not build_id or not status or not _ID_PATTERN.fullmatch(value):
        raise SenderError(
            "the build id and status must be letters, digits and . _ @ : -"
        )
    return value


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise SenderError("the url must be plain http or https without credentials")


def _post(url: str, headers: dict[str, str], body: bytes) -> int:
    """One POST on the plugin's transport: it never follows a redirect, so a 3xx comes back as a 3xx."""
    return UrllibHttp()("POST", url, headers, body, 30.0).status


def deliver(
    *,
    url: str,
    secret: str,
    repository: str,
    revision: str,
    branch: str,
    build_id: str,
    build_type: str,
    status: str,
    attempts: int = 4,
    send: Send = _post,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], object] = time.sleep,
) -> int:
    """Post the delivery; retry a 5xx or a connection failure with the same id and body. A 3xx or a 4xx is final.
    The body and its signature are sent, never the secret."""
    _check_url(url)
    body = build_body(
        repository=repository,
        revision=revision,
        branch=branch,
        build_id=build_id,
        build_type=build_type,
        status=status,
    )
    msg_id = delivery_id(build_id, status)
    last = "no attempt made"
    for attempt in range(attempts):
        if attempt:
            sleep(_RETRY_DELAYS[min(attempt - 1, len(_RETRY_DELAYS) - 1)])
        headers = webhook_signing.headers(secret, msg_id, str(int(now())), body)
        try:
            code = send(url, headers, body)
        except Exception as error:  # noqa: BLE001 - the text of a transport error may hold anything
            last = f"{type(error).__name__}"
            continue
        if 200 <= code < 300:
            return code
        if 300 <= code < 400:
            raise SenderError(
                f"the source answered with a redirect (HTTP {code}): not followed, not delivered"
            )
        if 400 <= code < 500:
            raise SenderError(f"the source refused the delivery with HTTP {code}")
        last = f"HTTP {code}"
    raise SenderError(f"gave up after {attempts} attempts; last: {last}")


def main(
    argv: Sequence[str] | None = None,
    *,
    send: Send = _post,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], object] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in (
        "url",
        "repository",
        "revision",
        "branch",
        "build-id",
        "build-type",
        "status",
    ):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--secret-env", default=DEFAULT_SECRET_ENV)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    fields = {
        "repository": args.repository,
        "revision": args.revision,
        "branch": args.branch,
        "build_id": args.build_id,
        "build_type": args.build_type,
        "status": args.status,
    }
    try:
        if args.dry_run:
            _check_url(args.url)
            print(f"delivery-id {delivery_id(args.build_id, args.status)}")
            print(f"body {build_body(**fields).decode()}")
            return 0
        secret = os.environ.get(args.secret_env, "")
        if not secret:
            raise SenderError(f"the environment variable {args.secret_env} is not set")
        try:
            webhook_signing.decode_secret(secret)
        except webhook_signing.SigningError as error:
            raise SenderError(f"{args.secret_env}: {error}") from None
        code = deliver(
            url=args.url, secret=secret, send=send, now=now, sleep=sleep, **fields
        )
    except SenderError as error:
        print(f"teamcity_sender: {error}", file=sys.stderr)
        return 1
    print(f"delivered {delivery_id(args.build_id, args.status)} HTTP {code}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
