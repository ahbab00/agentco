"""Only the experience note leaves a title; a dash-separated part of the role stays. Synthetic fixture."""
import pytest

from agentco import cli
from agentco.jobs import model
from tests.test_jobs_parsers import FIX, parse


def by_id():
    return {l.source_job_id: l for l in parse("linkedin_suffix_titles.eml").listings}


def test_role_suffix_stays_and_only_the_experience_note_is_removed():
    c = by_id()
    assert len(c) == 6
    assert c["3900000301"].title == "Operations Analyst – Retail & Logistics"
    assert (c["3900000301"].experience_min_years, c["3900000301"].experience_text) == (4, "4+yrs")
    assert c["3900000302"].title == "Platform Engineer - Cloud & Data"
    assert (c["3900000302"].experience_min_years, c["3900000302"].experience_text) == (3, "3-5 years")
    assert c["3900000303"].title == "Support Lead – Customer Success"
    assert (c["3900000303"].experience_min_years, c["3900000303"].experience_text) == (2, "2+ yrs")
    assert c["3900000306"].title == "Data Engineer - Pipelines & Platforms"
    assert (c["3900000306"].experience_min_years, c["3900000306"].experience_text) == (0, "Fresher")


def test_a_dash_suffix_without_an_experience_note_is_untouched():
    c = by_id()
    assert c["3900000304"].title == "Research Associate – Climate & Energy"
    assert c["3900000305"].title == "Developer - Remote"
    assert c["3900000304"].experience_min_years is None and c["3900000305"].experience_text == ""


def test_company_location_and_badges_are_still_separate_here():
    l = by_id()["3900000301"]
    assert (l.company, l.location) == ("Fictional Retail Co", "Gotham City (Remote)")
    assert l.extra["badges"] == {"easy_apply": True}


@pytest.mark.parametrize("raw,expected", [
    ("Operations Analyst – Retail & Logistics_4+yrs", "Operations Analyst – Retail & Logistics"),
    ("Operations Analyst – Retail & Logistics _ 4+ yrs", "Operations Analyst – Retail & Logistics"),
    ("Operations Analyst – Retail & Logistics (4+ yrs)", "Operations Analyst – Retail & Logistics"),
    ("Operations Analyst – Retail & Logistics - 3-5 years", "Operations Analyst – Retail & Logistics"),
    ("Operations Analyst – Retail & Logistics | Fresher", "Operations Analyst – Retail & Logistics"),
    ("Operations Analyst – Retail & Logistics", "Operations Analyst – Retail & Logistics"),
    ("Analyst, 4+ yrs", "Analyst"),
    ("Senior ML Engineer (4+ yrs)", "Senior ML Engineer"),
    ("Machine Learning Intern", "Machine Learning Intern"),
    ("Engineer (Backend)", "Engineer (Backend)"),
    ("4+ yrs", "4+ yrs"),                                    # nothing would be left: keep it
])
def test_split_experience_from_title(raw, expected):
    assert model.split_experience_from_title(raw) == expected


def test_jobs_parse_file_prints_the_experience_fields(capsys):
    class Args:
        path = str(FIX / "linkedin_suffix_titles.eml")
        sender, subject = "", ""
    assert cli.cmd_jobs_parse_file(Args) == 0
    out = capsys.readouterr().out
    assert "experience_min_years=4 experience_text='4+yrs'" in out
    assert "experience_min_years=3 experience_text='3-5 years'" in out
    assert "experience_min_years=0 experience_text='Fresher'" in out
    assert out.count("experience_min_years=None experience_text=''") == 2          # absent -> printed as None / ''
    assert "Operations Analyst – Retail & Logistics |" in out
