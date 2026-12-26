# -*- coding: UTF-8 -*-
"""Tests of the command-line tool, for what depends on the parsing of its arguments."""
import json

from conftest import make_item, write_library


def check(r):
    assert r.returncode == 0 and "Traceback" not in r.stderr, r.stderr
    return r.stdout


def test_predefined_query(cli):
    out = check(cli("show", "-", "--query", "top-10-most-relevants"))
    assert all(title in out for title in ["Alpha", "Beta", "Delta"])
    assert out.index("Delta") < out.index("Alpha")  # sorted by descending date


def test_credentials_options_replace_saved_ones(cli):
    write_library(cli.home, [make_item("AAAA0001")], api_id="999")
    assert check(cli("-i", "999", "-k", "newkey", "count")).strip() == "1"
    assert (cli.home / ".zotero" / "creds.txt").read_text() == "999:newkey"


def test_reset_items_keeps_collections(cli):
    check(cli("reset", "--reset-items"))
    left = {p.name for p in (cli.home / ".zotero" / "cache" / "123").iterdir()}
    assert left == {"collections.json", "marks.json"}


def test_reset(cli):
    check(cli("reset"))
    assert {p.name for p in (cli.home / ".zotero" / "cache" / "123").iterdir()} == {"marks.json"}


def test_plot(cli):
    write_library(cli.home, [make_item("SOFT0001", "Tool", "2019", itemType="computerProgram"), make_item("PAPR0001")])
    assert check(cli("plot", "software-in-time")).split() == ["2019:", "Tool"]


def test_mark_requires_a_selection(cli):
    marks = cli.home / ".zotero" / "cache" / "123" / "marks.json"
    r = cli("mark", "read")
    assert r.returncode != 0 and "No item selected" in r.stderr and marks.read_text() == "{}"
    check(cli("mark", "read", "-f", "title:alpha"))
    assert json.loads(marks.read_text()) == {'read': ["AAAA0001"]}
    check(cli("mark", "read", "-f", "key:."))
    assert len(json.loads(marks.read_text())['read']) == 3


def test_run_as_module(cli):
    assert check(cli("count", module=True)).strip() == "3"


def test_export_limit(cli):
    check(cli("export", "title", "date", "--limit", ">rank:1", "-o", "csv"))
    assert (cli.home / "export.csv").read_text().split() == ["Title,Date", "Delta,2021"]
