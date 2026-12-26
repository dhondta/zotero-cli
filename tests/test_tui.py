# -*- coding: UTF-8 -*-
"""Tests of the text user interface, run without a terminal."""
import asyncio
import json
from unittest import mock

import pytest

pytest.importorskip("textual")

import zotero  # noqa: E402
from conftest import API_ID, default_items, make_item, uri, write_library  # noqa: E402
from zotero import llm, tui  # noqa: E402


@pytest.fixture
def run(tmp_path, monkeypatch):
    """ Get a function that runs a scenario, i.e. a coroutine function taking the application and its pilot. """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(zotero, "CACHE_PATH", type(zotero.CACHE_PATH)(str(tmp_path / ".zotero" / "cache")))
    monkeypatch.setattr(tui, "SETTINGS_FILE", tmp_path / ".zotero" / "tui.json")
    monkeypatch.setattr(llm, "MODEL_PATH", tmp_path / "models")
    monkeypatch.setattr(llm, "DB_PATH", tmp_path / "llm.db")

    def _run(scenario, items=None, library=None, credentials=True, **options):
        items = default_items() if items is None else items
        write_library(tmp_path, items, **(library or {}))
        creds = zotero.CREDS_FILE
        creds.id, creds.secret = (API_ID, "key") if credentials else ("", "")

        async def main():
            app = tui.ZoteroTUI(data_dir=tmp_path / "Zotero", **options)
            async with app.run_test(size=(150, 45)) as pilot:
                await settle(app, pilot)
                await scenario(app, pilot)
        asyncio.run(main())
    return _run


async def settle(app, pilot):
    """ Wait for the background jobs and the resulting updates. """
    for _ in range(3):
        await pilot.pause()
        await app.workers.wait_for_complete()
    await pilot.pause()


def titles(app):
    return [row[app.fields.index("title") + 1] for row in app.rows]


async def set_filters(app, pilot, filters, limit=""):
    app.query_one("#filters").value, app.query_one("#limit").value = filters, limit
    app.query_one("#filters").focus()
    await pilot.press("enter")
    await settle(app, pilot)


# --- filters ---

@pytest.mark.parametrize("text, expected", [
    ("", []),
    ("detect year:>=2018", ["title:detect", "year:>=2018"]),
    ('"date:>Sep 2018" ~tags:"to read"', ["date:>Sep 2018", "~tags:to read"]),
    (r"title:\d+\s", [r"title:\d+\s"]),
    ("url:<empty>", ["url:<empty>"]),
])
def test_parse_filters(text, expected):
    assert tui.parse_filters(text) == expected
    assert tui.parse_filters(tui.format_filters(expected)) == expected


@pytest.mark.parametrize("field, value", [
    ("title", 'A "quoted" title (v1.0) [draft]: 50% $x'), ("tags", "to read"), ("year", "2020"),
    ("authors", "Smith John"), ("collections", "Biblio"), ("itemType", "journal article"),
])
def test_value_filter(library, field, value):
    z = library([make_item("AAAA0001", 'A "quoted" title (v1.0) [draft]: 50% $x', tags=[{'tag': "to read"}]),
                 make_item("BBBB0002", "Other", "2019", itemType="book", collections=[], creators=[])])
    filters = tui.parse_filters(tui.format_filters([tui.value_filter(field, value)]))
    assert [row[0] for row in z._items(["key"], filters)[1]] == ["AAAA0001"]


def test_filter_sort_and_limit(run):
    async def scenario(app, pilot):
        assert titles(app) == ["Alpha", "Beta", "Delta"]
        await set_filters(app, pilot, "year:>=2018")
        assert titles(app) == ["Beta", "Delta"]
        await set_filters(app, pilot, "", ">rank:1")
        assert titles(app) == ["Delta"]
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("o")
        await settle(app, pilot)
        assert titles(app) == ["Delta", "Beta", "Alpha"]
        # an error is reported and does not prevent from continuing
        await set_filters(app, pilot, "nosuchfield:x")
        assert any("Bad field name" in n.message for n in app._notifications)
        await set_filters(app, pilot, "alpha")
        assert titles(app) == ["Alpha"]
    run(scenario)


def test_sidebar(run):
    async def scenario(app, pilot):
        nodes = {}

        def walk(node):
            nodes[str(node.label)] = node
            for child in node.children:
                walk(child)
        tree = app.query_one("#sidebar")
        walk(tree.root)
        assert nodes['Sub'].parent is nodes['Biblio'] and "Removed" not in nodes
        for label, expected in [("Biblio", ["Alpha", "Beta"]), ("Unfiled items", ["Delta"]), ("Sub", []),
                                ("All items", ["Alpha", "Beta", "Delta"]), ("no-url", ["Alpha", "Beta"])]:
            tree.post_message(tree.NodeSelected(nodes[label]))
            await settle(app, pilot)
            assert titles(app) == expected, label
    collection = lambda key, name, **kw: {'key': key, 'data': {'key': key, 'name': name, **kw}}
    run(scenario, library={'collections': [
        collection("COLL0001", "Biblio", parentCollection=False),
        collection("COLL0002", "Sub", parentCollection="COLL0001"), collection("COLL0003", "Removed", deleted=True)]})


def test_command_line_options(run):
    async def scenario(app, pilot):
        assert app.fields == ["title", "rank"] and titles(app) == ["Delta", "Beta"]
    run(scenario, fields=["title", "rank"], filters=["date:>2016"], sort="rank", desc=True)


def test_fields_and_settings(run, tmp_path):
    async def choose(app, pilot):
        await pilot.press("f")
        await pilot.pause()
        app.screen.query_one("#fields-input").value = "title nosuchfield"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, tui.FieldsDialog)  # refused
        app.screen.query_one("#fields-input").value = "title numPages"
        await pilot.press("enter")
        await settle(app, pilot)
        assert app.rows[0][1:] == ["Alpha", "10"]

    async def restored(app, pilot):
        assert app.fields == ["title", "numPages"]
    run(choose)
    assert json.loads((tmp_path / ".zotero" / "tui.json").read_text())['fields'] == ["title", "numPages"]
    run(restored)


# --- items ---

def test_mark(run, tmp_path):
    marks = tmp_path / ".zotero" / "cache" / API_ID / "marks.json"

    async def scenario(app, pilot):
        await pilot.press("r")
        assert json.loads(marks.read_text()) == {'read': ["AAAA0001"]}
        await pilot.press("r")
        assert json.loads(marks.read_text()) == {}
        # several items
        await pilot.press("space", "space", "i")
        await settle(app, pilot)
        assert json.loads(marks.read_text()) == {'irrelevant': ["AAAA0001", "BBBB0002"]} and titles(app) == ["Delta"]
        # hidden items can be shown and restored
        await pilot.press("h")
        await settle(app, pilot)
        assert len(app.rows) == 3
        await pilot.press("ctrl+a", "i")
        await settle(app, pilot)
        assert len(json.loads(marks.read_text())['irrelevant']) == 3
        await pilot.press("ctrl+a", "i")
        await settle(app, pilot)
        assert json.loads(marks.read_text()) == {}
    run(scenario)


def test_details_and_links(run, tmp_path):
    folder = tmp_path / "Zotero" / "storage"
    for key, name in [("PDFF0001", "a.pdf"), ("EXEE0001", "b.exe")]:
        (folder / key).mkdir(parents=True)
        (folder / key / name).write_text("x")
    attachment = lambda key, name: {'key': key, 'data': {'itemType': "attachment", 'parentItem': "AAAA0001",
                                                         'title': name, 'filename': name, 'linkMode': "imported_file"}}

    async def scenario(app, pilot):
        text = str(app.query_one("#details-text").content)
        assert "[Alpha]" in text and "Smith John" in text and "a note" in text and "First sentence" in text
        assert [kind for kind, _ in app.link_targets] == ["url", "url", "file", "file", "file", "item"]
        with mock.patch.object(tui, "open_file") as open_file, mock.patch.object(app, "open_url") as open_url:
            for target in app.link_targets[:-1]:
                app.open_target(*target)
            app.open_target("url", "file:///etc/passwd")
            assert [c.args[0] for c in open_url.call_args_list] == ["http://example.com", "https://doi.org/10.1/x"]
            # neither run an executable nor leave the storage folder
            assert [c.args[0] for c in open_file.call_args_list] == [folder / "PDFF0001" / "a.pdf", folder / "EXEE0001"]
        app.open_target(*app.link_targets[-1])
        await settle(app, pilot)
        assert app.current == "BBBB0002"
        await set_filters(app, pilot, "alpha beta")
        assert app.rows == [] and app.current is None
        app.go_to_item("DDDD0003")
        await settle(app, pilot)
        assert titles(app) == ["Delta"]
    items = default_items()
    items[0] = make_item("AAAA0001", "[Alpha]", "2015", uri("BBBB0002"), url="http://example.com",
                         DOI="https://doi.org/10.1/x")
    run(scenario, items, {'attachments': [attachment("PDFF0001", "a.pdf"), attachment("EXEE0001", "b.exe"),
                                          attachment("BADD0001", "../PDFF0001/none.pdf")],
                          'notes': [{'key': "NOTE0001", 'data': {'itemType': "note", 'parentItem': "AAAA0001",
                                                                 'note': '<p>a note<img src="data:x"></p>'}}]})


def test_export(run, tmp_path):
    async def scenario(app, pilot):
        await set_filters(app, pilot, "year:>=2018")
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#export-format").value = "csv"
        await pilot.pause()
        await pilot.click("#ok")
        await settle(app, pilot)
        assert (tmp_path / "export.csv").read_text().split("\n")[1:3] == ["2018,Beta,Smith John,journal article",
                                                                         "2021,Delta,Smith John,journal article"]
        app.export({'output_format': "md", 'line_format': "{nosuchfield}", 'check_url': False})
        await settle(app, pilot)
        assert any("nosuchfield" in n.message for n in app._notifications)
    run(scenario)


def test_values(run):
    async def scenario(app, pilot):
        app.query_one("#tabs").active = "values-tab"
        await pilot.pause()
        fields = app.query_one("#value-fields")
        fields.highlighted = fields.get_option_index("year")
        fields.action_select()
        await settle(app, pilot)
        assert app.value_list == ["2015", "2018", "2021"]
        await pilot.press("down", "enter")
        await settle(app, pilot)
        assert app.query_one("#tabs").active == "library" and titles(app) == ["Beta"]
    run(scenario)


def test_chart_and_help(run):
    async def scenario(app, pilot):
        for key in ["p", "question_mark"]:
            await pilot.press(key)
            await settle(app, pilot)
            assert isinstance(app.screen, tui.TextDialog)
            await pilot.press("q")  # does not quit from a dialog
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
    run(scenario)


# --- library ---

def test_update(run):
    async def scenario(app, pilot):
        with mock.patch.object(app, "load_library") as load:
            await pilot.press("u")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            load.assert_not_called()
            await pilot.press("u")
            await pilot.pause()
            await pilot.click("#ok")
            await pilot.pause()
            load.assert_called_once_with(True)
    run(scenario)


def test_credentials(run, tmp_path):
    async def scenario(app, pilot):
        assert isinstance(app.screen, tui.CredentialsDialog)
        app.screen.query_one("#api-id").value, app.screen.query_one("#api-key").value = API_ID, "newkey"
        with mock.patch.object(type(zotero.CREDS_FILE), "save") as save:
            await pilot.click("#ok")
            await settle(app, pilot)
            save.assert_called_once()
        assert len(app.rows) == 3 and zotero.CREDS_FILE.secret == "newkey"
    run(scenario, credentials=False)


def test_library_error(run):
    async def scenario(app, pilot):
        with mock.patch.object(zotero, "ZoteroCLI", side_effect=RuntimeError("no network")):
            app.load_library()
            await settle(app, pilot)
        assert any("no network" in n.message for n in app._notifications)
        assert "not loaded" in str(app.query_one("#status").content)
    run(scenario)


def test_empty_library(run):
    async def scenario(app, pilot):
        assert app.rows == [] and app._notifications._notifications == {}
    run(scenario, [])


# --- questions ---

class FakeAssistant:
    def __init__(self, name, logger, progress):
        self.name = name

    def ask(self, question):
        return [("PDFF0001/a.pdf", "An excerpt [1].")], iter(["It ", "[works]."])

    def close(self):
        pass


def test_ask(run, tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "m.gguf").write_bytes(b"GGUF")

    async def scenario(app, pilot):
        app.query_one("#tabs").active = "ask"
        await pilot.pause()
        with mock.patch.object(llm, "Assistant", FakeAssistant):
            await pilot.press(*"why", "enter")
            await settle(app, pilot)
        chat = app.query_one("#chat")
        assert [str(w.content) for w in chat.query("#chat > Static")] == ["why", "It [works]."]
        assert "Alpha" in str(chat.query_one(".excerpt").content) and app.job is None
    run(scenario, library={'attachments': [{'key': "PDFF0001", 'data': {'itemType': "attachment", 'title': "a.pdf",
                                                                       'parentItem': "AAAA0001"}}]})


def test_ask_without_model(run):
    async def scenario(app, pilot):
        app.query_one("#tabs").active = "ask"
        await pilot.pause()
        await pilot.press(*"why", "enter")
        await settle(app, pilot)
        assert any("No model installed" in n.message for n in app._notifications) and app.job is None
    run(scenario)


def test_choose_online_model(run):
    async def scenario(app, pilot):
        select = app.query_one("#ask-model")
        assert not isinstance(select.value, str)
        select.value = "claude"
        await settle(app, pilot)
        assert llm.selected_model() == "claude" and "Anthropic" in str(app.query_one("#ask-status").content)
        # a specific one
        app.query_one("#tabs").active = "ask"
        await pilot.pause()
        app.install_pressed()
        await pilot.pause()
        app.screen.query_one("#model-path").value = "gemini:gemini-x"
        app.screen.query_one("#model-path").focus()
        await pilot.press("enter")
        await settle(app, pilot)
        assert llm.selected_model() == select.value == "gemini:gemini-x" and app.job is None
    run(scenario)


def test_ingest_can_be_stopped(run):
    steps = []

    def ingest(data_dir, logger, progress):
        with progress(total=1000) as bar:
            for i in range(1000):
                steps.append(i)
                bar.update(1)
                if i == 3:
                    app_ref[0].stop_job.set()
    app_ref = []

    async def scenario(app, pilot):
        app_ref.append(app)
        with mock.patch.object(llm, "ingest", ingest):
            app.ingest_pressed()
            app.ingest_pressed()  # only one job at a time
            await settle(app, pilot)
        assert steps == [0, 1, 2, 3, 4] and str(app.query_one("#ask-status").content) == "Stopped"
    run(scenario)


def test_missing_dependency(cli):
    blocker = cli.home / "textual.py"
    blocker.write_text("raise ImportError('No module named textual')")
    r = cli("tui")  # the current folder comes first in the path when running with -c
    assert r.returncode == 1 and "pip install zotero-cli-tool[tui]" in r.stderr and "Traceback" not in r.stderr
