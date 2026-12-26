# -*- coding: UTF-8 -*-
"""Tests of the LLM feature, with a fake embedding function, a fake local model and a fake server for online ones."""
import json
import os
import sys
import threading
import types
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from zotero import llm


@pytest.fixture(autouse=True)
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "DB_PATH", tmp_path / "llm.db")
    monkeypatch.setattr(llm, "MODEL_PATH", tmp_path / "models")
    monkeypatch.setattr(llm, "DATA_DIR", tmp_path / "Zotero")


@pytest.fixture
def storage(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")

    class WordsEmbedder:
        """ Embed on the presence of a few words. """
        def __init__(self, logger, progress=None):
            pass

        def __call__(self, texts):
            return np.array([[t.lower().count(w) for w in ("packer", "entropy", "cat")] for t in texts], dtype=np.float32)
    monkeypatch.setattr(llm, "Embedder", WordsEmbedder)
    folder = tmp_path / "Zotero" / "storage"
    for key, name, content in [("AAAA0001", "packer.txt", "A packer compresses a program."),
                               ("BBBB0002", "cat.html", "<html><script>var packer;</script><p>The cat sleeps.</p>")]:
        (folder / key).mkdir(parents=True)
        (folder / key / name).write_text(content)
    (folder / "AAAA0001" / ".zotero-ft-cache").write_text("ignored")
    return folder


def sources():
    with llm.Database() as db:
        return sorted(db.documents()), len(db)


def make_model(name="model.gguf"):
    llm.MODEL_PATH.mkdir(exist_ok=True)
    (llm.MODEL_PATH / name).write_bytes(b"GGUF")


# --- extraction ---

def test_split():
    text = " ".join(f"This is the sentence number {i}." for i in range(200))
    chunks = llm._split(text, 300, 50)
    assert all(0 < len(c) <= 300 for c in chunks) and all(c.endswith(".") for c in chunks)
    assert all(f"number {i}." in " ".join(chunks) for i in range(200))
    assert llm._split("x" * 1000, 300, 50)[0] == "x" * 300  # no separator at all
    assert llm._split(" \n ") == []


@pytest.mark.parametrize("name, part, content", [
    ("a.docx", "word/document.xml", '<d xmlns:w="w"><w:p><w:r><w:t>Hello </w:t></w:r><w:r><w:t>world</w:t></w:r></w:p></d>'),
    ("a.pptx", "ppt/slides/slide1.xml", '<d xmlns:a="a"><a:p><a:r><a:t>Hello world</a:t></a:r></a:p></d>'),
    ("a.odt", "content.xml", '<d xmlns:text="t"><text:p>Hello <text:span>world</text:span></text:p></d>'),
    ("a.epub", "OEBPS/ch1.xhtml", "<html><body><p>Hello world</p></body></html>"),
])
def test_load_archives(tmp_path, name, part, content):
    with zipfile.ZipFile(tmp_path / name, "w") as z:
        z.writestr(part, content)
    assert llm._load(tmp_path / name) == (["Hello world"], None)


def test_load_error(tmp_path):
    (tmp_path / "bad.docx").write_text("not a zip")
    chunks, error = llm._load(tmp_path / "bad.docx")
    assert chunks == [] and "BadZipFile" in error


# --- ingestion ---

def test_ingest_synchronizes(storage):
    llm.ingest()
    assert sources() == (["AAAA0001/packer.txt", "BBBB0002/cat.html"], 2)
    # nothing to do the second time
    with mock.patch.object(llm, "ProcessPoolExecutor", side_effect=AssertionError):
        llm.ingest()
    # one new, one modified, one deleted
    (storage / "CCCC0003").mkdir()
    (storage / "CCCC0003" / "entropy.md").write_text("Entropy is high.")
    (storage / "AAAA0001" / "packer.txt").write_text("Changed.")
    os.utime(storage / "AAAA0001" / "packer.txt", (1, 1))
    (storage / "BBBB0002" / "cat.html").unlink()
    llm.ingest()
    assert sources() == (["AAAA0001/packer.txt", "CCCC0003/entropy.md"], 2)
    with llm.Database() as db:
        assert ("AAAA0001/packer.txt", "Changed.") in db.search(llm.Embedder(None)(["packer"])[0], 5)


def test_ingest_unreadable_and_empty_documents(storage, caplog):
    (storage / "AAAA0001" / "bad.docx").write_text("not a zip")
    (storage / "AAAA0001" / "empty.txt").write_text("")
    llm.ingest()
    assert "Could not read 'AAAA0001/bad.docx'" in caplog.text and "No text in 'AAAA0001/empty.txt'" in caplog.text
    # the unreadable document is tried again the next time, not the empty one
    assert sources() == (["AAAA0001/empty.txt", "AAAA0001/packer.txt", "BBBB0002/cat.html"], 2)


def test_store_is_atomic(storage):
    llm.ingest()
    with llm.Database() as db, pytest.raises(AttributeError):
        db.store("AAAA0001/packer.txt", 1, ["x"], ["not an array"])
    assert sources()[1] == 2


def test_embedder(monkeypatch):
    np = pytest.importorskip("numpy")

    class Llama:
        def __init__(self, **kw):
            assert kw['embedding'] and kw['model_path'].endswith(llm.EMBEDDING_MODEL)

        def embed(self, text, truncate):
            return [3., 4.] if text else [0., 0.]
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=Llama))
    with mock.patch.object(llm, "_download") as download:
        assert np.allclose(llm.Embedder(llm._logger)(["a", ""]), [[.6, .8], [0., 0.]])
    assert download.call_args.args[0] == llm.EMBEDDING_MODEL_URL
    assert llm.installed_models() == []  # not proposed for answering questions


def test_ingest_bad_data_dir(tmp_path):
    pytest.importorskip("tqdm")
    with pytest.raises(llm.LLMError, match="does not exist"):
        llm.ingest(tmp_path / "nowhere")


# --- models ---

def test_install_local_file(tmp_path):
    source = tmp_path / "my.gguf"
    source.write_bytes(b"GGUF...")
    llm.install(str(source))
    assert source.exists() and llm.selected_model() == "my.gguf"
    (tmp_path / "bad.gguf").write_bytes(b"<html>")
    with pytest.raises(llm.LLMError, match="GGUF format"):
        llm.install(str(tmp_path / "bad.gguf"))


def test_install_errors():
    with pytest.raises(llm.LLMError, match="--download"):
        llm.install()
    with pytest.raises(llm.LLMError, match="neither"):
        llm.install("unknown.gguf", download=True)


@pytest.mark.parametrize("content, size, error", [
    (b"GGUF1234", 8, None), (b"GGUF", 8, "Incomplete"), (b"<html>..", 8, "GGUF format"),
])
def test_install_download(content, size, error):
    import requests
    with mock.patch.object(requests, "get") as get:
        response = get.return_value.__enter__.return_value
        response.headers, response.iter_content.return_value = {'content-length': str(size)}, [content]
        if error is None:
            llm.install(download=True)
            assert llm.selected_model() == llm.MODEL_DEFAULT_NAME
        else:
            with pytest.raises(llm.LLMError, match=error):
                llm.install(download=True)
            assert list(llm.MODEL_PATH.iterdir()) == []


def test_select():
    make_model("a.gguf"), make_model("b.gguf")
    llm.select("b.gguf")
    assert llm.selected_model() == "b.gguf"
    (llm.MODEL_PATH / "default").write_text("ggml-gpt4all-j-v1.3-groovy.bin")  # former format
    assert llm.selected_model() == "a.gguf"
    with pytest.raises(llm.LLMError, match="not installed"):
        llm.select("c.gguf")


def test_former_database(tmp_path):
    with llm.Database() as db:
        db.store("AAAA0001/a.txt", 1, [], [])
    llm.DB_PATH.rename(tmp_path / "gpt.db")
    assert sources() == (["AAAA0001/a.txt"], 0) and not (tmp_path / "gpt.db").exists()


# --- questions ---

@pytest.mark.parametrize("mute", [False, True])
def test_ask(storage, monkeypatch, capsys, mute):
    llm.ingest()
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
    monkeypatch.setattr(llm.LocalModel, "n_chunks", 1)
    with mock.patch.object(llm, "std_input", side_effect=["", "What does a packer do ?", EOFError]):
        llm.ask("b.gguf", show_content=True, mute_stream=mute)
    out = capsys.readouterr().out
    assert out.count("It compresses.") == 1 and "AAAA0001/packer.txt" in out and "cat.html" not in out
    assert calls['model'].endswith("b.gguf") and calls['closed']
    assert "A packer compresses a program." in calls['messages'][1]['content']


def test_ask_errors(monkeypatch):
    with pytest.raises(llm.LLMError, match="No model installed"):
        llm.ask()
    make_model()
    monkeypatch.setitem(sys.modules, "llama_cpp", None)  # makes the import fail
    with pytest.raises(llm.LLMError, match=r"pip install zotero-cli-tool\[llm\]"):
        llm.ask()


# --- online models ---

SDK = {'claude': "anthropic", 'chatgpt': "openai", 'gemini': "google.genai"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    """ Fake server of the three providers ; .mode sets how it answers and .requests holds what it received. """
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body, content_type="application/json", status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("x-should-retry", "false")
            self.end_headers()
            self.wfile.write(body)

        def _refused(self):
            if httpd.mode.isdigit():
                self._send(json.dumps({'error': {'type': "error", 'code': int(httpd.mode), 'message': "refused",
                                                 'status': "X"}}).encode(), status=int(httpd.mode))
                return True

        def do_GET(self):
            if not self._refused():
                self._send(json.dumps({
                    'object': "list", 'has_more': False, 'first_id': None, 'last_id': None,
                    'data': [{'id': i, 'type': "model", 'object': "model", 'created': 1, 'owned_by': "x",
                              'display_name': i, 'created_at': "2026-01-01T00:00:00Z"}
                             for i in ["gpt-b", "gpt-a", "claude-a", "embedding-1"]],
                    'models': [{'name': "models/gemini-a"}, {'name': "models/embedding-1"}]}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            httpd.requests.append((self.path, dict(self.headers), body))
            if self._refused():
                return
            complete, path = httpd.mode == "complete", self.path.split("?")[0]
            if path.endswith("/messages"):
                delta = lambda t: {'type': "content_block_delta", 'index': 0, 'delta': {'type': "text_delta", 'text': t}}
                events = [
                    {'type': "message_start", 'message': {
                        'id': "m", 'type': "message", 'role': "assistant", 'content': [], 'model': body['model'],
                        'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 1, 'output_tokens': 1}}},
                    {'type': "content_block_start", 'index': 0, 'content_block': {'type': "text", 'text': ""}},
                    delta("It "), delta("works."), {'type': "content_block_stop", 'index': 0},
                    {'type': "message_delta", 'usage': {'output_tokens': 2}, 'delta': {
                        'stop_reason': "end_turn" if complete else "max_tokens", 'stop_sequence': None}},
                    {'type': "message_stop"}]
            elif path.endswith("/responses"):
                delta = lambda t: {'type': "response.output_text.delta", 'delta': t, 'item_id': "i", 'output_index': 0,
                                   'content_index': 0, 'logprobs': []}
                status = "completed" if complete else "incomplete"
                events = [delta("It "), delta("works."), {'type': f"response.{status}", 'response': {
                    'id': "r", 'object': "response", 'created_at': 1, 'model': body['model'], 'output': [],
                    'status': status, 'incomplete_details': None if complete else {'reason': "max_output_tokens"}}}]
            else:
                delta = lambda t: {'event_type': "step.delta", 'index': 0, 'delta': {'type': "text", 'text': t}}
                events = [delta("It "), delta("works."), {'event_type': "interaction.completed", 'interaction': {
                    'id': "i", 'status': "completed" if complete else "incomplete", 'model': body['model'],
                    'created': "2026-01-01T00:00:00Z", 'updated': "2026-01-01T00:00:00Z"}}]
            self._send("".join(f"event: {e.get('type') or e['event_type']}\ndata: {json.dumps(e)}\n\n"
                               for e in events).encode(), "text/event-stream")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.mode, httpd.requests, url = "complete", [], f"http://127.0.0.1:{httpd.server_port}"
    # neither the environment nor the settings of the user must be used
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "OPENAI_", "GEMINI_", "GOOGLE_")) or name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".zotero" / "cache").mkdir(parents=True)  # created when importing the package, including in workers
    for name, value in [("ANTHROPIC_BASE_URL", url), ("ANTHROPIC_API_KEY", "secret"), ("OPENAI_API_KEY", "secret"),
                        ("OPENAI_BASE_URL", f"{url}/v1"), ("GOOGLE_GEMINI_BASE_URL", url),
                        ("GEMINI_API_KEY", "secret")]:
        monkeypatch.setenv(name, value)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(params=list(SDK))
def provider(request, server):
    pytest.importorskip(SDK[request.param])
    return request.param


def test_online_answer(provider, server):
    online = llm.PROVIDERS[provider]()
    assert list(online.answer("Be brief.", "Why ?")) == ["It ", "works."]
    path, headers, body = server.requests[0]
    assert "secret" in " ".join(headers.values()) and body['model'] == online.default and body['stream'] is True
    assert "Be brief." in json.dumps(body) and "Why ?" in json.dumps(body)
    assert provider == "claude" or body['store'] is False
    assert provider != "claude" or body['fallbacks'] == "default"
    online.close()


def test_online_errors(provider, server):
    online = llm.PROVIDERS[provider]("other")
    for mode, error in [("incomplete", "the answer is incomplete"), ("401", "To get access to"),
                        ("404", f"zotero-cli models {provider}")]:
        server.mode = mode
        with pytest.raises(llm.LLMError, match=error):
            list(online.answer("", "Why ?"))
    assert server.requests[0][2]['model'] == "other"


def test_online_missing_key(provider, monkeypatch):
    for name in ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"]:
        monkeypatch.delenv(name)
    with pytest.raises(llm.LLMError, match="To get access to"):
        list(llm.PROVIDERS[provider]().answer("", "Why ?"))


def test_online_models(provider, capsys):
    llm.models(provider)
    assert capsys.readouterr().out.split() == {'claude': ["claude:claude-a"], 'gemini': ["gemini:gemini-a"],
                                               'chatgpt': ["chatgpt:gpt-a", "chatgpt:gpt-b"]}[provider]


def test_ask_online(provider, server, storage, monkeypatch, capsys, caplog):
    llm.ingest()
    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace())
    llm.select(provider)

    def questions(*args, **kw):
        yield "What does a packer do ?"
        server.mode = "401"  # an error does not prevent from asking again
        yield "Again ?"
        server.mode = "complete"
        yield "Again ?"
        yield "exit"
    with mock.patch.object(llm, "std_input", side_effect=questions()):
        llm.ask()
    assert capsys.readouterr().out.count("It works.") == 2 and caplog.text.count("To get access to") == 1
    assert "A packer compresses a program." in json.dumps(server.requests[0][2])
    assert f"will be sent to {llm.PROVIDERS[provider].company}" in caplog.text and "secret" not in caplog.text


def test_select_online(capsys):
    make_model("a.gguf")
    assert llm.selected_model() == "a.gguf"  # online models are never used by default
    for name in ["claude", "chatgpt:gpt-x"]:
        llm.select(name)
        assert llm.selected_model() == name
        llm.models()
        assert f"* {name}" in capsys.readouterr().out
    assert llm._parse("claude") == (llm.Claude, None) and llm._parse("a.gguf") == (None, "a.gguf")
    with pytest.raises(llm.LLMError, match="only needs to be selected"):
        llm.install("claude")
    with pytest.raises(llm.LLMError, match="Online models"):
        llm.select("unknown:x")


def test_command_line(cli):
    r = cli("--help")
    assert r.returncode == 0 and all(command in r.stdout for command in llm.COMMANDS)
    # neither credentials nor a cached library are needed
    (cli.home / ".zotero" / "creds.txt").unlink()
    r = cli("ask")
    assert r.returncode == 1 and "No model installed" in r.stderr and "Traceback" not in r.stderr
    (cli.home / "my.gguf").write_bytes(b"GGUF")
    assert cli("install", "my.gguf").returncode == 0
    assert (cli.home / ".zotero" / "models" / "default").read_text() == "my.gguf"
