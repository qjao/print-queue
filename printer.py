"""The printer, over the local network: its state, light, camera photo and print start.

It needs LAN Only and Developer Mode, which are switched on at the printer's screen. The printer proves who it is with a
certificate from Bambu Lab (bambu-ca.pem), so the access code is never sent to another device.
"""
import copy
import hashlib
import itertools
import json
import re
import socket
import ssl
import struct
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from functools import cache

import paho.mqtt.client as mqtt

from bambu import HERE, shade

BUSY = 'PREPARE', 'SLICING', 'RUNNING', 'PAUSE'
TEXTS = HERE / 'alerts.json'  # what Bambu Lab says about each code of a P3C, and the numbers of the buttons it offers for it
ANSWERS = {2: 'resume', 3: 'resume', 4: 'resume', 12: 'resume', 28: 'resume', 25: 'ignore', 27: 'ignore', 8: 'retry', 9: 'retry', 34: 'retry',
           7: 'done', 11: 'clear'}
LABELS = {'resume': 'Continue', 'ignore': 'Ignore and continue', 'retry': 'Retry', 'done': 'Done', 'clear': 'OK'}
CANCELLED = 0x0300400C  # not an error: someone stopped the print
UNWANTED = {'0500010000030007'}  # messages that nobody needs: no USB drive, but the printer has storage of its own
FANS = {1: 'Part cooling', 2: 'Right side', 3: 'Exhaust', 10: 'Left side'}
SPEEDS = {1: 'Silent', 2: 'Standard', 3: 'Sport', 4: 'Ludicrous'}
HOTTEST = {'nozzle': 300, 'bed': 110}
STAGES = {1: 'Levelling the bed', 2: 'Heating the bed', 3: 'Checking vibration', 4: 'Changing filament', 6: 'Paused: the filament ran out',
          7: 'Heating the nozzle', 8: 'Calibrating the flow', 9: 'Scanning the bed', 10: 'Inspecting the first layer', 11: 'Checking the plate',
          13: 'Homing', 14: 'Cleaning the nozzle', 15: 'Checking the nozzle temperature', 16: 'Paused by you', 17: 'Paused: the front cover fell off',
          20: 'Paused: nozzle temperature problem', 21: 'Paused: bed temperature problem', 22: 'Unloading filament', 23: 'Paused: lost steps',
          24: 'Loading filament', 29: 'Cooling the chamber', 32: 'Paused: filament stuck to the nozzle', 34: 'Paused: first layer problem',
          35: 'Paused: the nozzle is clogged', 39: 'Calibrating the nozzle offset', 47: 'Levelling the bed', 48: 'Levelling the bed',
          49: 'Heating the chamber', 50: 'Adjusting the bed temperature', 51: 'Printing calibration lines'}
RACK = 33  # the unit number of the P3C's own filament rack, the AMS 3P. It has no motor: filament is loaded by hand.


@cache
def meanings():
    return json.loads(TEXTS.read_text('utf-8'))


def merge(old, new):
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(old.get(key), dict):
            merge(old[key], value)
        else:
            old[key] = value


class Printer:
    ports = {'control': 8883, 'files': 6000, 'camera': 322}

    def __init__(self, address, serial, access_code):
        self.address, self.serial, self.code = address, serial, access_code
        self.state, self.answer, self.problem = {}, None, 'The printer has not answered yet.'
        self.lock, self.full = threading.RLock(), threading.Event()
        self.last_busy = time.time()  # what happened on the bed before now is unknown
        self.camera, self.lens = threading.Lock(), threading.Lock()
        self.watch, self.viewers, self.live = threading.Condition(), 0, (b'', 0)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'print-queue-{uuid.uuid4().hex[:8]}')
        self.client.username_pw_set('bblp', access_code)
        self.client.tls_set_context(self.secure())
        self.client.reconnect_delay_set(2, 60)
        self.client.on_socket_open = lambda client, data, connection: self.check(connection)  # before the access code is sent
        self.client.on_connect, self.client.on_disconnect, self.client.on_message = self.connected, self.lost, self.heard
        threading.Thread(target=self.connect, daemon=True).start()

    # Connection

    def secure(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False  # the certificate names the serial number instead: see check()
        context.load_verify_locations(HERE / 'bambu-ca.pem')
        return context

    def check(self, connection):
        name = dict(part[0] for part in connection.getpeercert()['subject']).get('commonName')
        if name != self.serial:
            raise ValueError(f'The device at {self.address} is not your printer. Did its address change?')

    def certificate(self):
        with self.secure().wrap_socket(socket.create_connection((self.address, self.ports['control']), 10)) as connection:
            self.check(connection)
            return connection.getpeercert(True)

    def trusted(self, port):
        """Connect to a port where the printer leaves out part of its proof. It must show the certificate from the control port."""
        known = self.certificate()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        connection = context.wrap_socket(socket.create_connection((self.address, self.ports[port]), 10))
        if connection.getpeercert(True) != known:
            connection.close()
            raise ValueError(f'The device at {self.address} is not your printer.')
        return connection

    def connect(self):
        while True:
            try:
                self.client.connect(self.address, self.ports['control'], keepalive=30)
                return self.client.loop_forever(retry_first_connection=True)
            except (OSError, ValueError) as e:
                self.problem = str(e) if isinstance(e, ValueError) else f'Cannot reach the printer at {self.address}. Is it on?'
                time.sleep(15)

    def connected(self, client, data, flags, reason, properties):
        if reason.is_failure:
            self.problem = 'The printer refused the access code. Copy it again from the printer to config.json.'
            return
        self.problem = ''
        self.last_busy = time.time()  # something may have been printed while there was no connection
        client.subscribe(f'device/{self.serial}/report')
        self.send({'pushing': {'sequence_id': '0', 'command': 'pushall'}})

    def lost(self, client, data, flags, reason, properties):
        self.problem = self.problem or f'Cannot reach the printer at {self.address}. Is it on?'

    def send(self, message):
        self.client.publish(f'device/{self.serial}/request', json.dumps(message), qos=1)

    def heard(self, client, data, message):
        try:
            report = json.loads(message.payload).get('print')
        except ValueError:
            return
        if not isinstance(report, dict):
            return
        if report.get('command') == 'project_file':
            self.answer = report
        elif report.get('command', 'push_status') == 'push_status':
            with self.lock:
                merge(self.state, report)
                if self.state.get('gcode_state') in BUSY:
                    self.last_busy = time.time()
            if len(report) > 30:  # a complete report, not only what changed
                self.full.set()

    def refresh(self):
        """Ask for a complete report and wait for it."""
        limit = time.time() + 10
        while self.problem and time.time() < limit:  # it may still be connecting
            time.sleep(.2)
        self.full.clear()
        if not self.problem:
            self.send({'pushing': {'sequence_id': '0', 'command': 'pushall'}})
        if self.problem or not self.full.wait(10):
            raise ValueError(self.problem or 'The printer does not answer.')

    # State

    def report(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def busy(self):
        return self.report().get('gcode_state') in BUSY

    def check_free(self):
        self.refresh()
        if self.busy():
            raise ValueError('The printer is busy.')

    def current(self, job, name):
        """Whether the printer's report is about this job."""
        report = self.report()
        return str(report.get('subtask_id')) == job or report.get('subtask_name') == name.removesuffix('.gcode.3mf')

    def slots(self):
        """Return the filaments in the printer. One in the rack is only ready once it is loaded into its hotend."""
        report = self.report()
        loaded = {int(nozzle['snow']) for nozzle in report.get('device', {}).get('nozzle', {}).get('info', []) if 'snow' in nozzle}
        found = []
        for unit in report.get('ams', {}).get('ams', []):
            for tray in unit.get('tray', []):
                number, slot = int(unit['id']), int(tray['id'])
                if not tray.get('tray_type') or not tray.get('tray_color') or 4 <= number < 128 and number != RACK:
                    continue
                found.append({
                    'number': 37 + slot if number == RACK else number if number >= 128 else number * 4 + slot,
                    'place': {'ams_id': number, 'slot_id': slot}, 'type': tray['tray_type'], 'colour': shade(tray['tray_color'][:6]),
                    'hex': f"#{tray['tray_color'][:6]}", 'grams': tray.get('remain_g') if int(tray.get('remain', -1)) >= 0 else None,
                    'ready': number != RACK or number << 8 | slot in loaded,
                    # A roll of Bambu Lab has a tag, which tells its exact kind and a number of its own
                    'roll': tray.get('tray_uuid', '').strip('0') and tray['tray_uuid'], 'kind': tray.get('tray_sub_brands') or tray['tray_type'],
                    'weight': int(tray.get('tray_weight') or 0)})
        return found

    def match(self, needs):
        """Choose the slot for each needed (type, hex colour). None stands for a filament that the print does not use."""
        slots, chosen = self.slots(), []
        for need in needs:
            if not need:
                chosen.append(None)
                continue
            kind, name = need[0], shade(need[1])
            fitting = [slot for slot in slots if (name and slot['colour'] == name or slot['hex'].upper() == need[1][:7].upper()) and slot['type'].split()[0] == kind.split()[0]]
            if not fitting:
                raise ValueError(f'There is no {name or need[1]} {kind} in the printer.')
            if not any(slot['ready'] for slot in fitting):
                raise ValueError(f"The {name} {kind} is in slot {fitting[0]['place']['slot_id'] + 1}, but not loaded. Load it at the printer first.")
            chosen.append(next(slot for slot in fitting if slot['ready']))
        return chosen

    # Problems

    def trouble(self):
        """Return why the running print waits for an answer, and the possible answers, or None."""
        report = self.report()
        code, paused = int(report.get('print_error') or 0), report.get('gcode_state') == 'PAUSE'
        if report.get('gcode_state') not in BUSY or not paused and code & 0xF000 != 0x8000:  # others are left from the last print
            return None
        text, numbers = meanings().get(f'{code:08X}', ['', []])
        answers = list(dict.fromkeys(ANSWERS[n] for n in numbers if n in ANSWERS))
        if paused and not {'resume', 'ignore', 'retry'} & set(answers):
            answers.insert(0, 'resume')
        stage = STAGES.get(report.get('stg_cur'), '')
        return {'code': code, 'answers': answers, 'text': text or (f'Error {code:08X}. Look at the printer.' if code else
                stage if stage.startswith('Paused') else 'The print is paused.')}

    def respond(self, answer, code=0):
        """Give the printer one of the answers that trouble() offered."""
        trouble, job = self.trouble(), {'param': 'reserve', 'job_id': str(self.report().get('job_id', '0'))}
        if not trouble or trouble['code'] != int(code) or answer not in trouble['answers']:
            raise ValueError('The printer is not waiting for this any more.')
        self.order(**{'resume': {'command': 'resume', **({'err': str(code)} | job if int(code) else {'param': ''})},
                      'ignore': {'command': 'ignore', 'err': str(code)} | job,
                      'retry': {'command': 'ams_control', 'param': 'resume'}, 'done': {'command': 'ams_control', 'param': 'done'},
                      'clear': {'command': 'clean_print_error', 'subtask_id': str(self.report().get('subtask_id')), 'print_error': int(code)}}[answer])

    def ending(self):
        """Return what the printer says about why the last print failed."""
        code = int(self.report().get('print_error') or 0)
        return '' if code in (0, CANCELLED) else meanings().get(f'{code:08X}', [f'Error {code:08X}'])[0]

    def alerts(self):
        """Return the printer's other messages, such as a request for maintenance. They go away once it is done or confirmed there."""
        found = {}
        for item in self.report().get('hms', []):
            code, level = f"{item['attr']:08X}{item['code']:08X}", item['code'] >> 16  # 1 is the worst, 4 is only information
            text = meanings().get(code, [''])[0]
            if code not in UNWANTED and (level < 3 or level == 3 and text):
                found[code] = text or f"Message {'-'.join(code[n:n + 4] for n in range(0, 16, 4))}. Look at the printer."
        return found

    # Light and camera

    def light(self):
        return any(lamp.get('mode') == 'on' for lamp in self.report().get('lights_report', []) if 'chamber' in lamp.get('node', ''))

    def set_light(self, on):
        for lamp in 'chamber_light', 'chamber_light2':
            self.send({'system': {'sequence_id': '0', 'command': 'ledctrl', 'led_node': lamp, 'led_mode': 'on' if on else 'off',
                                  'led_on_time': 500, 'led_off_time': 500, 'loop_times': 0, 'interval_time': 0}})

    def photo(self):
        """Return a JPEG of the bed with the light on. Afterwards the light goes back to how it was."""
        with self.camera:  # one at a time, or the first photo would turn off the light of the second
            self.refresh()
            dark = not self.light()
            if dark:
                self.set_light(True)
                time.sleep(4)  # the camera needs a moment to adjust
            try:
                return self.frame()
            finally:
                if dark:
                    self.set_light(False)
                    time.sleep(1)  # until the printer reports it

    @contextmanager
    def source(self):
        """Return how ffmpeg reaches the camera. It cannot check the printer's certificate, so the connection is made here."""
        with socket.create_server(('127.0.0.1', 0)) as door:
            door.settimeout(15)
            port = door.getsockname()[1]
            threading.Thread(target=self.tunnel, args=(door,), daemon=True).start()
            yield ['ffmpeg', '-nostdin', '-loglevel', 'error', '-rtsp_transport', 'tcp',
                   '-protocol_whitelist', 'rtsp,rtp,tcp',  # so that it cannot follow a redirect around the tunnel
                   '-use_wallclock_as_timestamps', '1',  # the printer's own clock jumps when someone else opens the camera
                   '-timeout', '8000000', '-i', f'rtsp://bblp:{self.code}@127.0.0.1:{port}/streaming/live/1']

    def frame(self):
        """Take one picture from the video."""
        pictures = self.video()
        try:
            return next(pictures)
        except StopIteration:
            raise ValueError('The camera did not send a picture. Is LAN mode liveview on at the printer?')
        finally:
            pictures.close()

    def video(self):
        """Yield new JPEGs of the live picture. Everyone looks through one connection, because the printer drops the older of two."""
        with self.watch:
            self.viewers, last = self.viewers + 1, self.live[1]
            if self.viewers == 1:
                threading.Thread(target=self.film, daemon=True).start()
        try:
            while True:
                with self.watch:
                    if not self.watch.wait_for(lambda: self.live[1] != last, 25):
                        return
                    picture, last = self.live
                yield picture
        finally:
            with self.watch:
                self.viewers -= 1

    def film(self):
        """Read the camera for as long as someone looks."""
        with self.lens:
            while self.viewers:
                with self.source() as source, subprocess.Popen(
                        [*source, '-an', '-vf', 'fps=5', '-q:v', '3', '-f', 'mpjpeg', '-'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                    while self.viewers and (line := process.stdout.readline()):
                        if line.lower().startswith(b'content-length:'):
                            process.stdout.readline()
                            picture = process.stdout.read(int(line.split(b':')[1]))
                            with self.watch:
                                self.live = picture, self.live[1] + 1
                                self.watch.notify_all()
                    process.kill()
                if self.viewers:  # the connection was lost
                    time.sleep(1)

    def tunnel(self, door):
        try:
            inside, _ = door.accept()
            with inside, self.trusted('camera') as outside:
                threading.Thread(target=self.pump, args=(outside, inside), daemon=True).start()
                self.pump(inside, outside, lambda data: re.sub(  # the P3C only knows its own address, written with rtsps
                    rb'(?m)^([A-Z_]+) rtsps?://[^/\s]+(\S* RTSP/1\.0\r)$',
                    rb'\g<1> rtsps://%s:%d\g<2>' % (self.address.encode(), self.ports['camera']), data))
        except (OSError, ValueError):
            pass  # then there is no picture, and frame() says so

    @staticmethod
    def pump(source, target, change=lambda data: data):
        try:
            while data := source.recv(65536):
                target.sendall(change(data))
        except OSError:
            pass
        finally:
            for side in source, target:
                try:
                    side.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    # Printing

    def upload(self, name, project):
        """Put a file into the printer's built-in storage, the way Bambu Studio does. The printer keeps the last few files.

        Every message is a header (size, kind, number, 0) and its content: the login, or JSON that may be followed by a blank
        line and a piece of the file. The printer wants all pieces at once and answers only after the last.
        """
        try:
            with self.trusted('files') as link, link.makefile('rb') as answers:
                link.settimeout(60)
                numbers = itertools.count(1)

                def say(kind, content):
                    link.sendall(struct.pack('<4I', len(content), kind, next(numbers), 0) + content)

                def listen(kind, **wanted):
                    while True:
                        head = answers.read(16)
                        if len(head) < 16:
                            raise ValueError('The printer ended the connection for files.')
                        size, found, _, _ = struct.unpack('<4I', head)
                        if size > 1 << 24:
                            raise ValueError('The printer sent something unknown while receiving the file.')
                        content = answers.read(size)
                        if found == kind:
                            answer = json.loads(content.split(b'\n\n')[0]) if wanted else {}
                            if all(answer.get(key) == value for key, value in wanted.items()):
                                return answer

                def ask(request, piece=b''):
                    say(0x0102013F, json.dumps({'mtype': 12289, 'cmdtype': 5, 'sequence': 1, 'req': request}).encode() + piece)

                say(0x0101013F, b'bblp'.ljust(8, b'\0') + self.code.encode().ljust(8, b'\0'))
                listen(0x0001013F)
                say(0x0102013F, json.dumps({'mtype': 12291, 'sequence': 0, 'req': {
                    'mtype': 12289, 't_av': 0, 'peer_t': 3, 'pid': '', 'ver': ''}}).encode())
                if listen(0x0002013F, mtype=12291).get('result') != 0:
                    raise ValueError('The printer refused the access code for files.')
                ask({'type': 'model', 'storage': 'emmc', 'path': name, 'total': len(project)})
                answer = listen(0x0002013F, cmdtype=5, sequence=1)
                size = answer.get('reply', {}).get('chunk_size', 0) * 1024
                if answer.get('result') not in (1, 19) or size <= 0:  # 1: go on, 19: go on and replace the file with this name
                    raise ValueError(f"The printer does not take the file (answer {answer.get('result')}).")
                for n, start in enumerate(range(0, len(project), size)):
                    piece = project[start:start + size]
                    last = {'file_md5': hashlib.md5(project).hexdigest()} if start + size >= len(project) else {}
                    ask({'frag_id': n, 'offset': start, 'size': len(piece)} | last, b'\n\n' + piece)
                answer = listen(0x0002013F, cmdtype=5, sequence=1)
                if answer.get('result') != 0:
                    raise ValueError(f"The file did not arrive at the printer (answer {answer.get('result')}). Try again.")
        except OSError as e:
            raise ValueError(f'Could not send the file to the printer: {e}')

    def start(self, name, project, needs):
        """Send a sliced project and start its first plate. Return the job number once the printer has really started."""
        self.check_free()
        slots = self.match(needs)
        self.upload(name, project)
        self.check_free()  # the upload took a while
        job, self.answer = str(int(time.time() * 1000) % 2_147_483_647 or 1), None
        self.send({'print': {
            'sequence_id': job, 'command': 'project_file', 'param': 'Metadata/plate_1.gcode', 'url': f'brtc://emmc/{name}', 'file': name, 'md5': '',
            'subtask_name': name.removesuffix('.gcode.3mf'), 'project_id': job, 'profile_id': '0', 'task_id': job, 'subtask_id': job,
            'bed_type': 'auto', 'timelapse': False, 'layer_inspect': False, 'vibration_cali': True, 'flow_cali': False,
            # 2 lets the printer decide: it skips what it did recently
            'bed_leveling': False, 'auto_bed_leveling': 2, 'extrude_cali_flag': 2, 'extrude_cali_manual_mode': 0, 'nozzle_offset_cali': 2,
            'use_ams': True, 'ams_mapping': [slot['number'] if slot else -1 for slot in slots],
            'ams_mapping2': [slot['place'] if slot else {'ams_id': 255, 'slot_id': 255} for slot in slots]}})
        limit = time.time() + 90
        while time.time() < limit:
            result = str((self.answer or {}).get('result', 'success')).lower()
            if result != 'success':
                reason = self.answer.get('reason') or result
                raise ValueError(f'The printer refused the print: {reason}. Is Developer Mode on?')
            if self.busy() and self.current(job, name):
                return job
            time.sleep(.5)
        raise ValueError('The printer got the print but did not start it. Look at its screen before you try again.')

    def stop(self):
        self.order('stop', param='')

    def pause(self):
        self.order('pause', param='')

    # Control. The commands are those of Bambu Studio.

    def order(self, command, **details):
        self.send({'print': {'sequence_id': '0', 'command': command} | details})

    def skipped(self):
        """Return the numbers of the objects that the printer leaves out of this print."""
        return {int(number) for number in self.report().get('s_obj', [])}

    def skip(self, numbers):
        """Leave objects out of the running print, and wait until the printer confirms it."""
        self.order('skip_objects', obj_list=numbers)
        for _ in range(6):
            time.sleep(1.5)
            self.refresh()
            if set(numbers) <= self.skipped():
                return
        raise ValueError('The printer did not confirm that it skips this part. Look at its screen.')

    def control(self, what, value=None, kind=None):
        """Do what a button on the printer page asks for."""
        if self.problem:
            raise ValueError(self.problem)
        busy, report = self.busy(), self.report()
        if what in ('pause', 'stop') and not busy:
            raise ValueError('Nothing is printing.')
        if what in ('home', 'move') and busy:
            raise ValueError('The printer is busy, so nothing may be moved.')
        if what in ('pause', 'stop'):
            self.order(what, param='')
        elif what == 'answer':
            self.respond(value, kind or 0)
        elif what == 'light':
            self.set_light(bool(value))
        elif what in HOTTEST:
            degrees = int(value)
            if not 0 <= degrees <= HOTTEST[what]:
                raise ValueError(f'Enter 0 to {HOTTEST[what]} °C.')
            if what == 'bed':
                self.order('set_bed_temp', temp=degrees)
            else:
                self.order('set_nozzle_temp', extruder_index=0, target_temp=degrees)
        elif what == 'fan' and int(kind) in FANS and 0 <= int(value) <= 100:
            self.order('set_fan', fan_index=int(kind), speed=int(value))
        elif what == 'speed' and int(value) in SPEEDS:
            self.order('print_speed', param=str(int(value)))
        elif what == 'home':
            self.order('back_to_center')
        elif what == 'move' and kind in ('X', 'Y', 'Z') and value in (-10, -1, 1, 10):
            if report.get('home_flag', 0) & 7 != 7:  # it does not know where it is, so it could run into its end
                raise ValueError('Press Home first. The printer does not know where its head is.')
            self.order('xyz_ctrl', axis=kind, dir=1 if value > 0 else -1, mode=1 if abs(value) == 10 else 0)
        elif what == 'spaghetti' and value in ('off', 'low', 'medium', 'high'):
            on = value != 'off'
            self.send({'xcam': {'sequence_id': '0', 'command': 'xcam_control_set', 'module_name': 'spaghetti_detector', 'control': on,
                                'enable': on, 'print_halt': True} | ({'halt_print_sensitivity': value} if on else {})})
        else:
            raise ValueError('The printer cannot do that.')

    def status(self):
        """Return everything that the page shows about the printer."""
        if self.problem:
            return {'problem': self.problem}
        report = self.report()
        device = report.get('device', {})
        state, stage, camera = report.get('gcode_state'), report.get('stg_cur'), int(report.get('xcam', {}).get('cfg') or 0)
        return {
            'problem': '', 'busy': state in BUSY, 'paused': state == 'PAUSE', 'state': state, 'stage': STAGES.get(stage, ''),
            'name': (report.get('subtask_name') or '').replace('_', ' '), 'percent': report.get('mc_percent', 0),
            'minutes': report.get('mc_remaining_time') or 0, 'layer': report.get('layer_num', 0), 'layers': report.get('total_layer_num', 0),
            'nozzle': [round(report.get(key) or 0) for key in ('nozzle_temper', 'nozzle_target_temper')],
            'bed': [round(report.get(key) or 0) for key in ('bed_temper', 'bed_target_temper')],
            'chamber': (device.get('ctc', {}).get('info', {}).get('temp') or 0) & 0xffff,
            'fans': [{'id': part['id'] >> 4, 'name': FANS[part['id'] >> 4], 'speed': part['state'] & 0xff}
                     for part in device.get('airduct', {}).get('parts', []) if part['id'] >> 4 in FANS],
            'speed': report.get('spd_lvl', 2), 'speeds': SPEEDS, 'light': self.light(), 'homed': report.get('home_flag', 0) & 7 == 7,
            'spaghetti': ('low', 'medium', 'high', 'high')[camera >> 8 & 3] if camera >> 7 & 1 else 'off',
            'slots': self.slots(), 'trouble': self.trouble(), 'alerts': self.alerts(), 'labels': LABELS}
