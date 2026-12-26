# Local GPT

This feature answers questions about the documents of your Zotero library. Everything runs locally:

1. `ingest` extracts the text of your documents, splits it into chunks and stores them with their embeddings in an SQLite database, `~/.zotero/gpt.db`.
2. `ask` searches for the chunks that are the most similar to your question and gives them to a language model for writing an answer.

Both the embedding model and the language model are run with [llama.cpp](https://github.com/abetlen/llama-cpp-python).

The network is only used for downloading models: the language model (when using `install --download`) and the embedding model (`bge-small-en-v1.5`, 37MB, the first time that documents are ingested). The embedding model is made for English ; the search works less well with other languages.

These commands need neither the Zotero credentials nor the cached library.

## Installation

```sh
$ pip install zotero-cli-tool[gpt]
```

`llama-cpp-python` is compiled during the installation, which requires a C++ compiler and takes some minutes. Its author also provides [prebuilt wheels](https://github.com/abetlen/llama-cpp-python#installation), e.g. for running on the CPU:

```sh
$ pip install zotero-cli-tool[gpt] --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
```

## Models

Any instruction-tuned model in the GGUF format can be used. The following ones can be downloaded by name:

Name | Size
-----|-----
`Llama-3.2-1B-Instruct-Q4_K_M.gguf` | 0.8GB
`qwen2.5-1.5b-instruct-q4_k_m.gguf` | 1.1GB
`Llama-3.2-3B-Instruct-Q4_K_M.gguf` (default) | 2.0GB
`Phi-3.5-mini-instruct-Q4_K_M.gguf` | 2.4GB
`Mistral-7B-Instruct-v0.3-Q4_K_M.gguf` | 4.4GB
`Qwen2.5-7B-Instruct-Q4_K_M.gguf` | 4.7GB
`Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf` | 4.9GB

```sh
$ zotero-cli install --download
$ zotero-cli install --download Qwen2.5-7B-Instruct-Q4_K_M.gguf
$ zotero-cli install path/to/model.gguf
```

Models are stored in `~/.zotero/models`. The last installed model gets selected for the `ask` command. Use `select` for choosing another one:

```sh
$ zotero-cli select Llama-3.2-3B-Instruct-Q4_K_M.gguf
```

!!! note "Models in the former `.bin` format"

    The `ggml-*.bin` models, supported by Zotero CLI up to version 1.7, do not work anymore and can be removed from `~/.zotero/models`. The former database, `~/.zotero/db`, is not used anymore either.

## Ingest documents

```sh
$ zotero-cli ingest
$ zotero-cli ingest --data-dir /path/to/Zotero
```

Documents are read from the `storage` folder of Zotero's data directory (by default: `~/Zotero`). The supported formats are: `csv`, `docx`, `epub`, `html`, `md`, `odt`, `pdf`, `pptx` and `txt`. Scanned documents have no text and are therefore skipped.

The database is kept in sync with the data directory: running the command again only processes new and modified documents, and removes deleted ones.

!!! note "Duration"

    The first ingestion is slow: count some seconds per document, that is, about an hour or more for several hundred articles. It can be interrupted with Ctrl+C at any time ; running the command again resumes where it stopped.

## Ask questions

```sh
$ zotero-cli ask
$ zotero-cli ask --show-source
$ zotero-cli ask --show-content Qwen2.5-7B-Instruct-Q4_K_M.gguf
```

- `-s` / `--show-source` lists the documents that the answer is based on.
- `-c` / `--show-content` also shows the excerpts.
- `-m` / `--mute-stream` shows the answer only once it is complete.

Enter `exit` for quitting. Each question is independent from the previous ones.

!!! warning "Check the answers"

    Language models can make mistakes, especially small ones. Use `--show-content` for checking an answer against the excerpts.
