# -*- coding: UTF-8 -*-
"""Local GPT: ingest the documents of the Zotero storage in a database and ask questions about them.

Everything runs locally: llama.cpp computes the embeddings of the documents, stored in an SQLite database, and generates
the answers from the excerpts that are the most similar to the question.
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
from multiprocessing import get_context
from pathlib import Path
from tinyscript.helpers import colored, std_input


__all__ = ["ask", "ingest", "install", "select", "COMMANDS", "GPTError", "MODEL_DEFAULT_NAME", "MODELS"]

COMMANDS = ["ask", "ingest", "install", "select"]

# paths are not created at import
DATA_DIR = Path("~/Zotero")
DB_PATH = Path("~/.zotero/gpt.db")
MODEL_PATH = Path("~/.zotero/models")

CHUNK_OVERLAP = 100
CHUNK_SIZE = 800  # characters ; what exceeds 512 tokens is ignored by the embedding model
MAX_TOKENS = 768
MODEL_N_CTX = 4096
N_CHUNKS = 5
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


class GPTError(Exception):
    """ Error to be reported to the user without a traceback. """


def _require(module):
    """ Import an optional dependency. """
    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise GPTError(f"Missing dependency ({e}) ; install the GPT feature with: pip install zotero-cli-tool[gpt]")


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
    def __init__(self, logger):
        path = MODEL_PATH.expanduser() / "embedding" / EMBEDDING_MODEL
        llama_cpp = _require("llama_cpp")
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            logger.info(f"Downloading embedding model '{EMBEDDING_MODEL}'...")
            _download(EMBEDDING_MODEL_URL, path)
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


def ingest(data_dir=None, logger=None, **kw):
    """ Synchronize the database with the documents of the Zotero storage. """
    logger, tqdm = logger or _logger, _require("tqdm").tqdm
    storage = Path(data_dir or DATA_DIR).expanduser() / "storage"
    if not storage.is_dir():
        raise GPTError(f"Zotero storage '{storage}' does not exist ; set Zotero's data directory with --data-dir")
    files = {p.relative_to(storage).as_posix(): p for p in sorted(storage.rglob("*"))
             if p.suffix.lower() in EXTRACTORS and not p.name.startswith(".") and p.is_file()}
    if len(files) == 0:
        raise GPTError(f"No supported document found in '{storage}'")
    _require("pdfminer")
    with Database() as db:
        known, mtimes = db.documents(), {source: int(path.stat().st_mtime) for source, path in files.items()}
        for source in set(known) - set(files):
            db.remove(source)
        todo = [source for source in files if known.get(source) != mtimes[source]]
        logger.info(f"{len(todo)} document(s) to ingest, {len(files) - len(todo)} already up to date")
        if len(todo) == 0:
            return
        embed, n_failed, n_empty = Embedder(logger), 0, 0
        # NB: llama.cpp uses threads, with which forking is not safe
        with ProcessPoolExecutor(min(len(todo), N_THREADS, 4), mp_context=get_context("spawn")) as pool, \
             tqdm(total=len(todo)) as progress:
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
                    progress.update()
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
    """ Get the name of the selected model, or None. """
    models, default = installed_models(), MODEL_PATH.expanduser() / "default"
    name = default.read_text().strip() if default.is_file() else ""
    # the selected model can be missing, e.g. if it was a model in the former .bin format
    return name if name in models else MODEL_DEFAULT_NAME if MODEL_DEFAULT_NAME in models else \
           models[0] if len(models) > 0 else None


def _check_model(path):
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF":
            raise GPTError(f"'{path}' is not a model in the GGUF format")


def _download(url, destination):
    """ Download a file, only creating the destination once it is complete and checked. """
    requests, tqdm = _require("requests"), _require("tqdm").tqdm
    partial = destination.with_name(destination.name + ".part")
    try:
        with requests.get(url, stream=True, timeout=30) as response:
            response.raise_for_status()
            size = int(response.headers.get("content-length") or 0)
            with partial.open("wb") as f, tqdm(total=size or None, unit="B", unit_scale=True) as progress:
                for data in response.iter_content(chunk_size=1 << 20):
                    f.write(data)
                    progress.update(len(data))
        if size and partial.stat().st_size != size:
            raise GPTError(f"Incomplete download of {url}")
        _check_model(partial)
        partial.replace(destination)
    except requests.exceptions.RequestException as e:
        raise GPTError(f"Could not download {url} ({e})")
    finally:
        partial.unlink(missing_ok=True)


def install(name=MODEL_DEFAULT_NAME, download=False, logger=None, **kw):
    """ Install and select a model, either copied from a local GGUF file or downloaded. """
    logger, source = logger or _logger, Path(name).expanduser()
    destination = MODEL_PATH.expanduser() / source.name
    if destination.exists():
        logger.warning(f"Model '{source.name}' is already installed")
    elif source.is_file():
        if source.suffix != ".gguf":
            raise GPTError(f"'{source}' is not a .gguf file")
        _check_model(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".part")
        try:
            shutil.copyfile(source, partial)
            partial.replace(destination)
        finally:
            partial.unlink(missing_ok=True)
    elif name not in MODELS:
        raise GPTError(f"'{name}' is neither an existing file nor one of the downloadable models:\n- " +
                       "\n- ".join(MODELS))
    elif not download:
        raise GPTError(f"Model '{name}' is not available locally ; use --download to get it from {MODELS[name]}")
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        logger.info(f"Downloading model '{name}'...")
        _download(MODELS[name], destination)
    select(source.name, logger)


def select(name, logger=None, **kw):
    """ Select the installed model to be used for answering questions. """
    if name not in installed_models():
        raise GPTError(f"Model '{name}' is not installed ; installed models: {', '.join(installed_models()) or 'none'}")
    (MODEL_PATH.expanduser() / "default").write_text(name)
    (logger or _logger).info(f"Selected model '{name}'")


# --- questions ---

def _answer(llm, excerpts, question, stream=True):
    """ Print the answer to a single question, based on the given excerpts. """
    context = "\n\n".join(f"[{source.split('/')[-1]}]\n{text}" for source, text in excerpts)
    answer = ""
    for part in llm.create_chat_completion([
        {'role': "system", 'content': SYSTEM_PROMPT},
        {'role': "user", 'content': f"Excerpts:\n\n{context}\n\nQuestion: {question}"},
    ], stream=True, temperature=.2, max_tokens=MAX_TOKENS):
        token = part['choices'][0]['delta'].get('content') or ""
        answer += token
        if stream:
            print(token, end="", flush=True)
    print("" if stream else answer)


def ask(name=None, show_content=False, show_source=False, mute_stream=False, logger=None, **kw):
    """ Open a prompt for asking questions about the ingested documents. """
    name = name or selected_model()
    if name is None:
        raise GPTError("No model installed ; use: zotero-cli install --download")
    if name not in installed_models():
        raise GPTError(f"Model '{name}' is not installed ; installed models: {', '.join(installed_models()) or 'none'}")
    llama_cpp, logger = _require("llama_cpp"), logger or _logger
    with Database() as db:
        if len(db) == 0:
            raise GPTError("No document ingested yet ; use: zotero-cli ingest")
        embed = Embedder(logger)
        logger.info(f"Loading model '{name}'...")
        llm = llama_cpp.Llama(model_path=str(MODEL_PATH.expanduser() / name), n_ctx=MODEL_N_CTX, verbose=False,
                              n_threads=N_THREADS, n_threads_batch=N_THREADS)
        try:
            while True:
                question = std_input("\nEnter a query (or \"exit\"): ", style=["bold", "cyan"])
                if question in ["exit", "x"]:
                    break
                if question == "":
                    continue
                excerpts = db.search(embed([EMBEDDING_QUERY_PREFIX + question])[0], N_CHUNKS)
                _answer(llm, excerpts, question, not mute_stream)
                if show_source or show_content:
                    print(colored("\nSource documents:", style=["bold", "cyan"]))
                    for source in dict.fromkeys(source for source, _ in excerpts):
                        print(f"- {source}")
                        for text in [t for s, t in excerpts if s == source and show_content]:
                            print(f"    {text}\n")
        except (EOFError, KeyboardInterrupt):
            print("")
        finally:
            llm.close()
