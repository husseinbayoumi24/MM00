"""Sprint 0: the destructive test fixture must refuse anything that is not provably a disposable test database."""
import pytest

import _safety as s


@pytest.mark.parametrize("url", [
    "postgresql://u:p@db/motabaa_test", "postgresql://u@localhost:5432/test", "postgresql://u@h/ci-tests",
    "postgresql:///motabaa_test?host=/var/run/postgresql", "host=h dbname=app_test user=x", "postgresql://u@h/MOTABAA_TEST"])
def test_test_like_names_are_accepted(url):
    assert s.check_url(url)["dbname"].lower().find("test") >= 0


@pytest.mark.parametrize("url", [
    "postgresql://u:p@db/motabaa", "postgresql://u@h/production", "postgresql://u@h/latest",     # 'latest' contains 'test' but not as a token
    "postgresql://u@h/contest", "postgresql://u@h/", "postgresql://u@h", "", "host=h user=x", "postgresql://u@h/attestation"])
def test_non_test_names_are_refused(url):
    with pytest.raises(s.UnsafeTestDatabase):
        s.check_url(url)


def test_same_target_as_the_real_database_is_refused():
    real = "postgresql://app:secret@127.0.0.1:5432/motabaa_test"       # even a test-looking name is refused if it is the real one
    with pytest.raises(s.UnsafeTestDatabase):
        s.check_url("postgresql://other@localhost/motabaa_test", [real])
    s.check_url("postgresql://other@localhost/motabaa_test", ["postgresql://app@localhost/motabaa"])        # different db: fine
    s.check_url("postgresql://other@otherhost/motabaa_test", [real])                                          # different server: fine


def test_live_database_must_match_and_be_empty_or_marked():
    assert s.check_live("motabaa_test", "motabaa_test", [], False) is True               # empty -> create marker
    assert s.check_live("motabaa_test", "motabaa_test", ["users"], True) is False        # marked -> allowed
    with pytest.raises(s.UnsafeTestDatabase):                                              # redirected by env/service file
        s.check_live("motabaa", "motabaa_test", [], True)
    with pytest.raises(s.UnsafeTestDatabase):                                              # full of tables, no marker
        s.check_live("motabaa_test", "motabaa_test", ["users", "attendance"], False)
