# -*- coding: UTF-8 -*-
"""Text user interface of Zotero-CLI, based on Textual (optional dependency)."""
import json
import logging
import os
import re
import subprocess
import sys
import threading
from functools import lru_cache
from pathlib import Path
from rich.text import Text
from textual import on, work
from textual.app import App, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Collapsible, DataTable, Footer, Header, Input, Label, OptionList, \
                            ProgressBar, RichLog, Select, SelectionList, Static, TabbedContent, TabPane, Tree
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

import zotero
from . import llm


__all__ = ["run", "ZoteroTUI"]

DEFAULT_FIELDS = ["year", "title", "firstAuthor", "itemType"]
EXPORT_FORMATS = ["xlsx", "csv", "html", "json", "md", "pdf", "rst", "xml", "yaml"]
MARKER_KEYS = {'read': "unread", 'irrelevant': "relevant", 'ignore': "unignore"}
# opening an attachment of another type (e.g. an executable) opens its folder instead
SAFE_SUFFIXES = [".csv", ".doc", ".docx", ".epub", ".gif", ".htm", ".html", ".jpeg", ".jpg", ".md", ".odt", ".pdf",
                 ".png", ".ppt", ".pptx", ".txt", ".xls", ".xlsx"]
SETTINGS_FILE = Path("~/.zotero/tui.json")
MAX_WIDTH = 80  # maximum width of a column


class Cancelled(Exception):
    """ Raised in a background job when the user stops it. """


# --- helpers ---

def parse_filters(text):
    """ Parse filters separated by spaces ; double quotes allow spaces in a filter, words with no field match titles.

    NB: shlex is not used because it would remove the backslashes from regular expressions.
    """
    filters = []
    for token in re.findall(r'(?:[^\s"]|"[^"]*")+', text):
        token = token.replace('"', "")
        if token:
            filters.append(token if re.match(r"~?[A-Za-z]+:", token) else f"title:{token}")
    return filters


def format_filters(filters):
    """ Reverse operation of parse_filters. """
    return " ".join(f'"{f}"' if re.search(r"\s", f) else f for f in filters)


def value_filter(field, value):
    """ Get the filter that selects the items having the given value, as displayed, for a field. """
    if field == "tags":
        return f"tags:{value}"
    if field in zotero.INTEGER_FIELDS and re.match(r"\d+$", value):
        return f"{field}:{value}"
    if field in ["attachments", "authors", "collections", "creators", "editors"]:
        separator = ";" if field == "attachments" else ", "
        return f"{field}:(^|{separator}){_escape(value)}({separator}|$)"
    return f"{field}:^{_escape(value)}$"


def _escape(value):
    # quotes delimit filters in the filter bar ; so, match them with any character
    return re.sub(r"\\ ", " ", re.escape(value)).replace('"', ".")


def open_file(path):
    """ Open a file with the default application of the system. """
    if sys.platform == "win32":
        import os
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


class LogHandler(logging.Handler):
    """ Send log records to the application, as writing them to the terminal would break the display. """
    def __init__(self, app):
        super().__init__()
        self.app = app

    def emit(self, record):
        try:
            self.app.log_record(record.levelno, self.format(record))
        except Exception:
            pass  # the application is not running (anymore)


# --- dialogs ---

class Dialog(ModalScreen):
    """ Base dialog, closed with Escape. """
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    @on(Button.Pressed, "#cancel")
    def cancel(self):
        self.dismiss(None)


class ConfirmDialog(Dialog):
    def __init__(self, message, label="OK"):
        super().__init__()
        self.message, self.label = message, label

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label(self.message, markup=False)
            with Horizontal(classes="buttons"):
                yield Button(self.label, variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#ok")
    def ok(self):
        self.dismiss(True)


class CredentialsDialog(Dialog):
    """ Ask for the credentials of the Zotero API. """
    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("Credentials of the Zotero API (see https://www.zotero.org/settings/keys)", markup=False)
            yield Input(placeholder="API identifier (user or group)", id="api-id")
            yield Input(placeholder="API key", password=True, id="api-key")
            yield Checkbox("This is the identifier of a group", id="api-group")
            with Horizontal(classes="buttons"):
                yield Button("Connect", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted)
    def ok(self):
        api_id, api_key = self.query_one("#api-id").value.strip(), self.query_one("#api-key").value.strip()
        if api_id and api_key:
            self.dismiss((api_id, api_key, self.query_one("#api-group").value))
        else:
            self.notify("Both the identifier and the key are required", severity="warning")


class FieldsDialog(Dialog):
    """ Choose the displayed fields ; the input gives their order. """
    def __init__(self, fields, valid_fields):
        super().__init__()
        self.fields, self.valid_fields = fields, sorted(valid_fields, key=str.lower)

    def compose(self):
        with Vertical(classes="dialog tall"):
            yield Label("Displayed fields, in this order (\"rank*\" ignores the age of items)", markup=False)
            yield Input(" ".join(self.fields), id="fields-input")
            yield SelectionList(*[(f, f, f in self.fields) for f in self.valid_fields], id="fields-list")
            with Horizontal(classes="buttons"):
                yield Button("Apply", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    @on(SelectionList.SelectionToggled)
    def toggle(self, event):
        fields, field = self.query_one("#fields-input").value.split(), event.selection.value
        if field in event.selection_list.selected:
            fields += [field] if field not in fields else []
        else:
            fields = [f for f in fields if f != field]
        self.query_one("#fields-input").value = " ".join(fields)

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted)
    def ok(self):
        fields = list(dict.fromkeys(self.query_one("#fields-input").value.split()))
        bad = [f for f in fields if re.sub(r"^rank(\*|\^[1-9])$", "rank", f) not in self.valid_fields]
        if bad:
            self.notify(f"Bad field name: {', '.join(bad)}", severity="error", markup=False)
        elif len(fields) == 0:
            self.notify("Select at least one field", severity="warning")
        else:
            self.dismiss(fields)


class ExportDialog(Dialog):
    """ Choose how to export the displayed items. """
    def __init__(self, count):
        super().__init__()
        self.count = count

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label(f"Export {self.count} item(s) with the displayed fields to:", markup=False)
            yield Label("", id="export-path", markup=False)
            yield Select([(f, f) for f in EXPORT_FORMATS], value="xlsx", allow_blank=False, id="export-format")
            yield Input(placeholder="Line format (html, md, pdf, rst), e.g. {stars} {link}", id="export-line")
            yield Checkbox("Check for broken URLs (requires a line format and the url field)", id="export-urls")
            with Horizontal(classes="buttons"):
                yield Button("Export", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Select.Changed)
    def show_path(self):
        path = Path.cwd() / f"export.{self.query_one('#export-format').value}"
        self.query_one("#export-path").update(f"{path}{' (will be overwritten)' if path.exists() else ''}")

    @on(Button.Pressed, "#ok")
    @on(Input.Submitted)
    def ok(self):
        self.dismiss({'output_format': self.query_one("#export-format").value,
                      'line_format': self.query_one("#export-line").value or None,
                      'check_url': self.query_one("#export-urls").value})


class InstallDialog(Dialog):
    """ Choose a language model to be installed. """
    def compose(self):
        installed = llm.installed_models()
        with Vertical(classes="dialog tall"):
            yield Label("Download and select a model:")
            yield OptionList(*[Option(Text(f"{m}{' (installed)' if m in installed else ''}"), id=f"model-{i}")
                               for i, m in enumerate(llm.MODELS)], id="models")
            yield Label("Or use a local GGUF file or a specific online model:")
            yield Input(placeholder=f"/path/to/model.gguf or claude:{llm.Claude.default}", id="model-path")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")

    @on(OptionList.OptionSelected)
    def download(self, event):
        self.dismiss(list(llm.MODELS)[event.option_index])

    @on(Input.Submitted)
    def local(self, event):
        if event.value.strip():
            self.dismiss(event.value.strip())


class TextDialog(Dialog):
    """ Show a text. """
    def __init__(self, text):
        super().__init__()
        self.text = text

    def compose(self):
        with Vertical(classes="dialog tall"):
            with VerticalScroll():
                yield Static(self.text)
            with Horizontal(classes="buttons"):
                yield Button("Close", variant="primary", id="cancel")


HELP = """\
[b]Filters[/b]
Same format as the command line, separated by spaces: field:regex
Use double quotes for spaces, "~" for negating, a single word for searching in titles.
    detect year:>=2018 "date:<Sep 2020" ~tags:draft url:<empty>
Limit: a number, or [<>]field:number, e.g. >rank:10 for the 10 best ranked items.
Press Enter for applying.

[b]Library[/b]
Enter         open the first link of the item
Space         select or unselect the item ; actions then apply to the selected items
Ctrl+A        select all the displayed items, or none
R, I, G       toggle the markers read, irrelevant and ignore (unread items are in bold)
H             show or hide the items marked as irrelevant or ignored
F             choose the displayed fields
S             sort by the next field (or click on a header), O reverses the order
E             export the displayed items
P             chart of the software per year
C             clear the filters and the limit
U             download the library again

[b]Values[/b]
Choose a field for listing its values ; Enter shows the items having the value.

[b]Ask[/b]
Questions about your documents. Choose a model and ingest your documents first.
Documents are always indexed locally. With an online model (Claude, ChatGPT or Gemini), your questions and the related
excerpts are sent to its provider, whose API key must be set in the environment.

Ctrl+P opens the command palette, e.g. for changing the theme.
"""


# --- application ---

class ZoteroTUI(App):
    """ Browse, filter, mark and export a Zotero library, and ask questions about its documents. """
    TITLE = "Zotero CLI"
    CSS = """
    #sidebar { width: 32; border-right: solid $primary-background; }
    #bar { height: 3; }
    #filters { width: 1fr; }
    #limit { width: 24; }
    #items { height: 1fr; }
    #status { height: 1; padding: 0 1; background: $panel; color: $text-muted; }
    #details { width: 48; border-left: solid $primary-background; }
    #details-scroll { height: 2fr; padding: 0 1; }
    #links { height: 1fr; max-height: 14; }
    #value-fields { width: 32; }
    #values { width: 1fr; }
    #ask-bar { height: 3; }
    #ask-model { width: 1fr; }
    #ask-progress { height: 1; margin: 0 1; }
    #ask-status { height: 1; padding: 0 1; color: $text-muted; }
    #chat { height: 1fr; padding: 0 1; }
    .question { text-style: bold; color: $accent; margin-top: 1; }
    .excerpt { margin-bottom: 1; }
    Dialog { align: center middle; }
    .dialog { width: 90; max-width: 95%; height: auto; max-height: 90%; padding: 1 2; border: thick $primary;
              background: $surface; }
    .dialog.tall { height: 80%; }
    .dialog SelectionList, .dialog OptionList, .dialog VerticalScroll { height: 1fr; }
    .buttons { height: 3; margin-top: 1; align-horizontal: right; }
    .buttons Button { margin-left: 2; }
    .narrow #details, .narrow #sidebar { display: none; }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "narrow"), (110, "wide")]
    BINDINGS = [
        Binding("slash", "focus_filters", "Filter", key_display="/"),
        Binding("f", "fields", "Fields"),
        Binding("s", "sort", "Sort"),
        Binding("o", "reverse", "Reverse", show=False),
        Binding("space", "select", "Select"),
        Binding("ctrl+a", "select_all", "Select all", show=False),
        Binding("r", "mark('read')", "Read"),
        Binding("i", "mark('irrelevant')", "Irrelevant"),
        Binding("g", "mark('ignore')", "Ignore"),
        Binding("h", "hidden", "Hidden", show=False),
        Binding("e", "export", "Export"),
        Binding("p", "chart", "Chart", show=False),
        Binding("c", "clear", "Clear"),
        Binding("u", "update", "Update", show=False),
        Binding("escape", "leave_input", "Back", show=False),
        Binding("question_mark", "help", "Help", key_display="?"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, fields=None, filters=None, limit=None, sort=None, desc=False, creds_file=None, group=False,
                 api_id=None, api_key=None, reset=False, data_dir=None, **kw):
        super().__init__()
        self.creds_file, self.group = creds_file or zotero.CREDS_FILE, group
        self.api_id, self.api_key, self.reset = api_id, api_key, reset
        self.data_dir = Path(data_dir or llm.DATA_DIR).expanduser()
        settings = self._load_settings()
        self.fields = list(fields or settings.get('fields') or DEFAULT_FIELDS)
        self.sort_field = sort or settings.get('sort') or self.fields[0]
        self.sort_desc = desc if sort else bool(settings.get('desc'))
        self.filters, self.limit, self.collection = list(filters or []), str(limit or ""), None
        self.cli, self.lock = None, threading.Lock()  # the lock protects the state of the ZoteroCLI instance
        self.rows, self.selected, self.show_hidden, self.current = [], set(), False, None
        self.children_index, self.link_targets = {}, []
        self.value_field, self.value_list = None, []
        self.assistant, self.job, self.stop_job = None, None, threading.Event()
        # dedicated logger: the messages are shown in the "Log" tab
        self.app_logger = logging.getLogger("zotero-cli.tui")
        self.app_logger.setLevel(logging.DEBUG)
        self.app_logger.propagate = False
        handler = LogHandler(self)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
        self.app_logger.handlers = [handler]
        if settings.get('theme') in self.available_themes:
            self.theme = settings['theme']

    # --- settings and logs ---

    def _load_settings(self):
        try:
            settings = json.loads(SETTINGS_FILE.expanduser().read_text())
            return settings if isinstance(settings, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_settings(self):
        try:
            SETTINGS_FILE.expanduser().write_text(json.dumps({
                'fields': self.fields, 'sort': self.sort_field, 'desc': self.sort_desc, 'theme': self.theme}))
        except OSError as e:
            self.app_logger.warning(f"Could not save settings ({e})")

    def _call(self, function, *args, **kwargs):
        """ Run a function that updates the interface, from any thread. """
        if threading.get_ident() == self._thread_id:
            return function(*args, **kwargs)
        return self.call_from_thread(function, *args, **kwargs)

    def log_record(self, level, message):
        # do not wait for the main thread, otherwise it could deadlock while it is itself waiting for the lock
        style = "red" if level >= logging.ERROR else "yellow" if level >= logging.WARNING else \
                "dim" if level < logging.INFO else ""
        if self.is_running:
            self._loop.call_soon_threadsafe(self._write_log, Text(message, style=style))

    def _write_log(self, text):
        for log in self.screen_stack[0].query("#log").results(RichLog):
            log.write(text)

    def error(self, message):
        self.app_logger.error(message)
        self._call(self.notify, str(message), severity="error", timeout=8, markup=False)

    # --- layout ---

    def compose(self):
        yield Header()
        with TabbedContent(id="tabs"):
            with TabPane("Library", id="library"):
                with Horizontal():
                    yield Tree("Library", id="sidebar")
                    with Vertical():
                        with Horizontal(id="bar"):
                            yield Input(format_filters(self.filters), id="filters",
                                        placeholder="Filters, e.g. detect year:>=2018")
                            yield Input(self.limit, placeholder="Limit: >rank:10", id="limit")
                        yield DataTable(id="items", cursor_type="row", zebra_stripes=True)
                        yield Static("", id="status", markup=False)
                    with Vertical(id="details"):
                        with VerticalScroll(id="details-scroll"):
                            yield Static("", id="details-text")
                        yield OptionList(id="links")
            with TabPane("Values", id="values-tab"):
                with Horizontal():
                    yield OptionList(id="value-fields")
                    yield DataTable(id="values", cursor_type="row", zebra_stripes=True)
            with TabPane("Ask", id="ask"):
                with Horizontal(id="ask-bar"):
                    yield Select([], prompt="Choose a model", id="ask-model")
                    yield Button("Add model", id="ask-install")
                    yield Button("Ingest documents", id="ask-ingest")
                    yield Button("Stop", id="ask-stop", variant="error", disabled=True)
                yield ProgressBar(id="ask-progress")
                yield Static("", id="ask-status", markup=False)
                yield VerticalScroll(id="chat")
                yield Input(placeholder="Ask a question about your documents", id="question")
            with TabPane("Log", id="log-tab"):
                yield RichLog(id="log", wrap=True)
        yield Footer()

    def on_mount(self):
        self.query_one("#ask-progress").display = False
        self.query_one("#values").add_columns("Value", "Items")
        self.query_one("#sidebar").show_root = False
        self.refresh_models()
        self.query_one("#items").focus()
        if self.api_id is None and self.creds_file.id == "":
            self.ask_credentials()
        else:
            self.load_library(self.reset)

    # --- library ---

    def ask_credentials(self):
        def connect(credentials):
            if credentials is None:
                self.query_one("#status").update("No credentials ; press U for entering them")
                return
            self.api_id, self.api_key, self.group = credentials
            self.load_library()
        self.push_screen(CredentialsDialog(), connect)

    @work(thread=True, exclusive=True, group="library")
    def load_library(self, reset=False):
        """ Load the library from the cache, downloading it first if needed. """
        self._call(self._set_loading, True, "Loading the library (downloading it can take several minutes)...")
        try:
            with self.lock:
                cli = zotero.ZoteroCLI(api_id=self.api_id, api_key=self.api_key, creds_file=self.creds_file,
                                       group=self.group, logger=self.app_logger, reset=reset)
                if not hasattr(cli, "_valid_fields"):
                    raise ValueError(f"No library found for ID {self.creds_file.id} ; if this is a group, use --group")
                zotero._ITEMS_CACHE.clear()
                self.api_id = self.api_key = None  # now saved in the credentials file
                children = {}
                for o in cli.attachments + cli.notes + cli.annotations:
                    children.setdefault(o['data'].get('parentItem'), []).append(o)
        except Exception as e:
            self.error(f"Could not load the library: {e}")
            self._call(self._set_loading, False, "Library not loaded ; press U for trying again")
            return
        self._call(self._library_loaded, cli, children)

    def _set_loading(self, loading, message):
        # NB: the .loading attribute of widgets is not used, as it makes them lose the focus
        self.query_one("#status").update(message)
        self.sub_title = "Loading..." if loading else f"{len(self.cli.items)} items" if self.cli else ""

    def _library_loaded(self, cli, children):
        self.cli, self.children_index = cli, children
        self.selected.clear()
        self.sub_title = f"{len(cli.items)} items"
        # collections and queries
        tree = self.query_one("#sidebar")
        tree.clear()
        tree.root.add_leaf("All items", data=("collection", None))
        node = tree.root.add("Collections", expand=True)
        by_parent = {}
        for c in cli.collections:
            if not c['data'].get('deleted'):
                by_parent.setdefault(c['data'].get('parentCollection') or None, []).append(c)

        def add(parent_node, parent_key):
            for c in sorted(by_parent.get(parent_key, []), key=lambda c: c['data']['name'].lower()):
                name, data = Text(c['data']['name']), ("collection", c['data']['name'])
                if c['key'] in by_parent:
                    add(parent_node.add(name, data=data, expand=True), c['key'])
                else:
                    parent_node.add_leaf(name, data=data)
        add(node, None)
        node.add_leaf(Text("Unfiled items", style="italic"), data=("collection", ""))
        node = tree.root.add("Queries", expand=True)
        for name in zotero.QUERIES:
            node.add_leaf(name, data=("query", name))
        tree.root.expand()
        # fields whose values can be listed
        fields = self.query_one("#value-fields")
        fields.clear_options()
        names = sorted(set(cli._valid_fields) - {"key", "selected"}, key=str.lower)
        fields.add_options([Option(f, id=f) for f in names])
        # settings can refer to fields that do not exist in this library
        valid = lambda f: re.sub(r"^rank(\*|\^[1-9])$", "rank", f) in cli._valid_fields
        self.fields = [f for f in self.fields if valid(f)] or DEFAULT_FIELDS[:]
        if not valid(self.sort_field):
            self.sort_field = self.fields[0]
        self.refresh_bindings()  # the actions of the library are now available
        self.load_items()

    def current_filters(self):
        filters = parse_filters(self.query_one("#filters").value)
        if self.collection is not None:
            filters.append(value_filter("collections", self.collection) if self.collection else "collections:<empty>")
        return filters

    @work(thread=True, exclusive=True, group="items")
    def _load_items(self, fields, filters, sort, desc, limit, hidden):
        worker = get_current_worker()
        with self.lock:
            if worker.is_cancelled:  # replaced by a newer request while waiting
                return
            try:
                # the sort field "rank*" is only supported as a displayed field
                _, rows = self.cli._items(["key"] + fields, filters, re.sub(r"^rank\W.*$", "rank", sort), desc, limit,
                                          hidden)
                error = None
            except Exception as e:
                rows, error = None, e
        if worker.is_cancelled:
            return
        if error is not None:
            self.error(str(error) or type(error).__name__)
            self._call(self._set_loading, False, "Error ; see the Log tab")
        else:
            self._call(self._show_items, fields, rows)

    def load_items(self):
        """ Reload the table according to the current fields, filters, limit and sort order. """
        if self.cli is None:
            return
        self._set_loading(True, "Loading items...")
        self._load_items(self.fields[:], self.current_filters(), self.sort_field, self.sort_desc,
                         self.query_one("#limit").value.strip() or None, self.show_hidden)

    def _show_items(self, fields, rows):
        self.rows = rows
        self._set_loading(False, "")
        self.selected &= {row[0] for row in rows}
        self._render_items(fields)

    def _render_items(self, fields=None):
        fields, table = fields or self.fields, self.query_one("#items")
        current = self.current
        table.clear(columns=True)
        table.add_column("", key="_state", width=2)
        for field in fields:
            arrow = "" if field != self.sort_field else " ↓" if self.sort_desc else " ↑"
            header = zotero.ZoteroCLI.header(field) + arrow
            width = max([len(header)] + [len(row[fields.index(field) + 1]) for row in self.rows])
            table.add_column(Text(header), key=field, width=min(width, MAX_WIDTH))
        marks = {marker: set(self.cli.marks.get(marker, [])) for marker in MARKER_KEYS}
        for row in self.rows:
            table.add_row(*self._cells(row, marks), key=row[0])
        keys = [row[0] for row in self.rows]
        if current in keys:
            table.move_cursor(row=keys.index(current))
        self.show_details(current if current in keys else keys[0] if keys else None)
        self._update_status()

    def _cells(self, row, marks):
        key = row[0]
        hidden = key in marks['irrelevant'] or key in marks['ignore']
        style = "dim strike" if hidden else "" if key in marks['read'] else "bold"
        state = "✓" if key in self.selected else "✗" if hidden else " " if key in marks['read'] else "•"
        # values can contain line breaks (e.g. abstracts)
        return [Text(state, style="bold green" if key in self.selected else style)] + \
               [Text(" ".join(value.split()), style=style, overflow="ellipsis", no_wrap=True) for value in row[1:]]

    def _update_status(self):
        parts = [f"{len(self.rows)} item(s)"]
        if self.selected:
            parts.append(f"{len(self.selected)} selected")
        if self.collection is not None:
            parts.append(f"collection: {self.collection or 'unfiled'}")
        parts.append(f"sorted by {self.sort_field} {'↓' if self.sort_desc else '↑'}")
        if self.show_hidden:
            parts.append("hidden items shown")
        self.query_one("#status").update(" | ".join(parts))

    @on(Input.Submitted, "#filters")
    @on(Input.Submitted, "#limit")
    def apply_filters(self):
        self.query_one("#items").focus()
        self.load_items()

    @on(Tree.NodeSelected, "#sidebar")
    def select_node(self, event):
        if event.node.data is None:
            return
        kind, value = event.node.data
        if kind == "collection":
            self.collection = value
        else:
            query = zotero.QUERIES[value]
            self.query_one("#filters").value = format_filters(query.get('filter', []))
            self.query_one("#limit").value = query.get('limit', "")
            if (sort := query.get('sort')):
                self.sort_field, self.sort_desc = sort.lstrip("<>"), sort[0] == ">"
        self.load_items()

    @on(DataTable.HeaderSelected, "#items")
    def sort_by_header(self, event):
        field = event.column_key.value
        if field != "_state":
            self.sort_desc = not self.sort_desc if field == self.sort_field else False
            self.sort_field = field
            self.load_items()

    # --- details of an item ---

    @on(DataTable.RowHighlighted, "#items")
    def highlight(self, event):
        if event.row_key is not None and event.row_key.value is not None:
            self.show_details(event.row_key.value)

    def show_details(self, key):
        self.current, self.link_targets = key, []
        text, links = Text(), self.query_one("#links")
        links.clear_options()
        item = self.cli.get(key) if key else None
        if item is None:
            self.query_one("#details-text").update("")
            return
        data, fmt = item['data'], self.cli._format_value
        text.append(f"{data.get('title') or 'Untitled'}\n\n", style="bold")

        def add(label, value):
            if value:
                text.append(f"{label}: ", style="bold")
                text.append(f"{value}\n")
        add("Type", fmt(data.get('itemType', ""), "itemType"))
        roles = {}
        for c in data.get('creators', []):
            roles.setdefault(c['creatorType'].capitalize(), []).append(fmt(c, "creators"))
        for role, names in roles.items():
            add(role, ", ".join(names))
        for label, field in [("Date", "date"), ("Publication", "publicationTitle"), ("Proceedings", "proceedingsTitle"),
                             ("Conference", "conferenceName"), ("Publisher", "publisher"), ("Volume", "volume"),
                             ("Issue", "issue"), ("Pages", "pages"), ("Number of pages", "numPages"), ("DOI", "DOI"),
                             ("ISBN", "ISBN"), ("Language", "language")]:
            add(label, data.get(field))
        add("Collections", ", ".join(self.cli._collection_names(item)))
        add("Tags", fmt(data.get('tags', ""), "tags").replace(";", ", "))
        add("Marked as", ", ".join(m for m in MARKER_KEYS if key in self.cli.marks.get(m, [])))
        add("Key", key)
        add("Extra", data.get('extra'))
        if data.get('abstractNote'):
            text.append("\nAbstract\n", style="bold")
            text.append(f"{data['abstractNote']}\n")
        for child in self.children_index.get(key, []):
            if child['data'].get('itemType') == "note" and child['data'].get('note'):
                text.append("\nNote\n", style="bold")
                text.append(f"{self.note_text(child)}\n")
        self.query_one("#details-text").update(text)
        self.query_one("#details-scroll").scroll_home(animate=False)
        # links
        if data.get('url'):
            self._add_link("URL", data['url'], ("url", data['url']))
        if data.get('DOI'):
            doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", data['DOI'], flags=re.I)
            self._add_link("DOI", doi, ("url", f"https://doi.org/{doi}"))
        attachments = [c for c in self.children_index.get(key, []) if c['data'].get('itemType') == "attachment"]
        for a in attachments + ([item] if data.get('itemType') == "attachment" else []):
            self._add_link("File", a['data'].get('title') or a['data'].get('filename') or a['key'], ("file", a))
        for k in self.cli.links(item):
            if (related := self.cli.get(k)):
                self._add_link("Related", related['data'].get('title', k), ("item", k))

    @staticmethod
    @lru_cache(maxsize=256)
    def _note_text(key, version, html):
        # notes can embed images of several megabytes
        return llm._html(re.sub(r'"data:[^"]*"', '""', html)).strip()[:5000]

    def note_text(self, note):
        """ Get the text of a note, without its formatting. """
        return self._note_text(note['key'], note.get('version'), note['data']['note'])

    def _add_link(self, label, text, target):
        self.link_targets.append(target)
        self.query_one("#links").add_option(Option(Text.assemble((f"{label} ", "bold"), text, no_wrap=True,
                                                                 overflow="ellipsis")))

    @on(OptionList.OptionSelected, "#links")
    def select_link(self, event):
        self.open_target(*self.link_targets[event.option_index])

    @on(DataTable.RowSelected, "#items")
    def open_first_link(self):
        if self.link_targets and self.link_targets[0][0] != "item":
            self.open_target(*self.link_targets[0])
        else:
            self.notify("This item has no URL, DOI or file")

    def open_target(self, kind, target):
        if kind == "url":
            if re.match(r"https?://", target, re.I):
                self.open_url(target)
            else:
                self.notify(f"Not a web address: {target}", severity="warning", markup=False)
        elif kind == "file":
            self.open_attachment(target)
        else:
            self.go_to_item(target)

    def open_attachment(self, attachment):
        data = attachment['data']
        path = self.attachment_path(attachment)
        if path is not None and path.is_file():
            if path.suffix.lower() not in SAFE_SUFFIXES:
                self.notify(f"Opening the folder of '{path.name}', as this type of file is not opened directly",
                            markup=False)
                path = path.parent
            try:
                open_file(path)
            except OSError as e:
                self.error(f"Could not open '{path}' ({e})")
        elif data.get('url'):
            self.open_target("url", data['url'])
        else:
            self.notify(f"File not found in {self.data_dir} ; see the --data-dir option", severity="warning",
                        markup=False)

    def attachment_path(self, attachment):
        """ Get the local path of an attachment, or None. """
        data = attachment['data']
        if data.get('linkMode') == "linked_file":
            # a path starting with "attachments:" is relative to a folder that is only known by Zotero
            path = data.get('path') or ""
            return Path(path) if path and not path.startswith("attachments:") else None
        # only keep the name, so that a crafted one cannot point to another folder
        name = Path((data.get('filename') or "").replace("\\", "/")).name
        return self.data_dir / "storage" / attachment['key'] / name if name else None

    def go_to_item(self, key):
        keys = [row[0] for row in self.rows]
        if key in keys:
            self.query_one("#items").move_cursor(row=keys.index(key))
            self.query_one("#items").focus()
        else:  # not in the displayed items
            self.current, self.collection = key, None
            self.query_one("#filters").value, self.query_one("#limit").value = f"key:{key}", ""
            self.load_items()

    # --- actions of the library ---

    def check_action(self, action, parameters):
        """ Only enable the actions of the library when it is displayed and loaded. """
        if action in ["fields", "sort", "reverse", "select", "select_all", "mark", "hidden", "export", "chart", "clear",
                      "focus_filters"]:
            return self.is_mounted and len(self.screen_stack) == 1 and self.cli is not None and \
                   self.query_one("#tabs").active == "library"
        if action in ["update", "leave_input", "help", "quit"]:
            return len(self.screen_stack) == 1
        return True

    @on(TabbedContent.TabActivated)
    def tab_changed(self, event):
        self.refresh_bindings()
        focus = {'library': "#items", 'values-tab': "#value-fields", 'ask': "#question"}.get(event.pane.id)
        if focus:
            self.query_one(focus).focus()

    def action_focus_filters(self):
        self.query_one("#filters").focus()

    def action_leave_input(self):
        if self.query_one("#tabs").active == "library":
            self.query_one("#items").focus()

    def action_fields(self):
        def apply(fields):
            if fields:
                self.fields = fields
                if self.sort_field not in fields:
                    self.sort_field = fields[0]
                self._save_settings()
                self.load_items()
        self.push_screen(FieldsDialog(self.fields, self.cli._valid_fields), apply)

    def action_sort(self):
        i = self.fields.index(self.sort_field) if self.sort_field in self.fields else -1
        self.sort_field, self.sort_desc = self.fields[(i + 1) % len(self.fields)], False
        self.load_items()

    def action_reverse(self):
        self.sort_desc = not self.sort_desc
        self.load_items()

    def action_hidden(self):
        self.show_hidden = not self.show_hidden
        self.load_items()

    def action_clear(self):
        self.query_one("#filters").value = self.query_one("#limit").value = ""
        self.collection = None
        self.load_items()

    def _refresh_rows(self, keys):
        """ Refresh the style of some rows. """
        table, marks = self.query_one("#items"), {m: set(self.cli.marks.get(m, [])) for m in MARKER_KEYS}
        columns = list(table.columns)
        for row in self.rows:
            if row[0] in keys:
                for column, cell in zip(columns, self._cells(row, marks)):
                    table.update_cell(row[0], column, cell)
        self._update_status()

    def action_select(self):
        if self.current:
            self.selected ^= {self.current}
            self._refresh_rows({self.current})
            self.query_one("#items").action_cursor_down()

    def action_select_all(self):
        keys = {row[0] for row in self.rows}
        self.selected = set() if self.selected == keys else keys
        self._refresh_rows(keys)

    def action_mark(self, marker):
        keys = self.selected or ({self.current} if self.current else set())
        if not keys:
            return
        if not self.lock.acquire(blocking=False):
            self.notify("Wait for the current operation to finish", severity="warning")
            return
        try:
            # unmark only if all the items are already marked
            unmark = keys <= set(self.cli.marks.get(marker, []))
            self.cli.mark_items(sorted(keys), MARKER_KEYS[marker] if unmark else marker)
        except OSError as e:
            self.error(f"Could not save the markers ({e})")
        finally:
            self.lock.release()
        self.notify(f"{len(keys)} item(s) marked as {MARKER_KEYS[marker] if unmark else marker}")
        if marker == "read":
            self._refresh_rows(keys)
            self.show_details(self.current)
        else:  # this changes which items are displayed
            self.selected.clear()
            self.load_items()

    def action_export(self):
        if len(self.rows) == 0:
            self.notify("No item to export", severity="warning")
            return
        # NB: items are filtered again while exporting ; the hidden ones are never exported
        hidden = {k for m in ["irrelevant", "ignore"] for k in self.cli.marks.get(m, [])}
        self.push_screen(ExportDialog(len([row for row in self.rows if row[0] not in hidden])),
                         lambda options: self.export(options) if options else None)

    @work(thread=True, group="export")
    def export(self, options):
        fields, filters = self.fields[:], self.current_filters()
        limit = self.query_one("#limit").value.strip() or None
        path = Path.cwd() / f"export.{options['output_format']}"
        self._call(self.notify, "Exporting...")
        try:
            with self.lock:
                # call the undecorated method, as the decorator exits on error
                zotero.ZoteroCLI.export.__wrapped__(self.cli, fields, filters, re.sub(r"^rank\W.*$", "rank",
                                                    self.sort_field), self.sort_desc, limit, **options)
        except KeyError as e:
            self.error(f"Export failed: the line format uses {e}, which is not a displayed field")
        except Exception as e:
            self.error(f"Export failed: {e}")
        else:
            self._call(self.notify, f"Exported to {path}", markup=False)

    @work(thread=True, group="chart")
    def action_chart(self):
        try:
            with self.lock:
                data = self.cli._software_in_time(self.current_filters())
        except Exception as e:
            self.error(e)
            return
        text, highest = Text("Software in time\n\n", style="bold"), max(map(len, data.values()), default=0)
        for year, titles in data.items():
            text.append(f"{'n.d.' if year == 1900 else year} ", style="bold")
            text.append("█" * max(1, round(20 * len(titles) / highest)), style="green")
            text.append(f" {len(titles)}  {', '.join(titles)}\n", style="not bold")
        if not data:
            text.append("No software in the displayed items", style="not bold")
        self._call(self.push_screen, TextDialog(text))

    def action_update(self):
        if self.cli is None:
            self.ask_credentials() if self.creds_file.id == "" else self.load_library()
            return
        self.push_screen(ConfirmDialog("Download the whole library again from zotero.org ?\n\nThe cached data is "
                                         "removed "
                                       "first ; markers are kept. This can take several minutes.", "Update"),
                         lambda ok: self.load_library(True) if ok else None)

    def action_help(self):
        self.push_screen(TextDialog(HELP))

    def get_system_commands(self, screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("Update library", "Download the library again", self.action_update)
        if self.cli is not None:
            yield SystemCommand("Export items", "Export the displayed items to a file", self.action_export)
            yield SystemCommand("Choose fields", "Choose the displayed fields", self.action_fields)
            yield SystemCommand("Show or hide hidden items", "Items marked as irrelevant or ignored",
                                self.action_hidden)
            yield SystemCommand("Chart", "Software in time", self.action_chart)
        yield SystemCommand("Change credentials", "Use another Zotero library", self.ask_credentials)

    # --- values ---

    @on(OptionList.OptionSelected, "#value-fields")
    def select_value_field(self, event):
        if self.cli is not None:
            self.load_values(event.option.id)

    @work(thread=True, exclusive=True, group="values")
    def load_values(self, field):
        worker = get_current_worker()
        with self.lock:
            if worker.is_cancelled:
                return
            try:
                values = self.cli._values(field)
            except Exception as e:
                self.error(e)
                values = []
        if not worker.is_cancelled:
            self._call(self._show_values, field, values)

    def _show_values(self, field, values):
        self.value_field, self.value_list = field, [value for value, _ in values]
        table = self.query_one("#values")
        table.clear(columns=True)
        table.add_column(f"{zotero.ZoteroCLI.header(field)} ({len(values)})", width=MAX_WIDTH)
        table.add_column("Items")
        for value, count in values:
            table.add_row(Text(" ".join(value.split()), overflow="ellipsis", no_wrap=True), str(count))
        table.focus()

    @on(DataTable.RowSelected, "#values")
    def filter_value(self, event):
        value = self.value_list[event.cursor_row]
        self.collection = None
        self.query_one("#filters").value = format_filters([value_filter(self.value_field, value)])
        self.query_one("#limit").value = ""
        self.query_one("#tabs").active = "library"
        self.load_items()

    # --- questions ---

    def refresh_models(self):
        select, selected = self.query_one("#ask-model"), llm.selected_model()
        options = [(m, m) for m in llm.installed_models()] + \
                  [(f"{name} (online, {cls.default})", name) for name, cls in llm.PROVIDERS.items()]
        if selected and selected not in [value for _, value in options]:
            options.append((f"{selected} (online)", selected))
        with self.prevent(Select.Changed):
            select.set_options(options)
            if selected:
                select.value = selected
        if selected is None and self.job is None:
            self.query_one("#ask-status").update("Start by choosing a model, then ingest your documents")

    @on(Select.Changed, "#ask-model")
    def select_model(self, event):
        if isinstance(event.value, str) and event.value != llm.selected_model():
            self._select_model(event.value)

    def _select_model(self, name):
        try:
            llm.select(name, self.app_logger)
        except llm.LLMError as e:
            return self.error(e)
        provider = llm._parse(name)[0]
        self.query_one("#ask-status").update(provider.notice() if provider else "")

    def _start_job(self, name):
        """ Start a job that uses the language models ; only one can run at a time. """
        if self.job is not None:
            self.notify(f"Already busy: {self.job}", severity="warning")
            return False
        self.job = name
        self.stop_job.clear()
        self.query_one("#ask-stop").disabled = False
        self.query_one("#ask-status").update(f"{name}...")
        return True

    def _end_job(self, message=""):
        self.job = None
        self.query_one("#ask-stop").disabled = True
        self.query_one("#ask-progress").display = False
        self.refresh_models()
        if message or llm.selected_model():
            self.query_one("#ask-status").update(message)

    @on(Button.Pressed, "#ask-stop")
    def stop(self):
        self.stop_job.set()
        self.query_one("#ask-status").update("Stopping...")

    def _run_job(self, function, done):
        """ Run a job in a worker thread and report its result. """
        try:
            message = function() or done
        except Cancelled:
            message = "Stopped"
        except llm.LLMError as e:
            self.error(e)
            message = str(e).splitlines()[0]
        except Exception as e:
            self.error(f"{type(e).__name__}: {e}")
            message = "Failed ; see the Log tab"
        if self.is_running:
            self._call(self._end_job, message)

    def progress_factory(self):
        """ Get a class that shows progress in the interface, with the same interface as tqdm. """
        app = self

        class Progress:
            def __init__(self, total=None, **kw):
                self.total = total

            def __enter__(self):
                app._call(self._show)
                return self

            def __exit__(self, *args):
                pass

            def _show(self):
                bar = app.query_one("#ask-progress")
                bar.update(total=self.total, progress=0)
                bar.display = True

            def update(self, n=1):
                if app.stop_job.is_set():
                    raise Cancelled
                app._call(app.query_one("#ask-progress").advance, n)
        return Progress

    @on(Button.Pressed, "#ask-ingest")
    def ingest_pressed(self):
        if self._start_job("Ingesting documents"):
            self.ingest()

    @work(thread=True, group="llm")
    def ingest(self):
        self._run_job(lambda: llm.ingest(self.data_dir, self.app_logger, self.progress_factory()),
                      "Documents ingested ; see the Log tab for details")

    @on(Button.Pressed, "#ask-install")
    def install_pressed(self):
        def install(name):
            if name and llm._parse(name)[0]:
                self._select_model(name)
                self.refresh_models()
            elif name and self._start_job(f"Installing {name}"):
                self.install(name)
        self.push_screen(InstallDialog(), install)

    @work(thread=True, group="llm")
    def install(self, name):
        self._run_job(lambda: llm.install(name, True, self.app_logger, self.progress_factory()), f"Installed {name}")

    @on(Input.Submitted, "#question")
    def question_submitted(self, event):
        question = event.value.strip()
        if question and self._start_job("Answering"):
            event.input.value = ""
            chat, answer = self.query_one("#chat"), Static("...", markup=False)
            chat.mount(Static(question, classes="question", markup=False), answer)
            chat.scroll_end(animate=False)
            model = self.query_one("#ask-model").value
            self.answer(question, model if isinstance(model, str) else None, answer)

    @work(thread=True, group="llm")
    def answer(self, question, model, widget):
        def job():
            if self.assistant is None or self.assistant.name != model:
                if self.assistant is not None:
                    self.assistant.close()
                    self.assistant = None
                self.assistant = llm.Assistant(model, self.app_logger, self.progress_factory())
            excerpts, parts = self.assistant.ask(question)
            text = ""
            for part in parts:
                if self.stop_job.is_set():
                    raise Cancelled
                text += part
                self._call(self._show_answer, widget, text)
            self._call(self._show_sources, widget, excerpts)
        self._run_job(job, "")
        if self.is_running:
            self._call(self._finish_answer, widget)

    def _show_answer(self, widget, text):
        widget.update(text)
        self.query_one("#chat").scroll_end(animate=False)

    def _finish_answer(self, widget):
        if str(widget.content) == "...":
            widget.update("(no answer)")

    def source_title(self, source):
        """ Get the title of the item that a document of the storage belongs to, otherwise the name of the document. """
        attachment = self.cli.get(source.split("/")[0]) if self.cli else None
        parent = self.cli.get(attachment['data'].get('parentItem')) if attachment else None
        return (parent or {}).get('data', {}).get('title') or source.split("/")[-1]

    def _show_sources(self, widget, excerpts):
        if excerpts:
            contents = [Static(Text.assemble((f"{self.source_title(source)}\n", "bold"), text), classes="excerpt")
                        for source, text in excerpts]
            n = len({source for source, _ in excerpts})
            chat = self.query_one("#chat")
            chat.mount(Collapsible(*contents, title=f"Excerpts from {n} document(s)", collapsed=True), after=widget)
            chat.scroll_end(animate=False)

    async def action_quit(self):
        self.stop_job.set()
        self._save_settings()
        self.exit()


def run(**kwargs):
    """ Run the text user interface. """
    if os.name == "posix":
        # needed by the processes that extract text from documents ; this cannot be started once Textual has replaced
        #  sys.stderr, as its replacement has no file descriptor
        from multiprocessing import resource_tracker
        resource_tracker.ensure_running()
    app = ZoteroTUI(**kwargs)
    app.run()
    if app.assistant is not None:
        app.assistant.close()
