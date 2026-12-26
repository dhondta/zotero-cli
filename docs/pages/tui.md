# Text user interface

The text user interface gives access to all the features of Zotero CLI from a single screen in your terminal.

![Library](img/tui.svg)

## Installation

```sh
$ pip install zotero-cli-tool[tui]
```

For also asking questions about your documents, see [Ask your documents](llm.md).

## Start

```sh
$ zotero-cli tui
$ zotero-cli tui year title rank -s ">rank" -f "collections:biblio"
$ zotero-cli tui --data-dir /path/to/Zotero
```

Fields, filters, limit, query and sorting are the same as for the `show` command. The displayed fields and the sorting are saved in `~/.zotero/tui.json` and used again the next time. The first time, your Zotero credentials are asked and the library gets downloaded.

`--data-dir` is Zotero's data directory (by default: `~/Zotero`), used for opening attachments and ingesting documents.

## Library

The sidebar holds the collections and the predefined queries, the table the matching items, and the right panel the details of the current one with its links: URL, DOI, attachments and related items.

Key | Action
----|-------
`/` | Edit the filters, in the same format as for the command line, e.g. `detect year:>=2018 "date:<Sep 2020"` ; `Enter` applies them
`Enter` | Open the first link of the item
`Space` | Select or unselect the item ; actions then apply to the selected items
`Ctrl+A` | Select all the displayed items, or none
`r` / `i` / `g` | Toggle the markers `read`, `irrelevant` and `ignore`
`h` | Show or hide the items marked as irrelevant or ignored
`f` | Choose the displayed fields
`s` / `o` | Sort by the next field / reverse the order (or click on a header)
`e` | Export the displayed items
`p` | Chart of the software per year
`c` | Clear the filters and the limit
`u` | Download the library again
`?` | Help
`q` | Quit

Documents (e.g. PDF) are opened with the default application. For any other type of attachment, its folder gets opened instead.

## Other tabs

- **Values** lists the distinct values of a field with their number of items ; `Enter` shows these items.
- **Ask** answers questions about your documents, with a local or an online model. *Add model* downloads a model, or takes the path of a GGUF file or the name of an online model, e.g. `claude:claude-sonnet-5-6`. *Ingest documents* and answers can be stopped at any time.
- **Log** holds the messages, e.g. the documents that could not be read.

`Ctrl+P` opens the command palette, e.g. for changing the theme or the credentials.
