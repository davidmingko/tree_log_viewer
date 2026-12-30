import argparse
import codecs
import csv
import io
import json
import os
import sys
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, font, ttk


try:
    csv.field_size_limit(sys.maxsize)
except OverflowError:
    csv.field_size_limit(2**31 - 1)


@dataclass(frozen=True)
class LogEntry:
    timestamp: str
    level: str
    message: str
    details: str = ''
    source_node: str = ''
    source_endpoint: str = ''
    dest_node: str = ''
    dest_endpoint: str = ''
    date_field: str | None = None
    time_field: str | None = None

    @property
    def date_and_time(self) -> tuple[str, str]:
        if self.date_field is not None and self.time_field is not None:
            return self.date_field, self.time_field
        if len(self.timestamp) > 10 and self.timestamp[10] in ('T', ' '):
            return self.timestamp[:10], self.timestamp[11:]
        if ' ' in self.timestamp:
            date, time = self.timestamp.split(' ', 1)
            return date, time
        return self.timestamp, ''


@dataclass(frozen=True)
class TailUpdate:
    entries: list[LogEntry]
    pending: LogEntry | None
    reset: bool
    more: bool


def _json_container(value):
    if isinstance(value, str) and value.lstrip().startswith(('{', '[')):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return value
        if isinstance(decoded, (dict, list)):
            return decoded
    return value


class CsvTail:
    """Read appended UTF-8 CSV without committing an unfinished last record."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.identity = None
        self.offset = 0
        self.buffer = ''
        self.decoder = codecs.getincrementaldecoder('utf-8-sig')()
        self.header_checked = False

    def poll(self) -> TailUpdate:
        reset = False
        with self.path.open('rb') as file:
            stat = os.fstat(file.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if self.identity is not None and (identity != self.identity or stat.st_size < self.offset):
                self.offset = 0
                self.buffer = ''
                self.decoder.reset()
                self.header_checked = False
                reset = True
            self.identity = identity
            file.seek(self.offset)
            data = file.read(65536)
            decoder_state = self.decoder.getstate()
            try:
                text = self.decoder.decode(data)
            except UnicodeDecodeError:
                self.decoder.setstate(decoder_state)
                raise
            self.offset += len(data)
            more = self.offset < stat.st_size
        self.buffer += text
        entries = []
        pending = None
        while self.buffer:
            stream = io.StringIO(self.buffer, newline='')
            try:
                row = next(csv.reader(stream, strict=True))
            except StopIteration:
                self.buffer = ''
                break
            except csv.Error as error:
                if str(error) == 'unexpected end of data':
                    if not more:
                        pending = LogEntry('', 'error', 'Incomplete CSV record', json.dumps(str(error)))
                    break
                consumed = stream.tell()
                entries.append(LogEntry('', 'error', f'Invalid CSV: {error}',
                                        json.dumps(self.buffer[:consumed], ensure_ascii=False)))
                self.buffer = self.buffer[consumed:]
                continue
            consumed = stream.tell()
            raw = self.buffer[:consumed]
            complete = raw.endswith(('\n', '\r'))
            if not complete:
                if not more:
                    pending = self._entry(row, provisional=True)
                break
            self.buffer = self.buffer[consumed:]
            entry = self._entry(row)
            if entry is not None:
                entries.append(entry)
        return TailUpdate(entries, pending, reset, more)

    def _entry(self, row: list[str], provisional: bool = False) -> LogEntry | None:
        if not row or not any(field.strip() for field in row):
            return None
        if not self.header_checked:
            if not provisional:
                self.header_checked = True
            if self._is_header(row):
                return None
        if len(row) in (3, 4):
            return LogEntry(row[0], row[1].strip(), row[2], row[3] if len(row) == 4 else '')
        if len(row) in (8, 9):
            timestamp = f'{row[0]}T{row[1]}' if row[1] else row[0]
            return LogEntry(timestamp, row[2].strip(), row[7], row[8] if len(row) == 9 else '',
                            row[3], row[4], row[5], row[6], row[0], row[1])
        return LogEntry('', 'error',
                        f'Invalid CSV record: expected 3 or 4 columns (legacy) or 8 or 9 columns, got {len(row)}',
                        json.dumps(row, ensure_ascii=False))

    @staticmethod
    def _is_header(row: list[str]) -> bool:
        fields = [''.join(char for char in field.lower() if char.isalnum()) for field in row]
        levels = {'level', 'loglevel', 'debuglevel', 'debugprintlevel', 'severity'}
        messages = {'message', 'shortmessage', 'messagedetails', 'msg'}
        details = {'details', 'detail', 'json'}
        if len(fields) in (3, 4):
            return (
                fields[0] in {'datetime', 'dateandtime', 'timestamp'}
                and fields[1] in levels and fields[2] in messages
                and (len(fields) == 3 or fields[3] in details)
            )
        if len(fields) in (8, 9):
            return (
                fields[0] == 'date' and fields[1] == 'time' and fields[2] in levels
                and fields[3] in {'sourcenode', 'source'}
                and fields[4] in {'sourceendpoint', 'sourceep'}
                and fields[5] in {'destnode', 'destinationnode', 'destination'}
                and fields[6] in {'destendpoint', 'destinationendpoint', 'destep'}
                and fields[7] in messages and (len(fields) == 8 or fields[8] in details)
            )
        return False


class LogTreeViewer:
    def __init__(self, root: tk.Tk, filename: str | None = None):
        self.root = root
        self.root.title('Tree Log Viewer')
        self.root.geometry('1400x600')
        self.tail: CsvTail | None = None
        self.pending_id: str | None = None
        self.pending_entry: LogEntry | None = None
        self.expand_new = False
        self.auto_scroll = tk.BooleanVar(root, value=False)
        self.levels = {level: tk.BooleanVar(root, value=True)
                       for level in ('debug', 'info', 'warning', 'error')}
        self._entry_levels: dict[str, str] = {}
        self._entries: dict[str, LogEntry] = {}
        self._wrapped: dict[str, list[str]] = {}
        self._continuations: dict[str, str] = {}
        self._resize_pending = False
        self.status = tk.StringVar(value='Select a CSV log file using File > Open.')

        style = ttk.Style(root)
        if 'clam' in style.theme_names():
            style.theme_use('clam')
        self._font = font.Font(root=root, font=style.lookup('Treeview', 'font') or 'TkDefaultFont')
        menu = tk.Menu(root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label='Open...', command=self.open_file)
        file_menu.add_separator()
        file_menu.add_command(label='Quit', command=root.destroy)
        menu.add_cascade(label='File', menu=file_menu)
        edit_menu = tk.Menu(menu, tearoff=False)
        shortcut = 'Command+C' if sys.platform == 'darwin' else 'Ctrl+C'
        edit_menu.add_command(label='Copy Selected Text', accelerator=shortcut, command=self.copy_selected)
        edit_menu.add_command(label='Copy Message', command=lambda: self.copy_entry_field('message'))
        edit_menu.add_command(label='Copy Details', command=lambda: self.copy_entry_field('details'))
        menu.add_cascade(label='Edit', menu=edit_menu)
        view_menu = tk.Menu(menu, tearoff=False)
        view_menu.add_command(label='Clear Log', command=self.clear_log)
        view_menu.add_checkbutton(label='Always Scroll to Bottom', variable=self.auto_scroll)
        view_menu.add_separator()
        view_menu.add_command(label='Expand All', command=lambda: self.set_expanded(True))
        view_menu.add_command(label='Collapse All', command=lambda: self.set_expanded(False))
        view_menu.add_separator()
        for level, enabled in self.levels.items():
            view_menu.add_checkbutton(label=level.capitalize(), variable=enabled, command=self._filter_levels)
        menu.add_cascade(label='View', menu=view_menu)
        root.config(menu=menu)

        frame = ttk.Frame(root)
        frame.pack(fill='both', expand=True)
        columns = ('date', 'time', 'level', 'source_node', 'source_endpoint',
                   'dest_node', 'dest_endpoint', 'message')
        self.tree = ttk.Treeview(frame, columns=columns, show='headings')
        for column, heading, width in (
            ('date', 'Date', 100), ('time', 'Time', 140), ('level', 'Level', 75),
            ('source_node', 'Source Node', 140), ('source_endpoint', 'Source Endpoint', 120),
            ('dest_node', 'Dest Node', 140), ('dest_endpoint', 'Dest Endpoint', 120),
            ('message', 'Message / Details', 450),
        ):
            self.tree.heading(column, text=heading)
            self.tree.column(column, width=width, minwidth=60, stretch=column == 'message')
        self._message_width = self.tree.column('message', 'width')
        self.tree.tag_configure('error', foreground='red')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=self.tree.yview)
        horizontal = ttk.Scrollbar(frame, orient='horizontal', command=self.tree.xview)
        self.tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky='nsew')
        scrollbar.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.tree.bind('<Button-1>', self._click)
        self.tree.bind('<Left>', lambda event: self._key_expand(event, False))
        self.tree.bind('<Right>', lambda event: self._key_expand(event, True))
        self.tree.bind('<Control-c>', self.copy_selected)
        self.tree.bind('<Command-c>' if sys.platform == 'darwin' else '<Control-C>', self.copy_selected)
        self.tree.bind('<Configure>', self._schedule_resize)
        self.tree.bind('<ButtonRelease-1>', self._schedule_resize)
        self.tree.bind('<<TreeviewOpen>>', self._opening)
        self.tree.bind('<<TreeviewClose>>', self._closing)
        ttk.Label(root, textvariable=self.status, anchor='w').pack(fill='x')
        if filename is not None:
            self.select_file(filename)
        self.root.after(100, self._poll)

    def open_file(self):
        path = filedialog.askopenfilename(
            parent=self.root, title='Open CSV log',
            filetypes=[('CSV files', '*.csv'), ('All files', '*')],
        )
        if path:
            self.select_file(path)

    def select_file(self, path: str):
        self.tail = CsvTail(path)
        self.clear_log()
        self.pending_entry = None
        self.status.set(f'Reading {path}')
        self.root.title(f'Tree Log Viewer - {path}')

    def clear_log(self):
        self.tree.delete(*self._entry_levels)
        self._entry_levels.clear()
        self._entries.clear()
        self._wrapped.clear()
        self._continuations.clear()
        self.pending_id = None

    def copy_selected(self, _event=None):
        items = [self._continuations.get(item, item) for item in self.tree.selection()]
        if items:
            self._copy_text('\n'.join(self.tree.item(item, 'text') for item in dict.fromkeys(items)))
        return 'break'

    def copy_entry_field(self, field: str):
        items = []
        for selected in self.tree.selection():
            item = self._continuations.get(selected, selected)
            while self.tree.parent(item):
                item = self.tree.parent(item)
            items.append(item)
        if items:
            self._copy_text('\n'.join(getattr(self._entries[item], field) for item in dict.fromkeys(items)))

    def _copy_text(self, text: str):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    def _poll(self):
        delay = 500
        if self.tail is not None:
            try:
                update = self.tail.poll()
            except (OSError, UnicodeError) as error:
                self.status.set(f'Cannot read {self.tail.path}: {error}')
            else:
                at_bottom = self.tree.yview()[1] >= 0.999
                if update.entries or update.reset or update.pending != self.pending_entry:
                    if self.pending_id is not None:
                        self._forget_wrapped(self.pending_id)
                        self.tree.delete(self.pending_id)
                        del self._entry_levels[self.pending_id]
                        del self._entries[self.pending_id]
                        self.pending_id = None
                    for entry in update.entries:
                        self.add_entry(entry)
                    self.pending_entry = update.pending
                    if update.pending is not None:
                        self.pending_id = self.add_entry(update.pending)
                    if at_bottom or self.auto_scroll.get():
                        self.tree.yview_moveto(1.0)
                self.status.set(f'Tailing {self.tail.path}')
                if update.more:
                    delay = 1
        self.root.after(delay, self._poll)

    def add_entry(self, entry: LogEntry) -> str:
        level = entry.level.strip().casefold()
        tags = ('error',) if level == 'error' else ()
        date, time = entry.date_and_time
        root_id = self._insert(
            '', entry.message,
            values=(date, time, entry.level, entry.source_node, entry.source_endpoint,
                    entry.dest_node, entry.dest_endpoint),
            tags=tags,
        )
        message = _json_container(entry.message)
        if isinstance(message, dict):
            for key, child in message.items():
                self._add_json(root_id, str(key), child, tags)
        elif isinstance(message, list):
            for index, child in enumerate(message):
                self._add_json(root_id, f'[{index}]', child, tags)
        if entry.details.strip():
            try:
                details = json.loads(entry.details)
            except json.JSONDecodeError as error:
                child = self._insert(root_id, f'Invalid JSON: {error.msg}', tags=('error',))
                self._insert(child, entry.details, tags=('error',))
            else:
                details = _json_container(details)
                if isinstance(details, dict):
                    for key, child in details.items():
                        self._add_json(root_id, str(key), child, tags)
                elif isinstance(details, list):
                    for index, child in enumerate(details):
                        self._add_json(root_id, f'[{index}]', child, tags)
                elif details is not None and details != '':
                    self._insert(root_id, json.dumps(details, ensure_ascii=False), tags=tags)
        self._entry_levels[root_id] = level
        self._entries[root_id] = entry
        if not self._level_enabled(level):
            self.tree.detach(root_id)
        return root_id

    def _level_enabled(self, level: str) -> bool:
        return level in self.levels and self.levels[level].get()

    def _filter_levels(self):
        for item, level in self._entry_levels.items():
            if self._level_enabled(level):
                self.tree.move(item, '', 'end')
            else:
                self.tree.detach(item)

    def _insert(self, parent: str, text: str, values=('',) * 7, tags=()) -> str:
        item = self.tree.insert(parent, 'end', text=text, values=(*values, text),
                                tags=tags, open=self.expand_new)
        self._update_marker(item)
        if parent:
            self._update_marker(parent)
        return item

    def _update_marker(self, item: str, expanded: bool | None = None):
        prefix = self._prefix(item, expanded)
        text = self.tree.item(item, 'text')
        lines = self._wrap_lines(item) if item in self._wrapped else None
        display = lines[0] if lines else self._ellipsize(item, text)
        values = list(self.tree.item(item, 'values'))
        values[-1] = prefix + display
        self.tree.item(item, values=values)

    def _prefix(self, item: str, expanded: bool | None = None) -> str:
        depth = 0
        parent = self.tree.parent(item)
        while parent:
            if parent not in self._continuations:
                depth += 1
            parent = self.tree.parent(parent)
        children = self._children(item)
        opened = self._is_open(item) if expanded is None else expanded
        marker = ('▾ ' if opened else '▸ ') if children else '  '
        indent = '    ' * depth
        limit = max(0, self.tree.column('message', 'width')
                    - self._font.measure(marker + '…') - 8)
        return indent[:self._fit(indent, limit)] + marker

    def _children(self, item: str) -> tuple[str, ...]:
        parent = self._wrapped[item][-1] if item in self._wrapped else item
        return self.tree.get_children(parent)

    def _is_open(self, item: str) -> bool:
        target = self._wrapped[item][-1] if item in self._wrapped else item
        return bool(self.tree.item(target, 'open'))

    def _set_open(self, item: str, expanded: bool):
        target = self._wrapped[item][-1] if item in self._wrapped else item
        self.tree.item(target, open=expanded)
        self._update_marker(item)

    def _available_width(self, item: str) -> int:
        return max(1, self.tree.column('message', 'width') - self._font.measure(self._prefix(item)) - 8)

    def _fit(self, text: str, width: int, start: int = 0) -> int:
        remaining = len(text) - start
        high = min(32, remaining)
        while high < remaining and self._font.measure(text[start:start + high]) <= width:
            high = min(high * 2, remaining)
        low = 0
        while low < high:
            middle = (low + high + 1) // 2
            if self._font.measure(text[start:start + middle]) <= width:
                low = middle
            else:
                high = middle - 1
        return low

    def _ellipsize(self, item: str, text: str) -> str:
        line = text.split('\n', 1)[0]
        width = self._available_width(item)
        if line == text and self._font.measure(line) <= width:
            return text
        count = self._fit(line, max(0, width - self._font.measure('…')))
        return line[:count] + '…'

    def _wrap_lines(self, item: str) -> list[str]:
        width = self._available_width(item)
        lines = []
        for paragraph in self.tree.item(item, 'text').split('\n'):
            if not paragraph:
                lines.append('')
                continue
            start = 0
            while start < len(paragraph):
                count = max(1, self._fit(paragraph, width, start))
                end = start + count
                if end < len(paragraph):
                    space = max(paragraph.rfind(' ', start, end),
                                paragraph.rfind('\t', start, end))
                    if space > start:
                        end = space + 1
                lines.append(paragraph[start:end])
                start = end
        return lines

    def _unwrap(self, item: str):
        rows = self._wrapped.pop(item)
        opened = bool(self.tree.item(rows[-1], 'open'))
        for child in self.tree.get_children(rows[-1]):
            self.tree.move(child, item, 'end')
        for row in rows:
            del self._continuations[row]
        self.tree.delete(rows[0])
        self.tree.item(item, open=opened)
        self._update_marker(item)

    def _wrap(self, item: str):
        lines = self._wrap_lines(item)
        if len(lines) < 2:
            return
        children = self.tree.get_children(item)
        opened = bool(self.tree.item(item, 'open'))
        tags = self.tree.item(item, 'tags')
        prefix = self._prefix(item)
        continuation_prefix = prefix[:-2] + '  '
        rows = []
        parent = item
        for line in lines[1:]:
            row = self.tree.insert(parent, 0, text=line, values=('',) * 7 + (continuation_prefix + line,),
                                   tags=tags, open=True)
            rows.append(row)
            self._continuations[row] = item
            parent = row
        for child in children:
            self.tree.move(child, parent, 'end')
        self.tree.item(item, open=True)
        self.tree.item(parent, open=opened)
        self._wrapped[item] = rows
        self._update_marker(item)

    def _forget_wrapped(self, item: str):
        stack = [item]
        while stack:
            current = stack.pop()
            stack.extend(self._children(current))
            for row in self._wrapped.pop(current, []):
                del self._continuations[row]

    def _schedule_resize(self, event):
        if event.widget is not self.tree:
            return
        if not self._resize_pending:
            self._resize_pending = True
            self.root.after_idle(self._resize)

    def _resize(self):
        self._resize_pending = False
        width = self.tree.column('message', 'width')
        if width == self._message_width:
            return
        self._message_width = width
        stack = list(self._entry_levels)
        while stack:
            item = stack.pop()
            stack.extend(self._children(item))
            if item in self._wrapped:
                self._unwrap(item)
                self._wrap(item)
            self._update_marker(item)

    def _add_json(self, parent: str, label: str, value, tags: tuple[str, ...]):
        value = _json_container(value)
        if isinstance(value, dict) and value:
            item = self._insert(parent, label, tags=tags)
            for key, child in value.items():
                self._add_json(item, str(key), child, tags)
        elif isinstance(value, list) and value:
            item = self._insert(parent, label, tags=tags)
            for index, child in enumerate(value):
                self._add_json(item, f'[{index}]', child, tags)
        else:
            text = json.dumps(value, ensure_ascii=False)
            self._insert(parent, f'{label}: {text}', tags=tags)

    def _click(self, event):
        if self.tree.identify_region(event.x, event.y) not in ('cell', 'tree'):
            return None
        item = self.tree.identify_row(event.y)
        if item in self._continuations:
            item = self._continuations[item]
        if item:
            bbox = self.tree.bbox(item, 'message')
            in_message = self.tree.identify_column(event.x) == '#8'
            prefix = self._prefix(item)
            marker_end = bbox[0] + self._font.measure(prefix) + 4 if bbox else 0
            if in_message and event.x >= marker_end and (
                item in self._wrapped or self._ellipsize(item, self.tree.item(item, 'text'))
                != self.tree.item(item, 'text')
            ):
                if item in self._wrapped:
                    self._unwrap(item)
                else:
                    self._wrap(item)
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.focus_set()
                return 'break'
        if item and self._children(item):
            element = self.tree.identify_element(event.x, event.y)
            if 'indicator' not in element:
                self.tree.selection_set(item)
                self.tree.focus(item)
                self.tree.focus_set()
                self._set_open(item, not self._is_open(item))
                return 'break'
        return None

    def _key_expand(self, event, expanded: bool):
        item = self._continuations.get(event.widget.focus(), event.widget.focus())
        if item in self._wrapped:
            if self._children(item):
                self._set_open(item, expanded)
            return 'break'
        return None

    def _opening(self, event):
        item = event.widget.focus()
        if item:
            self._update_marker(item, expanded=True)

    def _closing(self, event):
        item = event.widget.focus()
        if item:
            self._update_marker(item, expanded=False)

    def set_expanded(self, expanded: bool):
        self.expand_new = expanded
        stack = list(self._entry_levels)
        while stack:
            item = stack.pop()
            self._set_open(item, expanded)
            stack.extend(self._children(item))


def main():
    parser = argparse.ArgumentParser(description='View and follow a CSV log file.')
    parser.add_argument('filename', nargs='?', help='CSV log file to open')
    args = parser.parse_args()
    root = tk.Tk()
    LogTreeViewer(root, args.filename)
    root.mainloop()
