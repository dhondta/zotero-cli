# Ask your documents

This feature answers questions about the documents of your Zotero library with a language model, either running on your computer or online (Claude, ChatGPT or Gemini):

1. `ingest` extracts the text of your documents, splits it into chunks and stores them with their embeddings in an SQLite database, `~/.zotero/llm.db`.
2. `ask` searches for the chunks that are the most similar to your question and gives them to a language model for writing an answer.

Documents are always indexed on your computer, with an embedding model run by [llama.cpp](https://github.com/abetlen/llama-cpp-python) (`bge-small-en-v1.5`, 37MB, downloaded the first time that documents are ingested). The embedding model is made for English ; the search works less well with other languages.

!!! warning "What gets sent to online providers"

    With a local model, nothing leaves your computer. With an online one, your question and the 20 most similar excerpts of your documents (up to 800 characters each) are sent to its provider, and the use of its API is billed to your account. An online model is never used unless you select it or name it in the command, and a message tells to whom data is sent.

These commands need neither the Zotero credentials nor the cached library.

## Installation

```sh
$ pip install zotero-cli-tool[llm]      # local models only
$ pip install zotero-cli-tool[claude]   # local models and Claude
$ pip install zotero-cli-tool[chatgpt]  # local models and ChatGPT
$ pip install zotero-cli-tool[gemini]   # local models and Gemini
```

Extras can be combined, e.g. `zotero-cli-tool[claude,gemini,tui]`.

`llama-cpp-python` is compiled during the installation, which requires a C++ compiler and takes some minutes. Its author also provides [prebuilt wheels](https://github.com/abetlen/llama-cpp-python#installation), e.g. for running on the CPU:

```sh
$ pip install zotero-cli-tool[llm] --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
```

## Choose a model

`models` lists the installed, downloadable and online models. `select` sets the one used by the `ask` command.

### Local models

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

Models are stored in `~/.zotero/models`. The last installed model gets selected. Use `select` for choosing another one:

```sh
$ zotero-cli select Llama-3.2-3B-Instruct-Q4_K_M.gguf
```

!!! note "Models in the former `.bin` format"

    The `ggml-*.bin` models, supported by Zotero CLI up to version 1.7, do not work anymore and can be removed from `~/.zotero/models`. The former database, `~/.zotero/db`, is not used anymore either. The database of version 1.8, `gpt.db`, gets renamed to `llm.db`.

### Online models

Name | Provider | Default model | Access to the API
-----|----------|---------------|------------------
`claude` | Anthropic | `claude-opus-5-6` | [`ant auth login`](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart) or `ANTHROPIC_API_KEY`
`chatgpt` | OpenAI | `gpt-6.2-sol` | `OPENAI_API_KEY`
`gemini` | Google | `gemini-3.8-flash` | `GEMINI_API_KEY`

API keys are read from the environment ; Zotero CLI does not store them. Subscriptions to the Claude, ChatGPT or Gemini applications are distinct from the access to their API.

```sh
$ export OPENAI_API_KEY=...
$ zotero-cli select chatgpt
$ zotero-cli ask
```

Any other text model of a provider can be used with `[provider]:[model]`:

```sh
$ zotero-cli models claude
$ zotero-cli select claude:claude-sonnet-5-6
$ zotero-cli ask gemini:gemini-3.5-flash-lite
```

!!! note "Declined questions with Claude"

    Claude can decline a question by mistake, e.g. about malware. Another Claude model, chosen by Anthropic, then answers it.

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
$ zotero-cli ask --show-content claude
```

- `-s` / `--show-source` lists the documents that the answer is based on.
- `-c` / `--show-content` also shows the excerpts.
- `-m` / `--mute-stream` shows the answer only once it is complete.

Enter `exit` for quitting. Each question is independent from the previous ones.

!!! warning "Check the answers"

    Language models can make mistakes, especially small ones. Use `--show-content` for checking an answer against the excerpts.
