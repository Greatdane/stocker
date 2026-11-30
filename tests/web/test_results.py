"""What an import did, kept so that the page that says so can be read again."""

import re

from stocker.web.results import KEPT, Results


def test_a_result_kept_is_given_back_and_the_twenty_first_pushes_out_the_first() -> None:
    results = Results()
    ids = [results.keep(("result", number)) for number in range(KEPT)]
    assert len(set(ids)) == KEPT
    assert all(re.fullmatch(r"[0-9a-f]{32}", one) for one in ids)
    # Reading one does not remove it.
    assert results.get(ids[0]) == ("result", 0)
    assert results.get(ids[0]) == ("result", 0)

    last = results.keep(("result", KEPT))
    assert results.get(ids[0]) is None
    assert results.get(ids[1]) == ("result", 1)
    assert results.get(last) == ("result", KEPT)


def test_what_is_no_id_is_not_kept() -> None:
    results = Results()
    results.keep("something")
    for no_id in ("", "0" * 32, "../x", "A" * 32, "0" * 31):
        assert results.get(no_id) is None


def test_a_result_kept_under_a_key_is_found_by_it_until_it_is_pushed_out() -> None:
    results = Results()
    assert results.kept_for("file:token") is None
    first = results.keep("brought", key="file:token")
    assert results.kept_for("file:token") == first
    assert results.kept_for("file:other") is None
    for number in range(KEPT - 1):
        results.keep(("result", number))
    assert results.kept_for("file:token") == first
    results.keep("one more")
    assert results.get(first) is None and results.kept_for("file:token") is None
