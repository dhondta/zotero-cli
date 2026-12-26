# -*- coding: UTF-8 -*-
import json
import logging
from unittest import mock

import pytest
import requests

import zotero
from conftest import default_items, make_item, uri


def titles(z, *filters, **kw):
    return [row[0] for row in z._items(["title"], list(filters), **kw)[1]]


# --- ranking ---

def test_rank_without_date_field(library):
    data = dict(library()._items(["title", "rank"])[1])
    assert data['Delta'] == "1.000" and float(data['Beta']) > 0


def test_rank_single_relation_as_string(library):
    ranks = []
    for relation in (uri("DDDD0003"), [uri("DDDD0003")]):
        items = default_items()
        items[1]['data']['relations']['dc:relation'] = relation
        z = library(items)
        z._items(["title", "rank"])
        ranks.append(dict(z.ranks))
    assert ranks[0] == ranks[1] and ranks[0]['BBBB0002'] > 0


def test_rank_no_dated_item(library):
    z = library([make_item("AAAA0001", date=""), make_item("BBBB0002", date="")])
    assert len(z._items(["title", "rank"])[1]) == 2


def test_rank_filter(library):
    z = library()
    assert titles(z, "rank:>0.9") == ["Delta"]
    assert titles(z, "rank:1") == ["Delta"]
    assert titles(z, "rank:>5") == []
    with pytest.raises(ValueError):
        titles(z, "rank:abc")


# --- filters ---

@pytest.mark.parametrize("filter_, expected", [
    ("date:2018", ["Beta"]),
    ("date:>2016", ["Beta", "Delta"]),
    ("date:<empty>", []),
    ("dateAdded:>=2019", ["Alpha", "Beta"]),
    ("callNumber:>5", ["Delta"]),
    ("collections:<empty>", ["Delta"]),
    ("~collections:<empty>", ["Alpha", "Beta"]),
    ("collections:biblio", ["Alpha", "Beta"]),
    ("url:<empty>", ["Alpha", "Beta"]),
    ("tags:<empty>", ["Alpha", "Beta", "Delta"]),
])
def test_filter(library, filter_, expected):
    assert titles(library(), filter_) == expected


@pytest.mark.parametrize("filter_", ["date:=2020", "nosuchfield:x", "nosuchfield:-", "title"])
def test_bad_filter(library, filter_):
    with pytest.raises(ValueError):
        titles(library(), filter_)


def test_bad_field(library):
    with pytest.raises(ValueError, match="Bad field name 'nosuchfield'"):
        library()._items(["nosuchfield"])


@pytest.mark.parametrize("filter_, expected", [
    ("collections:-", [["Delta", "-"]]),               # its only relation is in a collection
    ("collections:biblio", [["Alpha", "1"], ["Beta", "-"]]),
])
def test_citations_with_collections_filter(library, filter_, expected):
    assert library()._items(["title", "citations"], [filter_])[1] == expected


# --- fields ---

@pytest.mark.parametrize("pages, expected", [("1-10", "10"), ("7-7", "1"), ("5", "5"), ("", "-"), ("n/a", "-")])
def test_num_pages(library, pages, expected):
    assert library([make_item("AAAA0001", pages=pages)])._items(["title", "numPages"])[1] == [["Title", expected]]


def test_standalone_attachment(library):
    pdf = {'key': "SSSS0001", 'meta': {}, 'data': {'key': "SSSS0001", 'itemType': "attachment", 'title': "a.pdf"}}
    fields = ["title", "date", "authors", "editors", "firstAuthor", "numAuthors", "numCreators", "numEditors",
              "abstractShortNote", "collections", "citations", "rank"]
    assert len(library(default_items() + [pdf])._items(fields)[1]) == 4


def test_note_fields(library):
    z = library(notes=[{'key': "NOTE0001", 'data': {'parentItem': "AAAA0001", 'note': "<p>What: a nice tool</p>"}}])
    assert dict(z._items(["title", "what"])[1])['Alpha'] == "a nice tool"


def test_num_annotations(library):
    z = library(attachments=[{'key': "PDFF0001", 'data': {'title': "a.pdf", 'parentItem': "AAAA0001"}}],
                annotations=[{'key': "ANNO0001", 'data': {'parentItem': "PDFF0001"}}])
    assert dict(z._items(["title", "numAnnotations"])[1]) == {'Alpha': "1", 'Beta': "-", 'Delta': "-"}


def test_unparseable_date(library, caplog):
    z = library([make_item("AAAA0001", "Undated", "n.d. foo"), make_item("BBBB0002", "Dated", "2020")])
    assert z._items(["title", "year"], sort="date")[1] == [["Undated", "-"], ["Dated", "2020"]]
    assert len([r for r in caplog.records if "Bad datetime format" in r.message]) == 1


def test_sort_bad_integer():
    assert zotero.ZoteroCLI.sort("abc", "callNumber") == -1


# --- commands ---

def test_show_without_title(library, capsys):
    library().show(["year", "itemType"])
    assert "2015" in capsys.readouterr().out


def test_view(library, capsys):
    z = library()
    z.view("title", "nomatch", ["title"])
    assert capsys.readouterr().out == ""
    z.view("title", "Alpha", ["title", "relations"])
    assert "Beta" in capsys.readouterr().out


def test_export_keeps_items_with_empty_fields(library, tmp_path):
    library().export(["title", "url"], output_format="csv")
    assert (tmp_path / "export.csv").read_text().splitlines() == \
           ["Title,Url", "Alpha,-", "Beta,-", "Delta,http://example.com/x"]


def test_export_xlsx_many_columns(library, tmp_path):
    z = library([make_item("AAAA0001", **{f"field{i:02}": str(i) for i in range(30)})])
    z.export([f"field{i:02}" for i in range(30)])
    assert (tmp_path / "export.xlsx").stat().st_size > 0


def test_export_no_data(library, tmp_path):
    library().export(["title"], ["title:nomatch"])
    assert not (tmp_path / "export.xlsx").exists()


@pytest.mark.parametrize("error, message", [
    (requests.exceptions.SSLError(), "SSL certificate check failure"),
    (requests.exceptions.ReadTimeout(), "Could not check link"),
    (requests.exceptions.TooManyRedirects(), "Could not check link"),
])
def test_export_check_url_errors(library, tmp_path, caplog, error, message):
    with mock.patch.object(zotero, "_check_url", side_effect=error):
        library().export(["title", "url"], line_format="{link}", output_format="md", check_url=True)
    assert message in caplog.text
    assert "Delta" in (tmp_path / "export.md").read_text()


def test_check_url():
    with mock.patch.object(zotero.requests, "get") as get:
        get.return_value.status_code, get.return_value.text = 404, ""
        assert zotero._check_url("example.com/x") == "http://example.com/x"
        assert get.call_args.kwargs['timeout'] > 0
        assert zotero._check_url("https://notarxiv.org/x") is not None
        get.reset_mock()
        assert zotero._check_url("https://arxiv.org/x") is None
        assert zotero._check_url("https://www.arxiv.org/x") is None
        get.assert_not_called()


# --- download ---

class FakeZotero:
    """ Paginated API: only .everything(...) gets more than the first page. """
    def __init__(self, *args):
        self.children_calls = 0
        FakeZotero.instance = self

    def everything(self, query):
        return query['all']

    def _query(self, items):
        class Query(dict):
            def __iter__(self):
                return iter(items[:1])
        return Query(all=items)

    def collections(self):
        return self._query([{'key': f"COLL000{i}", 'data': {'name': f"C{i}"}} for i in range(3)])

    def top(self):
        item = make_item("AAAA0001")
        item['meta']['numChildren'] = 2
        return self._query([item])

    def children(self, key):
        self.children_calls += 1
        return self._query([{'key': "NOTE0001", 'data': {'itemType': "note", 'parentItem': key, 'note': "x"}},
                            {'key': "PDFF0001", 'data': {'itemType': "attachment", 'parentItem': key, 'title': "p"}}])

    def items(self, itemType):
        assert itemType == "annotation"
        return self._query([{'key': "ANNO0001", 'data': {'itemType': "annotation", 'parentItem': "PDFF0001"}}])


def test_download(library, tmp_path, monkeypatch):
    library()  # creates the cache folder
    cache = tmp_path / ".zotero" / "cache" / "123"
    for path in cache.iterdir():
        path.unlink()
    monkeypatch.setattr(zotero.zotero, "Zotero", FakeZotero)
    z = zotero.ZoteroCLI(creds_file=zotero.CREDS_FILE, logger=logging.getLogger("tests"))
    expected = {'collections': 3, 'items': 1, 'attachments': 1, 'notes': 1, 'annotations': 1}
    assert {k: len(getattr(z, k)) for k in expected} == expected
    assert {k: len(json.loads((cache / f"{k}.json").read_text())) for k in expected} == expected
    assert FakeZotero.instance.children_calls == 1
