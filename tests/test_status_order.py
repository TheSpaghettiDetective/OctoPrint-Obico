"""
Status messages must reach the queue to the server in the order in which they read the print state.

The plugin builds status messages on several threads at once (one per M117 display message, the periodic
loop, OctoPrint's event thread, ...). Before this was enforced, a thread that had read "not printing"
could be held up for a few milliseconds and queue its message after another thread had queued the new
print's timestamp. The server then ended the print that had just started and refused it from then on
("Ended print is re-surrected!", OBICO-SERVER-ATJ).

Each test holds one thread up at the slowest step of building a status (reading the file's metadata)
while the print state changes on another thread, which is the order that went wrong on real printers.
"""
import itertools
import threading
import unittest
from unittest import mock

from octoprint_obico import print_job_tracker
from octoprint_obico.print_job_tracker import PrintJobTracker

NOT_PRINTING = -1
PAYLOAD = {'name': 'a.gcode', 'path': 'a.gcode', 'origin': 'local', 'size': 1}


class FakeStorage:
    """Stands in for OctoPrint's file storage. Can hold one caller up inside get_metadata()."""

    def __init__(self):
        self.hold_next_call = False
        self.held = threading.Event()
        self.release = threading.Event()
        self.fail_next_call = False

    def get_metadata(self, path):
        if self.fail_next_call:
            self.fail_next_call = False
            raise RuntimeError('metadata unavailable')
        if self.hold_next_call:
            self.hold_next_call = False
            self.held.set()
            self.release.wait(5)
        return {}


class FakePlugin:
    """The parts of the plugin that PrintJobTracker touches. Records what is queued to the server."""

    def __init__(self):
        self.sent = []
        self.display_status = None
        self.storage = FakeStorage()
        self._printer = mock.Mock()
        self._printer.get_current_data.side_effect = lambda: {
            'state': {'text': 'Printing', 'flags': {}},
            'job': {'file': {'origin': 'local', 'path': 'a.gcode'}},
            'progress': {},
        }
        self._printer.get_current_temperatures.return_value = {}
        self._file_manager = mock.Mock()
        self._file_manager._storage_managers = {'local': self.storage}
        self.octoprint_settings_updater = mock.Mock()
        self.octoprint_settings_updater.as_dict.return_value = None
        self.nozzlecam = mock.Mock()

    def send_ws_msg_to_server(self, data, as_binary=False):
        self.sent.append(data)

    def sent_print_ts(self):
        return [msg['current_print_ts'] for msg in self.sent]

    def sent_events(self):
        return [msg.get('event', {}).get('event_type') for msg in self.sent]


class StatusOrderTestCase(unittest.TestCase):

    def setUp(self):
        self.plugin = FakePlugin()
        self.tracker = PrintJobTracker()
        patcher = mock.patch.object(print_job_tracker, 'get_file_hash', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post_status_held_up_while(self, change_print_state):
        """Start a status on another thread, hold it up mid-build, run change_print_state, then let it finish."""
        self.plugin.storage.hold_next_call = True
        slow_status = threading.Thread(target=self.tracker.post_status, args=(self.plugin,))
        slow_status.start()
        self.assertTrue(self.plugin.storage.held.wait(5), 'the status thread never reached the file metadata step')

        change_print_state()

        self.plugin.storage.release.set()
        slow_status.join(5)
        self.assertFalse(slow_status.is_alive())

    def test_status_held_up_across_print_start_does_not_say_not_printing_afterwards(self):
        self.post_status_held_up_while(
            lambda: self.tracker.on_event(self.plugin, 'PrintStarted', PAYLOAD))

        print_ts = self.tracker.current_print_ts
        self.assertNotEqual(print_ts, NOT_PRINTING)
        self.assertEqual(self.plugin.sent_events(), ['PrintStarted', None])
        # The held-up status is queued after the PrintStarted message, so it must not carry "not printing".
        self.assertEqual(self.plugin.sent_print_ts(), [print_ts, print_ts])

    def test_status_held_up_across_print_end_does_not_bring_the_print_back(self):
        self.tracker.on_event(self.plugin, 'PrintStarted', PAYLOAD)
        print_ts = self.tracker.current_print_ts
        self.plugin.sent.clear()

        self.post_status_held_up_while(
            lambda: self.tracker.on_event(self.plugin, 'PrintDone', PAYLOAD))

        self.assertEqual(self.plugin.sent_events(), ['PrintDone', None])
        # The last message of a print carries its timestamp; whatever is queued after it says "not printing".
        self.assertEqual(self.plugin.sent_print_ts(), [print_ts, NOT_PRINTING])

    def test_print_state_never_goes_back_under_many_concurrent_statuses(self):
        # The print timestamp is the clock in whole seconds, so give each print in this test its own second.
        clock = itertools.count(1000)
        with mock.patch.object(print_job_tracker.time, 'time', side_effect=lambda: next(clock)):
            stop = threading.Event()

            def keep_posting():
                while not stop.is_set():
                    self.tracker.post_status(self.plugin)

            posters = [threading.Thread(target=keep_posting) for _ in range(8)]
            for poster in posters:
                poster.start()
            try:
                for _ in range(50):
                    self.tracker.on_event(self.plugin, 'PrintStarted', PAYLOAD)
                    self.tracker.on_event(self.plugin, 'PrintDone', PAYLOAD)
            finally:
                stop.set()
                for poster in posters:
                    poster.join(5)

        # A print's timestamp may show up in plain statuses just before its PrintStarted message (the
        # timestamp is set first, then the file is looked up). From the first message that carries it
        # until its PrintDone message, nothing may say "not printing" or name another print; after its
        # PrintDone message, nothing may carry it again.
        current = NOT_PRINTING
        ended = set()
        for msg in self.plugin.sent:
            print_ts = msg['current_print_ts']
            self.assertNotIn(print_ts, ended, 'an ended print came back')
            if current != NOT_PRINTING:
                self.assertEqual(print_ts, current, 'the print state went back while a print was running')
            current = print_ts
            if msg.get('event', {}).get('event_type') == 'PrintDone':
                ended.add(print_ts)
                current = NOT_PRINTING
        self.assertEqual(len(ended), 50)

    def test_a_status_that_fails_does_not_stop_later_statuses(self):
        # get_file_metadata() swallows storage errors, so fail one step earlier, where nothing catches it.
        self.plugin._printer.get_current_temperatures.side_effect = [RuntimeError('printer went away'), {}]
        with self.assertRaises(RuntimeError):
            self.tracker.post_status(self.plugin)

        done = threading.Event()

        def post():
            self.tracker.post_status(self.plugin)
            done.set()

        threading.Thread(target=post).start()
        self.assertTrue(done.wait(5), 'a later status was blocked by the one that failed')
        self.assertEqual(self.plugin.sent_print_ts(), [NOT_PRINTING])

    def test_status_for_the_app_is_not_queued_to_the_server(self):
        self.tracker.on_event(self.plugin, 'PrintStarted', PAYLOAD)
        self.plugin.sent.clear()

        data = self.tracker.status(self.plugin, status_only=True)

        self.assertEqual(data['current_print_ts'], self.tracker.current_print_ts)
        self.assertEqual(self.plugin.sent, [])


if __name__ == '__main__':
    unittest.main()
