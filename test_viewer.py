import csv
import json
import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tree_log_viewer.viewer import CsvTail, LogEntry, LogTreeViewer, main


class CsvTailTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / 'log.csv'
        self.path.touch()
        self.tail = CsvTail(self.path)

    def tearDown(self):
        self.directory.cleanup()

    def write_rows(self, rows, mode='a'):
        with self.path.open(mode, encoding='utf-8', newline='') as file:
            csv.writer(file).writerows(rows)

    def test_header_multiline_json_and_appended_rows(self):
        details = json.dumps({'nested': {'message': 'first\nsecond'}, 'count': 2})
        self.write_rows([
            ['date & time', 'debug print level', 'short message', 'details'],
            ['2026-01-01 10:00', 'info', 'Started, safely', details],
        ])
        update = self.tail.poll()
        self.assertEqual(update.entries, [LogEntry('2026-01-01 10:00', 'info', 'Started, safely', details)])
        self.assertIsNone(update.pending)
        self.assertEqual(self.tail.poll().entries, [])
        self.write_rows([['2026-01-01 10:01', 'ERROR', 'Failed', '{"a": 1}']])
        self.assertEqual(self.tail.poll().entries[0].message, 'Failed')

    def test_new_and_legacy_rows_can_be_followed_together(self):
        self.write_rows([
            ['date', 'time', 'level', 'source node', 'source endpoint',
             'dest node', 'dest endpoint', 'message', 'details'],
            ['2026-01-01', '10:00:00', 'info', 'a', 'out', 'b', 'in', 'Sent', '{"x":1}'],
        ])
        entry = self.tail.poll().entries[0]
        self.assertEqual(entry.date_and_time, ('2026-01-01', '10:00:00'))
        self.assertEqual((entry.source_node, entry.source_endpoint, entry.dest_node, entry.dest_endpoint),
                         ('a', 'out', 'b', 'in'))
        self.assertEqual(entry.message, 'Sent')
        self.write_rows([['2026-01-01 10:01:00', 'warning', 'Legacy', '']])
        legacy = self.tail.poll().entries[0]
        self.assertEqual(legacy.date_and_time, ('2026-01-01', '10:01:00'))
        self.assertEqual((legacy.source_node, legacy.dest_node), ('', ''))
        self.write_rows([['2026-01-01', '10:02:00', 'error', '', '', '', '', 'No route']])
        entry = self.tail.poll().entries[0]
        self.assertEqual((entry.source_node, entry.dest_node, entry.details), ('', '', ''))
        self.write_rows([['Tuesday 27', '10 AM', 'info', '', '', '', '', 'Custom date']])
        self.assertEqual(self.tail.poll().entries[0].date_and_time, ('Tuesday 27', '10 AM'))

    def test_partial_utf8_multiline_and_unterminated_final_record(self):
        prefix = 'time,info,"café\n'.encode('utf-8')
        split_at = prefix.index(b'\xc3') + 1
        self.path.write_bytes(prefix[:split_at])
        self.assertEqual(self.tail.poll().pending.message, 'Incomplete CSV record')
        with self.path.open('ab') as file:
            file.write(prefix[split_at:])
        self.assertEqual(self.tail.poll().pending.message, 'Incomplete CSV record')
        with self.path.open('ab') as file:
            file.write(b'world","{""x"":1}"')
        update = self.tail.poll()
        self.assertEqual(update.entries, [])
        self.assertEqual(update.pending, LogEntry('time', 'info', 'café\nworld', '{"x":1}'))
        with self.path.open('ab') as file:
            file.write(b'\n')
        update = self.tail.poll()
        self.assertEqual(update.entries, [LogEntry('time', 'info', 'café\nworld', '{"x":1}')])
        self.assertIsNone(update.pending)

    def test_truncation_and_file_replacement_restart_reader(self):
        self.write_rows([['timestamp', 'level', 'message', 'details'], ['long timestamp', 'info', 'first', '']])
        self.assertEqual(self.tail.poll().entries[0].message, 'first')
        self.write_rows([['t', 'warning', 'second']], mode='w')
        update = self.tail.poll()
        self.assertTrue(update.reset)
        self.assertEqual(update.entries[0].message, 'second')
        replacement = self.path.with_name('replacement.csv')
        replacement.write_text('t,error,third,\n', encoding='utf-8')
        os.replace(replacement, self.path)
        update = self.tail.poll()
        self.assertTrue(update.reset)
        self.assertEqual(update.entries[0].message, 'third')

    def test_malformed_csv_is_visible_and_following_rows_are_read(self):
        self.path.write_text('t,info,too,many,columns\nt,error,valid,\n', encoding='utf-8')
        update = self.tail.poll()
        self.assertEqual(update.entries[0].level, 'error')
        self.assertIn('expected 3 or 4 columns', update.entries[0].message)
        self.assertEqual(update.entries[1].message, 'valid')

    def test_large_quoted_record_is_not_committed_before_all_chunks_arrive(self):
        details = json.dumps({'text': 'x' * 150000})
        self.write_rows([['time', 'info', 'Large', details]])
        entries = []
        while True:
            update = self.tail.poll()
            entries.extend(update.entries)
            self.assertIsNone(update.pending)
            if not update.more:
                break
        self.assertEqual(entries, [LogEntry('time', 'info', 'Large', details)])

    def test_invalid_utf8_is_reported_without_consuming_bytes(self):
        self.path.write_bytes(b't,info,bad,\xff\n')
        with self.assertRaises(UnicodeDecodeError):
            self.tail.poll()
        self.assertEqual(self.tail.offset, 0)
        self.path.write_bytes(b't,info,good,\n')
        self.assertEqual(self.tail.poll().entries[0].message, 'good')


class ViewerTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f'Tk display unavailable: {error}')
        self.after = patch.object(self.root, 'after')
        self.after.start()
        self.viewer = LogTreeViewer(self.root)
        self.root.update()

    def tearDown(self):
        self.after.stop()
        self.root.destroy()

    def test_clear_log_keeps_file_and_tails_new_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log.csv'
            pending_text = 'Pending ' + 'x' * 500
            original = f'time,debug,hidden,\ntime,info,{pending_text}'
            path.write_text(original, encoding='utf-8')
            self.viewer.select_file(str(path))
            self.viewer.levels['debug'].set(False)
            self.viewer._poll()
            pending = self.viewer.pending_id
            self.viewer._wrap(pending)
            self.assertIn(pending, self.viewer._wrapped)
            menu = self.root.nametowidget(self.root['menu'])
            view_menu = menu.nametowidget(menu.entrycget('View', 'menu'))
            view_menu.invoke('Clear Log')
            self.assertEqual(path.read_text(encoding='utf-8'), original)
            self.assertFalse(self.viewer._entry_levels)
            self.assertFalse(self.viewer._entries)
            self.assertFalse(self.viewer._wrapped)
            self.assertFalse(self.viewer._continuations)
            self.assertFalse(self.viewer.tree.exists(pending))
            self.viewer._poll()
            self.assertEqual(self.viewer.tree.get_children(), ())
            with path.open('a', encoding='utf-8') as file:
                file.write(' complete,\n')
            self.viewer._poll()
            items = self.viewer.tree.get_children()
            self.assertEqual(len(items), 1)
            self.assertEqual(self.viewer.tree.item(items[0], 'text'), pending_text + ' complete')
            self.viewer.levels['debug'].set(True)
            self.viewer._filter_levels()
            self.assertEqual(self.viewer.tree.get_children(), items)

    def test_always_scroll_option_follows_new_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log.csv'
            path.write_text(''.join(f'time,info,Entry {index},\n' for index in range(150)), encoding='utf-8')
            self.viewer.select_file(str(path))
            self.viewer._poll()
            self.root.update()
            self.viewer.tree.yview_moveto(0)
            self.root.update()
            menu = self.root.nametowidget(self.root['menu'])
            view_menu = menu.nametowidget(menu.entrycget('View', 'menu'))
            self.assertEqual(view_menu.type('Always Scroll to Bottom'), 'checkbutton')
            self.assertFalse(self.viewer.auto_scroll.get())
            with path.open('a', encoding='utf-8') as file:
                file.write('time,info,First new entry,\n')
            self.viewer._poll()
            self.root.update()
            self.assertLess(self.viewer.tree.yview()[1], 0.99)
            view_menu.invoke('Always Scroll to Bottom')
            with path.open('a', encoding='utf-8') as file:
                file.write('time,info,Second new entry,\n')
            self.viewer._poll()
            self.root.update()
            self.assertGreaterEqual(self.viewer.tree.yview()[1], 0.999)
            self.viewer.tree.yview_moveto(0)
            self.viewer._poll()
            self.root.update()
            self.assertLess(self.viewer.tree.yview()[1], 0.99)

    def test_copy_menu_and_shortcut_use_full_selected_contents(self):
        text = 'long message ' * 100
        details = '{"nested":{"value":"secret"}}'
        item = self.viewer.add_entry(LogEntry('time', 'info', text, details))
        child = self.viewer.tree.get_children(item)[0]
        self.root.update()
        self.viewer._wrap(item)
        continuation = self.viewer._wrapped[item][0]
        self.viewer.tree.selection_set(continuation)
        self.viewer.tree.focus(continuation)
        self.viewer.tree.focus_force()
        self.root.update()
        menu = self.root.nametowidget(self.root['menu'])
        edit_menu = menu.nametowidget(menu.entrycget('Edit', 'menu'))
        with (patch.object(self.root, 'clipboard_clear') as clear,
              patch.object(self.root, 'clipboard_append') as append):
            self.viewer.tree.event_generate('<Control-c>')
            self.root.update()
            append.assert_called_with(text)
            self.assertTrue(clear.called)
            self.viewer.tree.selection_set(child)
            edit_menu.invoke('Copy Selected Text')
            append.assert_called_with('nested')
            edit_menu.invoke('Copy Message')
            append.assert_called_with(text)
            edit_menu.invoke('Copy Details')
            append.assert_called_with(details)
            self.viewer.tree.selection_remove(child)
            append.reset_mock()
            edit_menu.invoke('Copy Selected Text')
            append.assert_not_called()

    def test_heading_click_does_not_expand_row_below(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', 'Expandable', '{"child":1}'))
        self.root.update()
        x, y, width, _ = self.viewer.tree.bbox(item, 'message')
        heading_y = y - 5
        self.assertIn(self.viewer.tree.identify_region(x + width // 2, heading_y), ('heading', 'separator'))
        with patch.object(self.viewer.tree, 'identify_row', return_value=item):
            self.viewer.tree.event_generate('<Button-1>', x=x + width // 2, y=heading_y)
            self.root.update()
        self.assertFalse(self.viewer._is_open(item))
        self.assertNotIn(item, self.viewer._wrapped)

    def test_view_level_checkboxes_filter_existing_and_new_entries(self):
        menu = self.root.nametowidget(self.root['menu'])
        view_menu = menu.nametowidget(menu.entrycget('View', 'menu'))
        for level in ('Debug', 'Info', 'Warning', 'Error'):
            self.assertEqual(view_menu.type(level), 'checkbutton')
            self.assertTrue(self.viewer.levels[level.lower()].get())

        entries = [
            self.viewer.add_entry(LogEntry('time', level, level, '{"nested":1}'))
            for level in ('DEBUG', 'info', 'Warning', 'ERROR')
        ]
        self.viewer._set_open(entries[0], True)
        view_menu.invoke('Debug')
        view_menu.invoke('Error')
        new_debug = self.viewer.add_entry(LogEntry('time', 'debug', 'new debug'))
        new_info = self.viewer.add_entry(LogEntry('time', 'INFO', 'new info'))
        self.viewer.add_entry(LogEntry('time', 'trace', 'unknown level'))
        self.assertEqual(self.viewer.tree.get_children(), (entries[1], entries[2], new_info))

        view_menu.invoke('Info')
        view_menu.invoke('Warning')
        self.assertEqual(self.viewer.tree.get_children(), ())
        view_menu.invoke('Info')
        view_menu.invoke('Warning')
        view_menu.invoke('Error')
        view_menu.invoke('Debug')
        self.assertEqual(self.viewer.tree.get_children(), (*entries, new_debug, new_info))
        self.assertTrue(self.viewer._is_open(entries[0]))
        self.assertEqual(self.viewer.tree.item(entries[3], 'tags'), ('error',))

    def test_hidden_wrapped_entry_reflows_and_expands(self):
        item = self.viewer.add_entry(LogEntry('time', 'debug', 'long message ' * 100, '{"child":1}'))
        child = self.viewer.tree.get_children(item)[0]
        self.root.update()
        self.viewer._wrap(item)
        self.viewer.levels['debug'].set(False)
        self.viewer._filter_levels()
        self.viewer.tree.column('message', width=200)
        self.viewer._resize()
        self.viewer.set_expanded(True)
        self.viewer.levels['debug'].set(True)
        self.viewer._filter_levels()
        self.assertIn(item, self.viewer._wrapped)
        self.assertEqual(self.viewer._children(item), (child,))
        self.assertTrue(self.viewer._is_open(item))
        self.assertTrue(all(self.viewer._font.measure(self.viewer.tree.item(row, 'values')[-1])
                            <= self.viewer.tree.column('message', 'width') - 8
                            for row in self.viewer._wrapped[item]))

    def test_hidden_pending_entry_and_file_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log.csv'
            path.write_text('time,DEBUG,Pending', encoding='utf-8')
            self.viewer.select_file(str(path))
            self.viewer.levels['debug'].set(False)
            self.viewer._filter_levels()
            self.viewer._poll()
            pending = self.viewer.pending_id
            self.assertIsNotNone(pending)
            self.assertEqual(self.viewer.tree.get_children(), ())
            with path.open('a', encoding='utf-8') as file:
                file.write(' message,\n')
            self.viewer._poll()
            self.assertFalse(self.viewer.tree.exists(pending))
            self.assertEqual(self.viewer.tree.get_children(), ())
            self.viewer.levels['debug'].set(True)
            self.viewer._filter_levels()
            items = self.viewer.tree.get_children()
            self.assertEqual(len(items), 1)
            self.assertEqual(self.viewer.tree.item(items[0], 'text'), 'Pending message')

            self.viewer.levels['debug'].set(False)
            self.viewer._filter_levels()
            self.viewer.select_file(str(path))
            self.assertFalse(self.viewer.tree.exists(items[0]))
            self.viewer._poll()
            self.assertEqual(self.viewer.tree.get_children(), ())
            self.viewer.levels['debug'].set(True)
            self.viewer._filter_levels()
            self.assertEqual(len(self.viewer.tree.get_children()), 1)

    def test_json_tree_error_color_click_and_expand_all(self):
        item = self.viewer.add_entry(LogEntry(
            '2026-01-01T10:00:00', 'ERROR', 'Failure', '{"nested":{"values":[1,{"ok":true}]}}',
            'source', 'out', 'dest', 'in',
        ))
        self.assertEqual(self.viewer.tree.item(item, 'tags'), ('error',))
        self.assertEqual(self.viewer.tree['columns'], (
            'date', 'time', 'level', 'source_node', 'source_endpoint', 'dest_node', 'dest_endpoint', 'message',
        ))
        self.assertEqual(self.viewer.tree.item(item, 'values')[:7],
                         ('2026-01-01', '10:00:00', 'ERROR', 'source', 'out', 'dest', 'in'))
        nested = self.viewer.tree.get_children(item)[0]
        self.assertEqual(self.viewer.tree.item(nested, 'text'), 'nested')
        values = self.viewer.tree.get_children(nested)[0]
        self.assertEqual(self.viewer.tree.item(values, 'text'), 'values')
        self.root.update()
        self.assertEqual(self.viewer.tree.bbox(nested), '')
        bbox = self.viewer.tree.bbox(item, 'message')
        self.assertGreater(bbox[0], self.viewer.tree.bbox(item, 'date')[0])
        self.viewer.tree.event_generate('<Button-1>', x=bbox[0] + 100, y=bbox[1] + 3)
        self.root.update()
        self.assertTrue(self.viewer.tree.item(item, 'open'))
        self.assertTrue(self.viewer.tree.bbox(nested))
        self.viewer.set_expanded(True)
        self.assertTrue(self.viewer.tree.item(values, 'open'))
        self.viewer.set_expanded(False)
        self.assertFalse(self.viewer.tree.item(item, 'open'))
        self.assertFalse(self.viewer.tree.item(values, 'open'))

    def test_empty_details_have_no_expandable_children(self):
        for details in ('', '   ', '{}', '[]', 'null', '""'):
            with self.subTest(details=details):
                item = self.viewer.add_entry(LogEntry('time', 'info', 'No details', details))
                self.assertEqual(self.viewer.tree.get_children(item), ())
                self.assertNotIn('▸', self.viewer.tree.item(item, 'values')[-1])

    def test_array_details_appear_directly_under_message(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', 'Array', '[{"x":1},2]'))
        children = self.viewer.tree.get_children(item)
        self.assertEqual([self.viewer.tree.item(child, 'text') for child in children], ['[0]', '[1]: 2'])

    def test_json_message_expands_alongside_details(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', '{"payload":[1,2]}', '{"source":"test"}'))
        children = self.viewer.tree.get_children(item)
        self.assertEqual([self.viewer.tree.item(child, 'text') for child in children],
                         ['payload', 'source: "test"'])
        self.assertEqual([self.viewer.tree.item(child, 'text')
                          for child in self.viewer.tree.get_children(children[0])],
                         ['[0]: 1', '[1]: 2'])

    def test_json_strings_nested_in_details_expand(self):
        details = json.dumps({'data': ['{"nested":[1,{"ok":true}]}', '[1,2]', '{broken', 'ordinary']})
        item = self.viewer.add_entry(LogEntry('time', 'info', 'Message', details))
        data = self.viewer.tree.get_children(item)[0]
        encoded_object, encoded_array, invalid, ordinary = self.viewer.tree.get_children(data)
        self.assertEqual(self.viewer.tree.item(encoded_object, 'text'), '[0]')
        nested = self.viewer.tree.get_children(encoded_object)[0]
        self.assertEqual(self.viewer.tree.item(nested, 'text'), 'nested')
        self.assertEqual(len(self.viewer.tree.get_children(nested)), 2)
        self.assertEqual(self.viewer.tree.item(encoded_array, 'text'), '[1]')
        self.assertEqual(len(self.viewer.tree.get_children(encoded_array)), 2)
        self.assertEqual(self.viewer.tree.item(invalid, 'text'), '[2]: "{broken"')
        self.assertEqual(self.viewer.tree.item(ordinary, 'text'), '[3]: "ordinary"')

    def test_json_array_message_and_encoded_details_expand(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', '[1,2]', json.dumps('{"key":"value"}')))
        children = self.viewer.tree.get_children(item)
        self.assertEqual([self.viewer.tree.item(child, 'text') for child in children],
                         ['[0]: 1', '[1]: 2', 'key: "value"'])

    def test_empty_json_message_does_not_expand(self):
        for message in ('{}', '[]'):
            with self.subTest(message=message):
                item = self.viewer.add_entry(LogEntry('time', 'info', message))
                self.assertEqual(self.viewer.tree.get_children(item), ())

    def test_long_message_click_wraps_and_restores_ellipsis(self):
        text = 'a long message with several words ' * 50
        item = self.viewer.add_entry(LogEntry('time', 'info', text))
        self.root.update()
        displayed = self.viewer.tree.item(item, 'values')[-1]
        self.assertTrue(displayed.endswith('…'))
        self.assertLessEqual(self.viewer._font.measure(displayed),
                             self.viewer.tree.column('message', 'width') - 8)
        self.assertEqual(self.viewer.tree.get_children(item), ())
        bbox = self.viewer.tree.bbox(item, 'message')
        self.viewer.tree.event_generate('<Button-1>', x=bbox[0] + 100, y=bbox[1] + 3)
        self.root.update()
        rows = self.viewer._wrapped[item]
        self.assertGreater(len(rows), 1)
        rendered = [self.viewer.tree.item(item, 'values')[-1].removeprefix(self.viewer._prefix(item))]
        rendered.extend(self.viewer.tree.item(row, 'text') for row in rows)
        self.assertEqual(''.join(rendered), text)
        self.assertFalse(self.viewer._children(item))
        self.assertNotIn('▸', self.viewer.tree.item(item, 'values')[-1])
        continuation_bbox = self.viewer.tree.bbox(rows[0], 'message')
        self.viewer.tree.event_generate('<Button-1>', x=continuation_bbox[0] + 100,
                                        y=continuation_bbox[1] + 3)
        self.root.update()
        self.assertNotIn(item, self.viewer._wrapped)
        self.assertEqual(self.viewer.tree.get_children(item), ())
        self.assertTrue(self.viewer.tree.item(item, 'values')[-1].endswith('…'))

    def test_wrapping_preserves_json_expansion_and_reflows_on_resize(self):
        text = 'long message ' * 50
        item = self.viewer.add_entry(LogEntry('time', 'error', text, '{"child":{"value":1}}'))
        child = self.viewer.tree.get_children(item)[0]
        self.root.update()
        bbox = self.viewer.tree.bbox(item, 'message')
        self.viewer.tree.event_generate('<Button-1>', x=bbox[0] + 100, y=bbox[1] + 3)
        self.root.update()
        self.assertFalse(self.viewer._is_open(item))
        self.assertEqual(self.viewer._children(item), (child,))
        self.assertEqual(self.viewer.tree.bbox(child), '')
        self.viewer.tree.event_generate('<Button-1>', x=bbox[0] + 5, y=bbox[1] + 3)
        self.root.update()
        self.assertTrue(self.viewer._is_open(item))
        self.assertTrue(self.viewer.tree.bbox(child))
        self.assertEqual(self.viewer.tree.item(self.viewer._wrapped[item][0], 'tags'), ('error',))
        self.viewer.tree.column('message', width=200)
        self.viewer._resize()
        self.assertTrue(self.viewer._is_open(item))
        self.assertEqual(self.viewer._children(item), (child,))
        self.assertTrue(all(self.viewer._font.measure(self.viewer.tree.item(row, 'values')[-1])
                            <= self.viewer.tree.column('message', 'width') - 8
                            for row in self.viewer._wrapped[item]))
        self.viewer.set_expanded(False)
        self.assertFalse(self.viewer._is_open(item))
        self.viewer.set_expanded(True)
        self.assertTrue(self.viewer._is_open(item))
        self.viewer._unwrap(item)
        self.assertTrue(self.viewer.tree.item(item, 'open'))
        self.assertEqual(self.viewer.tree.get_children(item), (child,))

    def test_long_nested_detail_and_multiline_message(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', 'First line\nsecond line',
                                             json.dumps({'value': 'wide ' * 100})))
        child = self.viewer.tree.get_children(item)[0]
        self.root.update()
        self.assertTrue(self.viewer.tree.item(item, 'values')[-1].endswith('…'))
        self.viewer._set_open(item, True)
        self.viewer._wrap(child)
        self.assertIn(child, self.viewer._wrapped)
        self.assertEqual(self.viewer._children(child), ())
        self.viewer._forget_wrapped(item)
        self.viewer.tree.delete(item)
        self.assertFalse(self.viewer._wrapped)
        self.assertFalse(self.viewer._continuations)

    def test_nested_wrapped_rows_survive_parent_reflow(self):
        item = self.viewer.add_entry(LogEntry('time', 'info', 'parent ' * 100,
                                             json.dumps({'value': 'x' * 1000})))
        child = self.viewer.tree.get_children(item)[0]
        self.root.update()
        self.viewer._wrap(item)
        self.viewer._set_open(item, True)
        self.viewer._wrap(child)
        self.viewer.tree.column('message', width=200)
        self.viewer._resize()
        self.assertIn(item, self.viewer._wrapped)
        self.assertIn(child, self.viewer._wrapped)
        self.assertEqual(self.viewer._children(item), (child,))
        self.viewer._unwrap(item)
        self.assertEqual(self.viewer.tree.get_children(item), (child,))
        self.assertIn(child, self.viewer._wrapped)
        self.viewer._forget_wrapped(item)
        self.viewer.tree.delete(item)
        self.assertFalse(self.viewer._wrapped)
        self.assertFalse(self.viewer._continuations)

    def test_invalid_json_and_file_selection(self):
        self.assertEqual(self.root.title(), 'Tree Log Viewer')
        item = self.viewer.add_entry(LogEntry('time', 'info', 'Message', '{broken'))
        child = self.viewer.tree.get_children(item)[0]
        self.assertIn('Invalid JSON', self.viewer.tree.item(child, 'text'))
        self.assertEqual(self.viewer.tree.item(child, 'tags'), ('error',))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log.csv'
            path.write_text('time,info,Selected,\n', encoding='utf-8')
            with patch('tree_log_viewer.viewer.filedialog.askopenfilename', return_value=str(path)):
                self.viewer.open_file()
            self.assertEqual(self.root.title(), f'Tree Log Viewer - {path}')
            self.viewer._poll()
            self.assertEqual(self.viewer.tree.item(self.viewer.tree.get_children()[0], 'text'), 'Selected')

    def test_pending_row_is_replaced_when_more_data_arrives(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'log.csv'
            path.write_text('time,info,First', encoding='utf-8')
            self.viewer.select_file(str(path))
            self.viewer._poll()
            self.assertEqual(len(self.viewer.tree.get_children()), 1)
            with path.open('a', encoding='utf-8') as file:
                file.write(' message,\n')
            self.viewer._poll()
            items = self.viewer.tree.get_children()
            self.assertEqual(len(items), 1)
            self.assertEqual(self.viewer.tree.item(items[0], 'text'), 'First message')


class CommandLineTests(unittest.TestCase):
    def test_filename_is_passed_to_viewer(self):
        root = Mock()
        with (
            patch('sys.argv', ['tree_log_viewer', 'example.csv']),
            patch('tree_log_viewer.viewer.tk.Tk', return_value=root),
            patch('tree_log_viewer.viewer.LogTreeViewer') as viewer,
        ):
            main()
        viewer.assert_called_once_with(root, 'example.csv')
        root.mainloop.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
