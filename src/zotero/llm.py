# -*- coding: UTF-8 -*-
"""Ingest the documents of the Zotero storage in a database and ask questions about them to a language model.

Documents are always indexed locally: llama.cpp computes their embeddings, stored in an SQLite database. Answers are
generated from the excerpts that are the most similar to the question, either by a local model, also run with llama.cpp,
or by an online one (Claude, ChatGPT or Gemini), to which only the question and these excerpts are sent.
The optional dependencies are only imported when needed ; so, this module can be imported without them.
"""
import importlib
import logging
import os
import re
import shutil
import sqlite3
import zipfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from multiprocessing import get_context
from pathlib import Path
from tinyscript.helpers import colored, std_input


__all__ = ["ask", "ingest", "install", "models", "select", "COMMANDS", "LLMError", "MODEL_DEFAULT_NAME", "MODELS",
           "PROVIDERS"]

COMMANDS = ["ask", "ingest", "install", "models", "select"]

# paths are not created at import
DATA_DIR = Path("~/Zotero")
DB_PATH = Path("~/.zotero/llm.db")
FORMER_DB_NAME = "gpt.db"  # up to version 1.8
MODEL_PATH = Path("~/.zotero/models")

CHUNK_OVERLAP = 100
CHUNK_SIZE = 800  # characters ; what exceeds 512 tokens is ignored by the embedding model
MAX_TOKENS = 768
MODEL_N_CTX = 4096
N_CHUNKS = 5  # for local models, limited by their context
ONLINE_MAX_TOKENS = 16000  # this includes the reasoning of the model
ONLINE_N_CHUNKS = 20
# by default, llama.cpp processes batches with all the logical CPUs ; using physical cores only is several times faster
N_THREADS = max(1, (os.cpu_count() or 1) // 2)
SYSTEM_PROMPT = "You answer questions about scientific documents. Use only the excerpts given by the user. If they " \
                "do not contain the answer, say that you do not know. Be concise and mention the documents you rely on."

_HF = "https://huggingface.co"
MODEL_DEFAULT_NAME = "Llama-3.2-3B-Instruct-Q4_K_M.gguf"
EMBEDDING_MODEL = "bge-small-en-v1.5-q8_0.gguf"
EMBEDDING_MODEL_URL = f"{_HF}/CompendiumLabs/bge-small-en-v1.5-gguf/resolve/main/{EMBEDDING_MODEL}"
EMBEDDING_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "  # as specified for this model
MODELS = {
    'Llama-3.2-1B-Instruct-Q4_K_M.gguf':
        f"{_HF}/bartowski/Llama-3.2-1B-Instruct-GGUF/resolve/main/Llama-3.2-1B-Instruct-Q4_K_M.gguf",
    'Llama-3.2-3B-Instruct-Q4_K_M.gguf':
        f"{_HF}/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
    'Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf':
        f"{_HF}/bartowski/Meta-Llama-3.1-8B-Instruct-GGUF/resolve/main/Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf",
    'Mistral-7B-Instruct-v0.3-Q4_K_M.gguf':
        f"{_HF}/bartowski/Mistral-7B-Instruct-v0.3-GGUF/resolve/main/Mistral-7B-Instruct-v0.3-Q4_K_M.gguf",
    'Phi-3.5-mini-instruct-Q4_K_M.gguf':
        f"{_HF}/bartowski/Phi-3.5-mini-instruct-GGUF/resolve/main/Phi-3.5-mini-instruct-Q4_K_M.gguf",
    'qwen2.5-1.5b-instruct-q4_k_m.gguf':
        f"{_HF}/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf",
    'Qwen2.5-7B-Instruct-Q4_K_M.gguf':
        f"{_HF}/bartowski/Qwen2.5-7B-Instruct-GGUF/resolve/main/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
}

_logger = logging.getLogger("zotero-cli")


class LLMError(Exception):
    """ Error to be reported to the user without a traceback. """


def _require(module, extra="llm"):
    """ Import an optional dependency. """
    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise LLMError(f"Missing dependency ({e}) ; install it with: pip install zotero-cli-tool[{extra}]")


def _progress(factory=None):
    """ Get the class for displaying progress, following tqdm's interface: context manager with .update(n). """
    return factory or _require("tqdm").tqdm


# --- text extraction ---

def _html(content):
    soup = _require("bs4").BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return soup.get_text(" ")


def _extract_html(path):
    return _html(path.read_bytes())


def _extract_pdf(path):
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    return _require("pdfminer.high_level").extract_text(str(path))


def _extract_text(path):
    return path.read_text(encoding="utf-8", errors="replace")


def _extract_zip(path):
    """ Extract text from documents that are ZIP archives, that is, EPUB, OpenDocument and Office Open XML. """
    from xml.etree import ElementTree
    pattern = {'.docx': r"word/document\.xml$", '.odt': r"content\.xml$", '.pptx': r"ppt/slides/slide\d+\.xml$",
               '.epub': r".*\.x?html?$"}[path.suffix.lower()]
    # natural sort, for having e.g. slide2 before slide10
    natural = lambda name: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name)]
    parts = []
    with zipfile.ZipFile(path) as z:
        for name in sorted((n for n in z.namelist() if re.match(pattern, n)), key=natural):
            if path.suffix.lower() == ".epub":
                parts.append(_html(z.read(name)))
                continue
            for element in ElementTree.fromstring(z.read(name)).iter():
                if element.tag.split("}")[-1] in ["h", "p"]:
                    parts.append("".join(element.itertext()))
    return "\n".join(parts)


EXTRACTORS = {
    '.csv': _extract_text, '.docx': _extract_zip, '.epub': _extract_zip, '.htm': _extract_html,
    '.html': _extract_html, '.md': _extract_text, '.odt': _extract_zip, '.pdf': _extract_pdf, '.pptx': _extract_zip,
    '.txt': _extract_text,
}


def _split(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    """ Split text into overlapping chunks, preferably at the end of a sentence, otherwise between words. """
    text, chunks, start = " ".join(text.split()), [], 0
    while start < len(text):
        end = start + size
        if end < len(text):
            for separator in [". ", " "]:
                if (i := text.rfind(separator, start + size // 2, end)) >= 0:
                    end = i + 1
                    break
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        # begin the overlap on a word boundary ; NB: the next start is always further than the current one
        start = end - overlap
        if 0 <= (i := text.find(" ", start, end)):
            start = i + 1
    return chunks


def _load(path):
    """ Get the chunks of a document ; this runs in a worker process, hence it returns errors instead of raising. """
    try:
        path = Path(path)
        # lone surrogates, that some PDF's yield, cannot be stored
        text = EXTRACTORS[path.suffix.lower()](path).encode("utf-8", "ignore").decode("utf-8")
        return _split(text), None
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"


# --- database ---

class Embedder:
    """ Compute normalized embeddings with a small dedicated model, downloaded the first time that it is used. """
    def __init__(self, logger, progress=None):
        path = MODEL_PATH.expanduser() / "embedding" / EMBEDDING_MODEL
        llama_cpp = _require("llama_cpp")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            logger.info(f"Downloading embedding model '{EMBEDDING_MODEL}'...")
            _download(EMBEDDING_MODEL_URL, path, progress)
        self._llm = llama_cpp.Llama(model_path=str(path), embedding=True, n_ctx=512, n_batch=512, verbose=False,
                                    n_threads=N_THREADS, n_threads_batch=N_THREADS)
    
    def __call__(self, texts):
        np = _require("numpy")
        vectors = np.array([self._llm.embed(t, truncate=True) for t in texts], dtype=np.float32)
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)


class Database:
    """ Database of document chunks with their embeddings. A document is always stored completely or not at all. """
    def __init__(self):
        path = DB_PATH.expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() and (former := path.with_name(FORMER_DB_NAME)).is_file():
            former.rename(path)
        self._db = sqlite3.connect(str(path))
        with self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS documents (source TEXT PRIMARY KEY, mtime INTEGER)")
            self._db.execute("CREATE TABLE IF NOT EXISTS chunks (source TEXT, text TEXT, embedding BLOB)")
            self._db.execute("CREATE INDEX IF NOT EXISTS chunks_source ON chunks (source)")
    
    def __enter__(self):
        return self
    
    def __exit__(self, *args):
        self._db.close()
    
    def __len__(self):
        return self._db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    
    def documents(self):
        """ Get the modification time of each ingested document. """
        return dict(self._db.execute("SELECT source, mtime FROM documents"))
    
    def remove(self, source):
        with self._db:
            self._remove(source)
    
    def _remove(self, source):
        for table in ["documents", "chunks"]:
            self._db.execute(f"DELETE FROM {table} WHERE source = ?", (source, ))
    
    def store(self, source, mtime, texts, embeddings):
        """ Store a document, replacing its previous version. """
        with self._db:
            self._remove(source)
            self._db.execute("INSERT INTO documents VALUES (?, ?)", (source, mtime))
            self._db.executemany("INSERT INTO chunks VALUES (?, ?, ?)",
                                 [(source, t, e.tobytes()) for t, e in zip(texts, embeddings)])
    
    def search(self, embedding, n):
        """ Get the (source, text) of the N chunks that are the most similar to the given embedding. """
        np = _require("numpy")
        ids, blobs = zip(*self._db.execute("SELECT rowid, embedding FROM chunks"))
        scores = np.frombuffer(b"".join(blobs), dtype=np.float32).reshape(len(ids), -1) @ embedding
        return [self._db.execute("SELECT source, text FROM chunks WHERE rowid = ?", (ids[i], )).fetchone()
                for i in np.argsort(-scores)[:n]]


def ingest(data_dir=None, logger=None, progress=None, **kw):
    """ Synchronize the database with the documents of the Zotero storage. """
    logger = logger or _logger
    storage = Path(data_dir or DATA_DIR).expanduser() / "storage"
    if not storage.is_dir():
        raise LLMError(f"Zotero storage '{storage}' does not exist ; set Zotero's data directory with --data-dir")
    files = {p.relative_to(storage).as_posix(): p for p in sorted(storage.rglob("*"))
             if p.suffix.lower() in EXTRACTORS and not p.name.startswith(".") and p.is_file()}
    if len(files) == 0:
        raise LLMError(f"No supported document found in '{storage}'")
    _require("pdfminer")
    with Database() as db:
        known, mtimes = db.documents(), {source: int(path.stat().st_mtime) for source, path in files.items()}
        for source in set(known) - set(files):
            db.remove(source)
        todo = [source for source in files if known.get(source) != mtimes[source]]
        logger.info(f"{len(todo)} document(s) to ingest, {len(files) - len(todo)} already up to date")
        if len(todo) == 0:
            return
        embed, n_failed, n_empty = Embedder(logger, progress), 0, 0
        # NB: llama.cpp uses threads, with which forking is not safe
        with ProcessPoolExecutor(min(len(todo), N_THREADS, 4), mp_context=get_context("spawn")) as pool, \
             _progress(progress)(total=len(todo)) as bar:
            try:
                for source, (chunks, error) in zip(todo, pool.map(_load, [str(files[s]) for s in todo])):
                    if error:  # not stored ; so, this will be tried again the next time
                        n_failed += 1
                        db.remove(source)
                        logger.warning(f"Could not read '{source}' ({error})")
                    else:
                        if len(chunks) == 0:
                            n_empty += 1
                            logger.warning(f"No text in '{source}' (scanned document ?)")
                        db.store(source, mtimes[source], chunks, embed(chunks) if len(chunks) > 0 else [])
                    bar.update(1)
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
    logger.info(f"Ingested {len(todo) - n_failed - n_empty} document(s) ({n_failed} unreadable, "
                f"{n_empty} without text)")


# --- models ---

def installed_models():
    """ List the names of the installed models. """
    return sorted(p.name for p in MODEL_PATH.expanduser().glob("*.gguf"))


def selected_model():
    """ Get the name of the selected model, or None. An online model is never used without having been selected. """
    models, default = installed_models(), MODEL_PATH.expanduser() / "default"
    name = default.read_text().strip() if default.is_file() else ""
    # the selected model can be missing, e.g. if it was a model in the former .bin format
    return name if name in models or _parse(name)[0] else MODEL_DEFAULT_NAME if MODEL_DEFAULT_NAME in models else \
           models[0] if len(models) > 0 else None


def _check_model(path):
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF":
            raise LLMError(f"'{path}' is not a model in the GGUF format")


def _download(url, destination, progress=None):
    """ Download a file, only creating the destination once it is complete and checked. """
    requests = _require("requests")
    partial = destination.with_name(destination.name + ".part")
    try:
        with requests.get(url, stream=True, timeout=30) as response:
            response.raise_for_status()
            size = int(response.headers.get("content-length") or 0)
            with partial.open("wb") as f, \
                 _progress(progress)(total=size or None, unit="B", unit_scale=True) as bar:
                for data in response.iter_content(chunk_size=1 << 20):
                    f.write(data)
                    bar.update(len(data))
        if size and partial.stat().st_size != size:
            raise LLMError(f"Incomplete download of {url}")
        _check_model(partial)
        partial.replace(destination)
    except requests.exceptions.RequestException as e:
        raise LLMError(f"Could not download {url} ({e})")
    finally:
        partial.unlink(missing_ok=True)


def install(name=MODEL_DEFAULT_NAME, download=False, logger=None, progress=None, **kw):
    """ Install and select a model, either copied from a local GGUF file or downloaded. """
    logger, source = logger or _logger, Path(name).expanduser()
    destination = MODEL_PATH.expanduser() / source.name
    if destination.exists():
        logger.warning(f"Model '{source.name}' is already installed")
    elif source.is_file():
        if source.suffix != ".gguf":
            raise LLMError(f"'{source}' is not a .gguf file")
        _check_model(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".part")
        try:
            shutil.copyfile(source, partial)
            partial.replace(destination)
        finally:
            partial.unlink(missing_ok=True)
    elif name not in MODELS:
        if _parse(name)[0]:
            raise LLMError(f"'{name}' is an online model ; it only needs to be selected: zotero-cli select {name}")
        raise LLMError(f"'{name}' is neither an existing file nor one of the downloadable models:\n- " +
                       "\n- ".join(MODELS))
    elif not download:
        raise LLMError(f"Model '{name}' is not available locally ; use --download to get it from {MODELS[name]}")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        logger.info(f"Downloading model '{name}'...")
        _download(MODELS[name], destination, progress)
    select(source.name, logger)


def select(name, logger=None, **kw):
    """ Select the model to be used for answering questions, either installed or online. """
    logger, provider = logger or _logger, _check_name(name)
    folder = MODEL_PATH.expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "default").write_text(name)
    logger.info(f"Selected model '{name}'")
    if provider:
        logger.warning(provider.notice())


def models(provider=None, logger=None, **kw):
    """ List the available models: the local ones and the online providers, or the models of the given provider. """
    if provider:
        online = PROVIDERS[provider]()
        try:
            for name in online.models():
                print(f"{provider}:{name}")
        finally:
            online.close()
        return
    selected, installed = selected_model(), installed_models()
    mark = lambda name: "* " if name == selected else "  "
    print("Installed models:")
    for name in installed:
        print(f"{mark(name)}{name}")
    print("Downloadable models:")
    for name in MODELS:
        if name not in installed:
            print(f"  {name}")
    print("Online models:")
    for name, cls in PROVIDERS.items():
        print(f"{mark(name)}{name} ({cls.default} by {cls.company})")
    if selected not in [None, *installed, *PROVIDERS]:
        print(f"{mark(selected)}{selected}")


# --- backends ---

class LocalModel:
    """ Model in the GGUF format, run with llama.cpp. """
    n_chunks = N_CHUNKS

    def __init__(self, name):
        self._llm = _require("llama_cpp").Llama(model_path=str(MODEL_PATH.expanduser() / name), n_ctx=MODEL_N_CTX,
                                                n_threads=N_THREADS, n_threads_batch=N_THREADS, verbose=False)

    def answer(self, system, prompt):
        for part in self._llm.create_chat_completion([
            {'role': "system", 'content': system}, {'role': "user", 'content': prompt},
        ], stream=True, temperature=.2, max_tokens=MAX_TOKENS):
            yield part['choices'][0]['delta'].get('content') or ""

    def close(self):
        self._llm.close()


class OnlineModel:
    """ Base class of the online providers, relying on their official Python libraries.

    A provider defines how to create its client, to yield the parts of an answer and to list its models. API keys are
    read by these libraries from the environment ; they are neither stored nor logged here.
    """
    n_chunks = ONLINE_N_CHUNKS

    def __init__(self, model=None):
        self.model = model or self.default
        module = _require(self.module, self.extra)
        with self._errors():
            self._client = self._connect(module)

    @classmethod
    def notice(cls):
        return f"Your questions and the related excerpts of your documents will be sent to {cls.company}"

    @contextmanager
    def _errors(self):
        """ Convert the errors of the provider's library, whose classes have no common ancestor. """
        try:
            yield
        except LLMError:
            raise
        except Exception as e:
            _logger.debug(f"{self.company} API error", exc_info=True)
            status, message = getattr(e, "status_code", None) or getattr(e, "code", None), str(e)
            if status in [401, 403] or \
               status is None and re.search(r"api.?key|authentication|credentials", message, re.I):
                message += f"\nTo get access to {self.company}'s API: {self.access}"
            elif status == 404:
                message += f"\nTo list the available models: zotero-cli models {self.extra}"
            elif status == 429:
                message += f"\nCheck the usage limits and the credits of your {self.company} account"
            raise LLMError(f"{self.company}: {message or type(e).__name__}") from e

    def answer(self, system, prompt):
        with self._errors():
            yield from self._stream(system, prompt)

    def models(self):
        """ List the identifiers of the text models. """
        with self._errors():
            names = [self._model_id(m) for m in self._client.models.list()]
        return sorted(n for n in names if n.startswith(self.prefix))

    def _model_id(self, model):
        return model.id

    def _incomplete(self, reason):
        return LLMError(f"{self.company}: the answer is incomplete ({reason})")

    def close(self):
        self._client.close()


class Claude(OnlineModel):
    company, module, extra, prefix, default = "Anthropic", "anthropic", "claude", "claude-", "claude-opus-5-6"
    access = "sign in with 'ant auth login' or set ANTHROPIC_API_KEY " \
             "(https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)"

    def _connect(self, anthropic):
        return anthropic.Anthropic()

    def _stream(self, system, prompt):
        # some questions, e.g. about malware, can be declined by mistake ; with "fallbacks", another model then answers
        with self._client.beta.messages.stream(model=self.model, max_tokens=ONLINE_MAX_TOKENS, system=system,
                                               messages=[{'role': "user", 'content': prompt}], fallbacks="default",
                                               betas=["server-side-fallback-2026-07-01"]) as stream:
            yield from stream.text_stream
            reason = stream.get_final_message().stop_reason
        if reason != "end_turn":
            raise self._incomplete(reason)


class ChatGPT(OnlineModel):
    company, module, extra, prefix, default = "OpenAI", "openai", "chatgpt", "gpt-", "gpt-6.2-sol"
    access = "set OPENAI_API_KEY (https://platform.openai.com/api-keys)"

    def _connect(self, openai):
        return openai.OpenAI()

    def _stream(self, system, prompt):
        with self._client.responses.create(model=self.model, instructions=system, input=prompt, stream=True,
                                           max_output_tokens=ONLINE_MAX_TOKENS, store=False) as stream:
            for event in stream:
                if event.type in ["response.output_text.delta", "response.refusal.delta"]:
                    yield event.delta
                elif event.type == "response.incomplete":
                    raise self._incomplete(getattr(event.response.incomplete_details, "reason", None) or "unknown")
                elif event.type == "response.failed":
                    raise self._incomplete(getattr(event.response.error, "message", None) or "unknown")
                elif event.type == "error":
                    raise self._incomplete(event.message)


class Gemini(OnlineModel):
    company, module, extra, prefix, default = "Google", "google.genai", "gemini", "gemini-", "gemini-3.8-flash"
    access = "set GEMINI_API_KEY (https://aistudio.google.com/docs/api-key)"

    def _connect(self, genai):
        return genai.Client()

    def _stream(self, system, prompt):
        with self._client.interactions.create(model=self.model, system_instruction=system, input=prompt, stream=True,
                                              generation_config={'max_output_tokens': ONLINE_MAX_TOKENS},
                                              store=False) as stream:
            for event in stream:
                if event.event_type == "step.delta" and event.delta.type == "text":
                    yield event.delta.text
                elif event.event_type == "interaction.completed" and event.interaction.status != "completed":
                    raise self._incomplete(event.interaction.status)
                elif event.event_type == "error":
                    raise self._incomplete(getattr(event.error, "message", None) or "unknown")

    def _model_id(self, model):
        return model.name.split("/")[-1]


PROVIDERS = {'claude': Claude, 'chatgpt': ChatGPT, 'gemini': Gemini}


def _parse(name):
    """ Get the provider's class and the model from the name of an online model, that is, either a provider alone (for
         its default model) or [provider]:[model] ; otherwise, get (None, name). """
    provider, _, model = name.partition(":")
    return (PROVIDERS[provider], model or None) if provider in PROVIDERS else (None, name)


def _check_name(name):
    """ Check that a model can be used and get its provider's class, or None for a local model. """
    provider, _ = _parse(name)
    if provider is None and name not in installed_models():
        raise LLMError(f"Model '{name}' is not installed ; installed models: {', '.join(installed_models()) or 'none'}"
                       f"\nOnline models: {', '.join(PROVIDERS)} or [provider]:[model], e.g. claude:{Claude.default}")
    return provider


# --- questions ---

class Assistant:
    """ Answer questions about the ingested documents with a language model, either installed or online. """
    def __init__(self, name=None, logger=None, progress=None):
        logger, self.name = logger or _logger, name or selected_model()
        if self.name is None:
            raise LLMError("No model installed ; use: zotero-cli install --download\n"
                           f"Or select an online model ({', '.join(PROVIDERS)}), e.g.: zotero-cli select claude")
        provider = _check_name(self.name)
        _require("llama_cpp")  # also needed with online models, for searching in the documents
        with Database() as db:
            if len(db) == 0:
                raise LLMError("No document ingested yet ; use: zotero-cli ingest")
        self._embed = Embedder(logger, progress)
        if provider:
            self._model = provider(_parse(self.name)[1])
            logger.warning(f"{provider.notice()} (model: {self._model.model})")
        else:
            logger.info(f"Loading model '{self.name}'...")
            self._model = LocalModel(self.name)
    
    def ask(self, question):
        """ Get the (source, text) excerpts related to a question and a generator of the parts of the answer. """
        # NB: SQLite connections cannot be shared between threads ; so, open one per question
        with Database() as db:
            excerpts = db.search(self._embed([EMBEDDING_QUERY_PREFIX + question])[0], self._model.n_chunks) \
                       if len(db) > 0 else []
        context = "\n\n".join(f"[{source.split('/')[-1]}]\n{text}" for source, text in excerpts)
        return excerpts, self._model.answer(SYSTEM_PROMPT, f"Excerpts:\n\n{context}\n\nQuestion: {question}")
    
    def close(self):
        self._model.close()


def ask(name=None, show_content=False, show_source=False, mute_stream=False, logger=None, **kw):
    """ Open a prompt for asking questions about the ingested documents. """
    logger = logger or _logger
    assistant = Assistant(name, logger)
    try:
        while True:
            question = std_input("\nEnter a query (or \"exit\"): ", style=["bold", "cyan"])
            if question in ["exit", "x"]:
                break
            if question == "":
                continue
            excerpts, answer = assistant.ask(question)
            try:
                if mute_stream:
                    print("".join(answer))
                else:
                    for part in answer:
                        print(part, end="", flush=True)
                    print("")
            except LLMError as e:  # e.g. network error ; this does not prevent from asking again
                print("")
                logger.error(e)
                continue
            if show_source or show_content:
                print(colored("\nSource documents:", style=["bold", "cyan"]))
                for source in dict.fromkeys(source for source, _ in excerpts):
                    print(f"- {source}")
                    for text in [t for s, t in excerpts if s == source and show_content]:
                        print(f"    {text}\n")
    except (EOFError, KeyboardInterrupt):
        print("")
    finally:
        assistant.close()
