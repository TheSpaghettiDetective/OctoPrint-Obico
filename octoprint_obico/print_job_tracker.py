import re
import logging
import time
import threading
import os
from octoprint.filemanager.analysis import QueueEntry

from .utils import server_request, get_file_metadata, get_file_hash
from .redaction import redacted_traceback
_logger = logging.getLogger('octoprint.plugins.obico')


MAX_GCODE_DOWNLOAD_SECONDS = 30 * 60

class PrintJobTracker:

    def __init__(self):
        self._mutex = threading.RLock()
        self.current_print_ts = -1    # timestamp when current print started, acting as a unique identifier for a print
        self.obico_g_code_file_id = None
        self._file_metadata_cache = None
        self.current_layer_height = None
        self.gcode_downloading_started = None

    def on_event(self, plugin, event, payload):

        def find_obico_g_code_file_id(payload):
            md5_hash = get_file_hash(plugin._file_manager, payload['path'], payload['origin'])
            if not md5_hash:
                return None

            g_code_data = dict(
                filename=payload['name'],
                safe_filename=os.path.basename(payload['path']),
                num_bytes=payload['size'],
                agent_signature='md5:{}'.format(md5_hash),
                url = payload['path']
                )
            resp = server_request('POST', '/api/v1/octo/g_code_files/', plugin, timeout=60, data=g_code_data, headers=plugin.auth_headers())

            return resp.json()['id'] if resp else None

        if event == 'PrintStarted':
            with self._mutex:
                self.current_print_ts = int(time.time())
                self._file_metadata_cache = None

            self.set_obico_g_code_file_id(find_obico_g_code_file_id(payload))

        data = self._collect_status(plugin)

        # One hold of the lock covers: reading the print state into the message, queuing the message, and (when the
        # print has ended) resetting the print state. See _stamp_print_state() for why.
        with self._mutex:
            self._stamp_print_state(data)
            data['event'] = {
                'event_type': event,
                'data': payload
            }
            plugin.send_ws_msg_to_server(data)

            # Unsetting self.current_print_ts should happen after it is captured in payload to make sure last event of a print contains the correct current_print_ts
            if event == 'PrintFailed' or event == 'PrintDone':
                self.current_print_ts = -1
                self.set_obico_g_code_file_id(None)
                self._file_metadata_cache = None
                self.current_layer_height = None

                # First layer AI
                plugin.nozzlecam.on_first_layer = False # catch-all to make sure /nozzle_cam/first_layer_done/ is called in case such as canceled mid first layer.

        return data

    def post_status(self, plugin):
        """
        Build a status message and put it on the queue to the server.

        Every status sent to the server has to go through here (or through on_event()), never through
        status() followed by a separate send. Status messages are built on several threads at once: one
        per M117 display message, the periodic loop, OctoPrint's event thread, and others. If a thread
        reads "not printing", is then held up for a few milliseconds, and queues its message after
        another thread has queued the new print's timestamp, the server ends the print that has just
        started and refuses it from then on ("Ended print is re-surrected!", OBICO-SERVER-ATJ).
        """
        data = self._collect_status(plugin)
        with self._mutex:
            self._stamp_print_state(data)
            plugin.send_ws_msg_to_server(data)
        return data

    def status(self, plugin, status_only=False):
        """A status message that is NOT queued to the server. To send one to the server, use post_status()."""
        data = self._collect_status(plugin, status_only=status_only)
        with self._mutex:
            self._stamp_print_state(data)
        return data

    def _stamp_print_state(self, data):
        """
        Write the print state (current_print_ts and what goes with it) into a status message.

        The caller holds self._mutex, and keeps holding it until the message is on the queue to the
        server. current_print_ts is only ever changed under the same lock, so messages reach the queue
        in the order in which they read it. Keep everything under that lock quick: no network call, no
        file read. Whatever is slow belongs in _collect_status(), which runs before the lock is taken.
        """
        data['current_print_ts'] = self.current_print_ts
        current_file = data.get('status', {}).get('job', {}).get('file')
        if self.get_obico_g_code_file_id() and current_file:
            current_file['obico_g_code_file_id'] = self.get_obico_g_code_file_id()

        # Injecting a 'G-Code Downloading' state so that the client side can treat it as a transition state
        if self.gcode_downloading_started is not None:
            if data.get('status', {}).get('state', {}).get('text') != 'Operational': # It is in an unexpected state. Something has gone wrong
                self.set_gcode_downloading_started(None)
            elif time.time() - self.gcode_downloading_started > MAX_GCODE_DOWNLOAD_SECONDS: # For the edge case that the download thread died without an exception
                self.set_gcode_downloading_started(None)
            else:
                data['status']['state']['text'] = 'G-Code Downloading'
                data['status']['state']['flags']['operational'] = False

    def _collect_status(self, plugin, status_only=False):
        """Everything in a status message except the print state, which _stamp_print_state() adds last."""
        data = {
            'status': plugin._printer.get_current_data()
        }

        # Apparently printers like Prusa throws random temperatures here. This should be consistent with OctoPrint, which only keeps r"^(tool\d+|bed|chamber)$"
        temperatures = {}
        for (k,v) in plugin._printer.get_current_temperatures().items():
            if re.search(r'^(tool\d+|bed|chamber)$', k):
                temperatures[k] = v

        data['status']['temperatures'] = temperatures
        data['status']['_ts'] = int(time.time())
        data['status']['currentLayerHeight'] = self.current_layer_height # use camel-case to be consistent with the existing convention

        data['status']['display_status'] = {'message': plugin.display_status}

        # Backfill progress.filamentUsed from job.filament.tool0.length for new OctoPrint versions
        progress = (data.get('status') or {}).get('progress') or {}
        if progress and 'filamentUsed' not in progress:
            filament_length = ((((data.get('status') or {}).get('job') or {}).get('filament') or {}).get('tool0') or {}).get('length')
            if filament_length is not None:
                progress['filamentUsed'] = filament_length

        if status_only:
            if self._file_metadata_cache:
                data['status']['file_metadata'] = self._file_metadata_cache
            return data

        data['status']['file_metadata'] = self._file_metadata_cache = self.get_file_metadata(plugin, data)

        octo_settings = plugin.octoprint_settings_updater.as_dict()
        if octo_settings:
            data['settings'] = octo_settings

        return data

    def increment_layer_height(self, val):
        with self._mutex:
            self.current_layer_height = val

    def set_obico_g_code_file_id(self, obico_g_code_file_id):
        with self._mutex:
            self.obico_g_code_file_id = obico_g_code_file_id

    def get_obico_g_code_file_id(self):
        with self._mutex:
            return self.obico_g_code_file_id

    def set_gcode_downloading_started(self, timestamp):
        with self._mutex:
            self.gcode_downloading_started = timestamp

    def get_file_metadata(self, plugin, data):
        try:
            current_file = data.get('status', {}).get('job', {}).get('file', {})
            origin = current_file.get('origin')
            path = current_file.get('path')
            if not origin or not path:
                return None

            return plugin._file_manager._storage_managers.get(origin).get_metadata(path) or {}
        except Exception:
            _logger.error('Failed to get file metadata:\n%s', redacted_traceback())
            return None
