"""A rerun of a build that finished only moments ago is refused for every type (default deny that does not
depend on the list of self-retrying types). The age is TeamCity's own clock (its Date header) minus the build's
finish date."""

import pytest
from tc_helpers import NOW, FakeTeamCity, make_cfg
from test_tc_rerun import expect_refused, failed_pr, request, selection

from archon_forge.teamcity import checks_rerun
from archon_forge.teamcity.errors import TeamCityForgeError


def stamp(seconds_ago: float) -> str:
    import datetime as dt

    moment = dt.datetime.fromtimestamp(NOW - seconds_ago, dt.timezone.utc)
    return moment.strftime("%Y%m%dT%H%M%S+0000")


def setup(tmp_path, seconds_ago, **over):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **over)
    failed_pr(fake)
    fake.builds[-1]["finishDate"] = stamp(seconds_ago)
    return fake, cfg


def test_a_build_that_finished_ten_seconds_ago_is_refused_even_with_no_listed_retrying_type(
    tmp_path,
):
    fake, cfg = setup(tmp_path, 10)
    assert cfg.self_retrying_build_types == ()
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


def test_a_build_with_no_finish_date_is_refused(tmp_path):
    fake, cfg = setup(tmp_path, 1000)
    del fake.builds[-1]["finishDate"]
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


def test_a_build_with_an_unreadable_finish_date_is_refused(tmp_path):
    fake, cfg = setup(tmp_path, 1000)
    fake.builds[-1]["finishDate"] = "yesterday"
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


def test_a_build_finished_longer_ago_than_the_minimum_is_rerun(tmp_path):
    fake, cfg = setup(tmp_path, 61)
    assert (
        checks_rerun(request(selection(fake, cfg)), cfg, fake)["outcome"] == "applied"
    )


def test_the_minimum_age_is_configurable_and_must_be_above_the_retry_window(tmp_path):
    fake, cfg = setup(tmp_path, 30, rerun_min_age_seconds=20)
    assert (
        checks_rerun(request(selection(fake, cfg)), cfg, fake)["outcome"] == "applied"
    )
    for bad in (0, 16, -1, True, "60"):
        with pytest.raises(TeamCityForgeError):
            make_cfg(tmp_path, rerun_min_age_seconds=bad)


def test_the_default_minimum_age_is_sixty_seconds(tmp_path):
    assert make_cfg(tmp_path).rerun_min_age_seconds == 60.0
