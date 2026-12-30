# Tree Log Viewer

Tree Log Viewer is a utility for perusing node/endpoint log data in CSV format.
The details for each row may be expandable in tree format.

Run from the repository root with Python 3.10 or later and Tkinter:

```sh
python3 -m tree_log_viewer [path/to/log.csv]
```

Use **File > Open** to select or change files and **View > Expand All** or
**Collapse All** to control the tree. Click a row or its arrow to expand or
collapse it. New records are followed automatically; scrolling up pauses
automatic scrolling until you return to the bottom.
Enable **View > Always Scroll to Bottom** to follow new entries even while
scrolled up. **View > Clear Log** clears the displayed entries without changing
the file or stopping the tail; unread or newly appended data can still appear.
The **View** menu also filters debug, info, warning, and error entries; all four
levels are enabled initially. Entries with other levels are not displayed.
Long messages and details end in an ellipsis; click their text to toggle word
wrap. For a long expandable entry, click its arrow to expand or collapse JSON.
Use **Edit > Copy Selected Text** (Command+C on macOS, Ctrl+C elsewhere) to copy
the full text of selected rows, including wrapped rows. **Copy Message** and
**Copy Details** copy those original fields for the selected entries; selecting
a nested detail copies from its containing entry.

The UTF-8 CSV has columns in this order: date, time, level, source node,
source endpoint, destination node, destination endpoint, short message, and
optional JSON details. Node and endpoint fields can be empty. A header is
optional. CSV quoting is required for commas, quotes, and newlines in fields.
For example:

```csv
date,time,level,source node,source endpoint,dest node,dest endpoint,message,details
2026-01-01,10:00:00,info,source,out,sink,in,Sent,"{""user"":{""id"":42}}"
2026-01-01,10:00:01,error,source,,,,Failed,"{""reason"":""offline""}"
```

The viewer also reads the earlier four-column format (combined date and time,
level, message, details), including old and new records in the same file.
Empty details do not expand; JSON contents appear directly under the message.
JSON objects and arrays in messages or embedded as strings in details can also
be expanded. Ordinary text and invalid JSON strings remain unchanged.
An unterminated final record is previewed and updated as the file grows.
Malformed CSV or JSON is displayed as an error rather than silently discarded.
File replacement and truncation restart reading while retaining earlier entries.
