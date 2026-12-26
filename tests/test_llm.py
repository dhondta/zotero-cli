# -*- coding: UTF-8 -*-
"""Tests of the GPT feature, with a fake embedding function and a fake language model."""
import os
import sys
import types
import zipfile
from unittest import mock

import pytest

from zotero import gpt


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(gpt, "DB_PATH", tmp_path / "gpt.db")
    monkeypatch.setattr(gpt, "MODEL_PATH", tmp_path / "models")
    monkeypatch.setattr(gpt, "DATA_DIR", tmp_path / "Zotero")


@pytest.fixture
def storage(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")

    class WordsEmbedder:
        """ Embed on the presence of a few words. """
        def __init__(self, logger):
            pass

        def __call__(self, texts):
            return np.array([[t.lower().count(w) for w in ("packer", "entropy", "cat")] for t in texts], dtype=np.float32)
    monkeypatch.setattr(gpt, "Embedder", WordsEmbedder)
    folder = tmp_path / "Zotero" / "storage"
    for key, name, content in [("AAAA0001", "packer.txt", "A packer compresses a program."),
                               ("BBBB0002", "cat.html", "<html><script>var packer;</script><p>The cat sleeps.</p>")]:
        (folder / key).mkdir(parents=True)
        (folder / key / name).write_text(content)
    (folder / "AAAA0001" / ".zotero-ft-cache").write_text("ignored")
    return folder


def sources():
    with gpt.Database() as db:
        return sorted(db.documents()), len(db)


def make_model(name="model.gguf"):
    gpt.MODEL_PATH.mkdir(exist_ok=True)
    (gpt.MODEL_PATH / name).write_bytes(b"GGUF")


# --- extraction ---

def test_split():
    text = " ".join(f"This is the sentence number {i}." for i in range(200))
    chunks = gpt._split(text, 300, 50)
    assert all(0 < len(c) <= 300 for c in chunks) and all(c.endswith(".") for c in chunks)
    assert all(f"number {i}." in " ".join(chunks) for i in range(200))
    assert gpt._split("x" * 1000, 300, 50)[0] == "x" * 300  # no separator at all
    assert gpt._split(" \n ") == []


@pytest.mark.parametrize("name, part, content", [
    ("a.docx", "word/document.xml", '<d xmlns:w="w"><w:p><w:r><w:t>Hello </w:t></w:r><w:r><w:t>world</w:t></w:r></w:p></d>'),
    ("a.pptx", "ppt/slides/slide1.xml", '<d xmlns:a="a"><a:p><a:r><a:t>Hello world</a:t></a:r></a:p></d>'),
    ("a.odt", "content.xml", '<d xmlns:text="t"><text:p>Hello <text:span>world</text:span></text:p></d>'),
    ("a.epub", "OEBPS/ch1.xhtml", "<html><body><p>Hello world</p></body></html>"),
])
def test_load_archives(tmp_path, name, part, content):
    with zipfile.ZipFile(tmp_path / name, "w") as z:
        z.writestr(part, content)
    assert gpt._load(tmp_path / name) == (["Hello world"], None)


def test_load_error(tmp_path):
    (tmp_path / "bad.docx").write_text("not a zip")
    chunks, error = gpt._load(tmp_path / "bad.docx")
    assert chunks == [] and "BadZipFile" in error


# --- ingestion ---

def test_ingest_synchronizes(storage):
    gpt.ingest()
    assert sources() == (["AAAA0001/packer.txt", "BBBB0002/cat.html"], 2)
    # nothing to do the second time
    with mock.patch.object(gpt, "ProcessPoolExecutor", side_effect=AssertionError):
        gpt.ingest()
    # one new, one modified, one deleted
    (storage / "CCCC0003").mkdir()
    (storage / "CCCC0003" / "entropy.md").write_text("Entropy is high.")
    (storage / "AAAA0001" / "packer.txt").write_text("Changed.")
    os.utime(storage / "AAAA0001" / "packer.txt", (1, 1))
    (storage / "BBBB0002" / "cat.html").unlink()
    gpt.ingest()
    assert sources() == (["AAAA0001/packer.txt", "CCCC0003/entropy.md"], 2)
    with gpt.Database() as db:
        assert ("AAAA0001/packer.txt", "Changed.") in db.search(gpt.Embedder(None)(["packer"])[0], 5)


def test_ingest_unreadable_and_empty_documents(storage, caplog):
    (storage / "AAAA0001" / "bad.docx").write_text("not a zip")
    (storage / "AAAA0001" / "empty.txt").write_text("")
    gpt.ingest()
    assert "Could not read 'AAAA0001/bad.docx'" in caplog.text and "No text in 'AAAA0001/empty.txt'" in caplog.text
    # the unreadable document is tried again the next time, not the empty one
    assert sources() == (["AAAA0001/empty.txt", "AAAA0001/packer.txt", "BBBB0002/cat.html"], 2)


def test_store_is_atomic(storage):
    gpt.ingest()
    with gpt.Database() as db, pytest.raises(AttributeError):
        db.store("AAAA0001/packer.txt", 1, ["x"], ["not an array"])
    assert sources()[1] == 2


def test_embedder(monkeypatch):
    np = pytest.importorskip("numpy")

    class Llama:
        def __init__(self, **kw):
            assert kw['embedding'] and kw['model_path'].endswith(gpt.EMBEDDING_MODEL)

        def embed(self, text, truncate):
            return [3., 4.] if text else [0., 0.]
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=Llama))
    with mock.patch.object(gpt, "_download") as download:
        assert np.allclose(gpt.Embedder(gpt._logger)(["a", ""]), [[.6, .8], [0., 0.]])
    assert download.call_args.args[0] == gpt.EMBEDDING_MODEL_URL
    assert gpt.installed_models() == []  # not proposed for answering questions


def test_ingest_bad_data_dir(tmp_path):
    pytest.importorskip("tqdm")
    with pytest.raises(gpt.GPTError, match="does not exist"):
        gpt.ingest(tmp_path / "nowhere")


# --- models ---

def test_install_local_file(tmp_path):
    source = tmp_path / "my.gguf"
    source.write_bytes(b"GGUF...")
    gpt.install(str(source))
    assert source.exists() and gpt.selected_model() == "my.gguf"
    (tmp_path / "bad.gguf").write_bytes(b"<html>")
    with pytest.raises(gpt.GPTError, match="GGUF format"):
        gpt.install(str(tmp_path / "bad.gguf"))


def test_install_errors():
    with pytest.raises(gpt.GPTError, match="--download"):
        gpt.install()
    with pytest.raises(gpt.GPTError, match="neither"):
        gpt.install("unknown.gguf", download=True)


@pytest.mark.parametrize("content, size, error", [
    (b"GGUF1234", 8, None), (b"GGUF", 8, "Incomplete"), (b"<html>..", 8, "GGUF format"),
])
def test_install_download(content, size, error):
    import requests
    with mock.patch.object(requests, "get") as get:
        response = get.return_value.__enter__.return_value
        response.headers, response.iter_content.return_value = {'content-length': str(size)}, [content]
        if error is None:
            gpt.install(download=True)
            assert gpt.selected_model() == gpt.MODEL_DEFAULT_NAME
        else:
            with pytest.raises(gpt.GPTError, match=error):
                gpt.install(download=True)
            assert list(gpt.MODEL_PATH.iterdir()) == []


def test_select():
    make_model("a.gguf"), make_model("b.gguf")
    gpt.select("b.gguf")
    assert gpt.selected_model() == "b.gguf"
    (gpt.MODEL_PATH / "default").write_text("ggml-gpt4all-j-v1.3-groovy.bin")  # former format
    assert gpt.selected_model() == "a.gguf"
    with pytest.raises(gpt.GPTError, match="not installed"):
        gpt.select("c.gguf")


# --- questions ---

@pytest.mark.parametrize("mute", [False, True])
def test_ask(storage, monkeypatch, capsys, mute):
    gpt.ingest()
    make_model("a.gguf"), make_model("b.gguf")
    calls = {}

    class Llama:
        def __init__(self, model_path, **kw):
            calls['model'] = model_path

        def create_chat_completion(self, messages, **kw):
            calls['messages'] = messages
            return iter([{'choices': [{'delta': d}]} for d in ({'role': "assistant"}, {'content': "It "},
                                                               {'content': "compresses."}, {})])

        def close(self):
            calls['closed'] = True
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=Llama))
    monkeypatch.setattr(gpt, "N_CHUNKS", 1)
    with mock.patch.object(gpt, "std_input", side_effect=["", "What does a packer do ?", EOFError]):
        gpt.ask("b.gguf", show_content=True, mute_stream=mute)
    out = capsys.readouterr().out
    assert out.count("It compresses.") == 1 and "AAAA0001/packer.txt" in out and "cat.html" not in out
    assert calls['model'].endswith("b.gguf") and calls['closed']
    assert "A packer compresses a program." in calls['messages'][1]['content']


def test_ask_errors(monkeypatch):
    with pytest.raises(gpt.GPTError, match="No model installed"):
        gpt.ask()
    make_model()
    monkeypatch.setitem(sys.modules, "llama_cpp", None)  # makes the import fail
    with pytest.raises(gpt.GPTError, match=r"pip install zotero-cli-tool\[gpt\]"):
        gpt.ask()


def test_command_line(cli):
    r = cli("--help")
    assert r.returncode == 0 and all(command in r.stdout for command in gpt.COMMANDS)
    # neither credentials nor a cached library are needed
    (cli.home / ".zotero" / "creds.txt").unlink()
    r = cli("ask")
    assert r.returncode == 1 and "No model installed" in r.stderr and "Traceback" not in r.stderr
    (cli.home / "my.gguf").write_bytes(b"GGUF")
    assert cli("install", "my.gguf").returncode == 0
    assert (cli.home / ".zotero" / "models" / "default").read_text() == "my.gguf"
