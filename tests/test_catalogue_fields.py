"""Which field of a disclosure-log row is the release date and which the decision."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_catalogue as bc


def pick(**fields):
    return bc.pick_fields(json.dumps(fields))


def test_the_release_date_wins_wherever_it_sits_in_the_row():
    got = pick(**{"Reference": "X1", "Date of application": "1 March 2020", "Date of release": "5 May 2020"})
    assert got[2] == "5 May 2020"
    assert pick(**{"Date received": "1 March 2020", "Date released": "5 May 2020"})[2] == "5 May 2020"
    assert pick(**{"Date": "5 May 2020", "Reference": "X1"})[2] == "5 May 2020"
    assert pick(**{"Date of access": "5 May 2020", "Date": "1 March 2020"})[2] == "5 May 2020"


def test_a_field_that_names_the_release_is_kept_even_beside_decision_or_applicant():
    for name in ("Date of decision and release", "Date of decision/release", "Date Decision Released",
                 "Date released to applicant", "Date documents released", "Publication date", "Date of Disclosure"):
        assert pick(**{"Reference": "X1", name: "5 May 2020"})[2] == "5 May 2020", name
    assert pick(**{"Reference": "X1", "Documents released": "Report", "Date": "5 May 2020"})[2] == "5 May 2020"


def test_a_received_or_decision_date_is_never_the_release_date():
    assert pick(**{"Reference": "X1", "Date received": "1 March 2020"})[2] == ""
    assert pick(**{"Reference": "X1", "Date of FOI decision": "1 March 2020"})[2] == ""
    assert pick(**{"Reference": "X1", "Date of request": "1 March 2020"})[2] == ""


def test_a_decision_date_is_not_the_decision():
    got = pick(**{"Reference": "X1", "Decision date": "5 May 2020", "Decision": "Released in full"})
    assert got[3] == "Released in full" and got[2] == ""
    assert pick(**{"Reference": "X1", "Date of FOI decision": "5 May 2020"})[3] == ""
