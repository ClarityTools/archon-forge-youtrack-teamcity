"""A build field that is present must have its documented type: a value of another type is a malformed answer,
refused before any write, never read as the permissive default."""

import json

import pytest
from tc_helpers import FakeTeamCity, make_cfg
from test_tc_rerun import expect_refused, failed_pr, request, selection

from archon_forge.teamcity import api
from archon_forge.teamcity.errors import TeamCityForgeError


class _BadField(FakeTeamCity):
    """Answers every build read with one field of the build set to `value`, once `armed`."""

    def __init__(self, field, value):
        super().__init__()
        self.field, self.value, self.armed = field, value, False

    def _handle(self, method, url, headers, body):
        resp = super()._handle(method, url, headers, body)
        if not (self.armed and method == "GET" and "/app/rest/builds" in url):
            return resp
        data = json.loads(resp.body)
        for row in data.get("build", [data] if "buildTypeId" in data else []):
            if self.field == "revision":
                row["revisions"] = {"revision": self.value}
            else:
                row[self.field] = self.value
        return type(resp)(200, {}, json.dumps(data).encode())


def _refused_with(tmp_path, field, value):
    fake, cfg = _BadField(field, value), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.armed = True
    expect_refused(request(units), cfg, fake, "forge_error")


@pytest.mark.parametrize("value", ["true", 1, "false", [], {}])
def test_a_failed_to_start_that_is_not_a_boolean_refuses_the_rerun(tmp_path, value):
    _refused_with(tmp_path, "failedToStart", value)


@pytest.mark.parametrize("value", [5, "x", {}, True])
def test_a_revision_list_that_is_not_a_list_refuses_the_rerun(tmp_path, value):
    _refused_with(tmp_path, "revision", value)


@pytest.mark.parametrize(
    "raw", [{"failedToStart": "true"}, {"revisions": {"revision": 5}}]
)
def test_parse_build_names_the_modules_malformed_error(raw):
    with pytest.raises(TeamCityForgeError) as e:
        api.parse_build({"id": 5, "buildTypeId": "T", **raw})
    assert e.value.kind == "forge_error"


def test_a_boolean_failed_to_start_and_a_missing_one_still_read():
    base = {"id": 5, "buildTypeId": "T"}
    assert api.parse_build({**base, "failedToStart": True}).failed_to_start is True
    assert api.parse_build({**base, "failedToStart": False}).failed_to_start is False
    assert api.parse_build(base).failed_to_start is False
