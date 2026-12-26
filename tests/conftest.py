# -*- coding: UTF-8 -*-
"""Fixtures for testing Zotero-CLI on a synthetic library, with neither network access nor use of the real ~/.zotero."""
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# the package creates and reads ~/.zotero while being imported ; so, HOME must be redirected before importing it
_HOME = tempfile.TemporaryDirectory(prefix="zotero-cli-tests-")
os.environ['HOME'] = _HOME.name

import zotero  # noqa: E402

API_ID = "123"
SRC = Path(__file__).parent.parent / "src"


def make_item(key, title="Title", date="2020", related=None, **data):
    d = {'key': key, 'itemType': "journalArticle", 'title': title, 'date': date, 'url': "", 'pages': "", 'extra': "",
         'creators': [{'creatorType': "author", 'lastName': "Smith", 'firstName': "John"}], 'callNumber': "",
         'abstractNote': "First sentence. Second one.", 'tags': [], 'collections': ["COLL0001"],
         'relations': {} if related is None else {'dc:relation': related}, 'dateAdded': "2020-01-01T00:00:00Z"}
    d.update(data)
    return {'key': key, 'meta': {'numChildren': 0}, 'data': d}


def uri(key):
    return f"http://zotero.org/users/{API_ID}/items/{key}"


def default_items():
    return [
        make_item("AAAA0001", "Alpha", "2015", [uri("BBBB0002")], pages="1-10"),
        # a single relation is a string, not a list
        make_item("BBBB0002", "Beta", "2018", uri("DDDD0003"), pages="5"),
        make_item("DDDD0003", "Delta", "2021", [uri("BBBB0002")], collections=[], callNumber="7",
                  url="http://example.com/x", dateAdded="2018-01-01T00:00:00Z"),
    ]


def write_library(home, items=None, api_id=API_ID, **objects):
    cache = Path(home) / ".zotero" / "cache" / api_id
    cache.mkdir(parents=True, exist_ok=True)
    data = {'items': default_items() if items is None else items, 'attachments': [], 'notes': [], 'annotations': [],
            'collections': [{'key': "COLL0001", 'data': {'key': "COLL0001", 'name': "Biblio"}}], 'marks': {}}
    data.update(objects)
    for name, content in data.items():
        (cache / f"{name}.json").write_text(json.dumps(content))
    return cache


@pytest.fixture
def library(tmp_path, monkeypatch):
    """ Get a function that creates a ZoteroCLI instance from the given items. """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(zotero, "CACHE_PATH", type(zotero.CACHE_PATH)(str(tmp_path / ".zotero" / "cache")))

    def _library(items=None, **objects):
        write_library(tmp_path, items, **objects)
        zotero._ITEMS_CACHE.clear()
        zotero.ZoteroCLI._bad_dates.clear()
        zotero.CREDS_FILE.id, zotero.CREDS_FILE.secret = API_ID, "key"
        return zotero.ZoteroCLI(creds_file=zotero.CREDS_FILE, logger=logging.getLogger("tests"))
    yield _library
    zotero._ITEMS_CACHE.clear()


@pytest.fixture
def cli(tmp_path):
    """ Get a function that runs the command-line tool as its entry point does. """
    write_library(tmp_path)
    creds = tmp_path / ".zotero" / "creds.txt"
    creds.write_text(f"{API_ID}:key")

    def _cli(*args, module=False):
        script = "import sys; sys.argv[0] = 'zotero-cli'; from zotero.__main__ import main; main()"
        cmd = ["-m", "zotero"] if module else ["-c", script]
        # the third-party packages may be in the user's site-packages, which depend on HOME ; so, pass sys.path on
        env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=os.pathsep.join([str(SRC)] + [p for p in sys.path if p]))
        return subprocess.run([sys.executable, *cmd, *args], env=env, cwd=tmp_path, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=120)
    _cli.home = tmp_path
    return _cli
