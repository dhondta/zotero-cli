# Zotero CLI

## Introduction

This Tinyscript tool aims to manipulate Zotero references, relying on [`pyzotero`](https://github.com/urschrei/pyzotero), applying simple filtering if needed, in order to:

- Count items
- List field values (e.g. for spotting bad values)
- Show items in the terminal, given a set of fields
- Export items to an Excel file, given a set of fields
- Mark items as read/unread
- Get the most relevant items (based on a PageRank-like algorithm)
- Do all of this from a [text user interface](tui.md)
- [Ask questions to your documents](llm.md) with a local model, Claude, ChatGPT or Gemini

Quick example:

``` sh
$ zotero-cli list itemType

    Type             
    ----             
    computer program 
    conference paper 
    document         
    journal article  
    manuscript       
    thesis           
    webpage 

```

## System Requirements

- **Platform**: Linux
- **Python**: 3.10 or later

## Installation

This tool is available on [PyPi](https://pypi.python.org/pypi/zotero-cli-tool/) (DO NOT confuse with this [package](https://pypi.python.org/pypi/zotero-cli/) which is another related tool) and can be simply installed using Pip via `pip install zotero-cli-tool`.

