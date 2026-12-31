"""Run with: py test_bot.py (needs Bambu Studio, the models of the shop it was written for, openssl, discord.py and paho-mqtt). It uses a pretend printer and a pretend Discord."""
import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import types
from pathlib import Path

import app
import bambu
import bot
import printer

SERIAL, CODE = '33TEST000000001', 'testcode'
JPEG = b'\xff\xd8 a photo'


def serve(context, handle):
    """Accept encrypted connections in the background and return the port."""
    door = socket.create_server(('127.0.0.1', 0))

    def loop():
        while True:
            plain, _ = door.accept()

            def one(plain=plain):
                try:
                    with context.wrap_socket(plain, server_side=True) as connection:
                        handle(connection)
                except OSError:
                    pass
            threading.Thread(target=one, daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return door.getsockname()[1]


class PretendPrinter:
    """Just enough of the printer's languages to be told what to do. It keeps the messages and files that arrive."""

    def __init__(self, context):
        self.context, self.told, self.files, self.link, self.refuse, self.greeted = context, [], {}, None, False, 0
        self.pieces, self.full = 0, False
        trays = [{'id': str(n), 'tray_type': 'PLA', 'tray_color': colour + 'FF'} for n, colour in enumerate(('000000', 'FFFFFF', 'DE4343'))]
        self.state = {'gcode_state': 'FINISH', 'subtask_id': '1', 'subtask_name': 'old', 'mc_percent': 100, 'mc_remaining_time': 0,
                      'lights_report': [{'node': 'chamber_light', 'mode': 'off'}], 'ams': {'ams': [{'id': '33', 'tray': trays}]},
                      'device': {'nozzle': {'info': [{'id': 0, 'snow': 33 << 8 | 0}, {'id': 1, 'snow': 0xffff}]}},
                      **{f'filler_{n}': n for n in range(30)}}  # black is loaded, white and red are only in the rack
        self.ports = {'control': serve(context, self.control), 'files': serve(context, self.store), 'camera': serve(context, self.camera)}

    def push(self, report):
        topic, body = f'device/{SERIAL}/report'.encode(), json.dumps({'print': report}).encode()
        data, size, length = len(topic).to_bytes(2) + topic + body, len(topic) + 2 + len(body), b''
        while True:
            size, digit = divmod(size, 128)
            length += bytes([digit | (128 if size else 0)])
            if not size:
                break
        self.link.sendall(b'\x30' + length + data)

    def change(self, **state):
        self.state |= state
        self.push(state)

    def control(self, connection):
        stream = connection.makefile('rb')
        while head := stream.read(1):
            size, shift = 0, 0
            while (digit := stream.read(1)[0]) & 128:
                size, shift = size | (digit & 127) << shift, shift + 7
            body, kind = stream.read(size | digit << shift), head[0] >> 4
            if kind == 1:
                self.greeted += 1
                connection.sendall(b'\x20\x02\x00' + (b'\x00' if CODE.encode() in body else b'\x05'))
            elif kind == 8:
                self.link = connection
                connection.sendall(b'\x90\x03' + body[:2] + b'\x00')
            elif kind == 12:
                connection.sendall(b'\xd0\x00')
            elif kind == 3:
                cut = 2 + int.from_bytes(body[:2])
                connection.sendall(b'\x40\x02' + body[cut:cut + 2])
                self.obey(json.loads(body[cut + 2:]))

    def obey(self, message):
        if 'pushing' in message:
            return self.push({'command': 'push_status', **self.state})
        self.told.append(message)
        if 'system' in message and message['system']['led_node'] == 'chamber_light':
            self.change(lights_report=[{'node': 'chamber_light', 'mode': message['system']['led_mode']}])
        elif message.get('print', {}).get('command') == 'project_file':
            if self.refuse:
                return self.push({'command': 'project_file', 'result': 'fail', 'reason': 'mqtt message verify failed'})
            self.push({'command': 'project_file', 'result': 'success'})
            self.change(gcode_state='PREPARE', s_obj=[], print_error=0, subtask_id=message['print']['subtask_id'], subtask_name=message['print']['subtask_name'])
        elif message.get('print', {}).get('command') == 'stop':
            self.change(gcode_state='FAILED', print_error=printer.CANCELLED)
        elif message.get('print', {}).get('command') in ('pause', 'resume'):
            self.change(gcode_state='PAUSE' if message['print']['command'] == 'pause' else 'RUNNING', print_error=0)
        elif message.get('print', {}).get('command') == 'skip_objects':
            self.change(s_obj=self.state.get('s_obj', []) + message['print']['obj_list'])

    def store(self, connection):
        stream, name, data = connection.makefile('rb'), '', b''

        def say(kind, content=None, **more):
            body = content or json.dumps({'result': 0} | more).encode()
            connection.sendall(struct.pack('<4I', len(body), kind, 0, 0) + body)
        while head := stream.read(16):
            size, kind, _, _ = struct.unpack('<4I', head)
            text, _, piece = stream.read(size).partition(b'\n\n')
            if kind == 0x0101013F:
                assert text == b'bblp\0\0\0\0' + CODE.encode(), text
                say(0x0001013F, b'\0\0\0\0')
                continue
            message = json.loads(text)
            wanted, about = message['req'], {'mtype': 12289, 'cmdtype': 5, 'sequence': message['sequence']}
            if message['mtype'] == 12291:
                say(0x0002013F, mtype=12291)
            elif 'total' in wanted:
                assert (wanted['type'], wanted['storage']) == ('model', 'emmc')
                name, data = wanted['path'], b''
                say(0x0002013F, **about | {'cmdtype': 1})  # an answer to something else, which has to be skipped
                say(0x0002013F, **about, **{'result': 19 if name in self.files else 1, 'reply': {'chunk_size': 255, 'offset': 0}})
            else:
                assert (wanted['offset'], wanted['size']) == (len(data), len(piece)) and len(piece) <= 255 * 1024
                data, self.pieces = data + piece, wanted['frag_id'] + 1
                if 'file_md5' in wanted:
                    good = wanted['file_md5'] == hashlib.md5(data).hexdigest() and not self.full
                    if good:
                        self.files[name] = data
                    say(0x0002013F, **about | {'result': 0 if good else 5})

    def camera(self, connection):
        self.asked = connection.recv(4096)
        connection.sendall(b'RTSP/1.0 200 OK\r\n\r\n')


class Message:
    def __init__(self, chat, number):
        self.chat, self.id, self.jump_url = chat, number, f'link-{number}'

    async def edit(self, view, embed=None, attachments=()):
        if self not in self.chat.messages:
            raise bot.discord.NotFound(types.SimpleNamespace(status=404, reason=''), {'code': 10008, 'message': 'Unknown Message'})
        self.buttons = {getattr(button, 'label', None) or button.placeholder: button for button in view.children} if view else {}
        if not embed:
            return self  # the text and photo stay
        self.text, self.photo = embed.description, attachments[0].filename if attachments else ''
        assert embed.image.url == (f'attachment://{self.photo}' if self.photo else None)
        self.chat.edits.append(self.text)
        return self

    async def delete(self):
        self.chat.messages.remove(self)


class Chat:
    def __init__(self):
        self.messages, self.edits, self.news, self.all = [], [], [], []

    async def send(self, content, embed=None, view=None, files=(), allowed_mentions=None, delete_after=None):
        self.called = content
        if delete_after:
            return self.news.append(content)
        message = Message(self, len(self.all) + 1000)
        self.messages.append(message)
        self.all.append(message)
        return await message.edit(view, embed, files)

    def get_partial_message(self, number):
        return self.all[number - 1000]


def certificates(folder):
    """Make a certificate authority and a printer certificate, as Bambu Lab does."""
    run = lambda *command: subprocess.run(['openssl', *command], cwd=folder, check=True, capture_output=True, env=os.environ | {'MSYS_NO_PATHCONV': '1'})
    run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-keyout', 'ca.key', '-out', 'bambu-ca.pem', '-subj', '/CN=Test CA')
    for name in SERIAL, 'another-printer':
        run('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', f'{name}.key', '-out', 'request.pem', '-subj', f'/CN={name}')
        run('x509', '-req', '-in', 'request.pem', '-CA', 'bambu-ca.pem', '-CAkey', 'ca.key', '-CAcreateserial', '-days', '2', '-out', f'{name}.pem')


def context(folder, name):
    made = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    made.load_cert_chain(folder / f'{name}.pem', folder / f'{name}.key')
    made.maximum_version = ssl.TLSVersion.TLSv1_2
    return made


def order(line, sku, variant, quantity, name):
    with app.db() as d:
        app.save_item(d, {'legacyResourceId': '9', 'name': name, 'createdAt': app.now(), 'updatedAt': app.now(), 'cancelledAt': None, 'closedAt': None,
                          'displayFulfillmentStatus': 'UNFULFILLED', 'sourceName': 'web', 'note': '', 'lineItems': {'pageInfo': {'hasNextPage': False}}},
                      {'id': line, 'title': sku, 'variantTitle': variant, 'sku': sku, 'currentQuantity': quantity, 'unfulfilledQuantity': quantity,
                       'discountedUnitPriceAfterAllDiscountsSet': {'shopMoney': {'amount': '5', 'currencyCode': 'GBP'}}})


def left(line):
    return next(item['left'] for item in app.load_items() if item['id'] == line)


async def nothing(*_, **__):
    pass


async def click(robot, message, label, user=7, pick=()):
    said = []

    async def defer(): pass
    async def refuse(text, ephemeral): said.append(text)
    followup = types.SimpleNamespace(send=refuse)
    response = types.SimpleNamespace(defer=defer, send_message=refuse)
    button = next(button for text, button in message.buttons.items() if text.startswith(label))
    assert not button.disabled, label
    await robot.on_interaction(types.SimpleNamespace(type=bot.discord.InteractionType.component, user=types.SimpleNamespace(id=user),
                                                     message=message, response=response, followup=followup, data={'custom_id': button.custom_id} | ({'values': list(pick)} if pick else {})))
    return said


async def until(check, seconds=20):
    limit = time.time() + seconds
    while not check():
        assert time.time() < limit, 'waited too long'
        await asyncio.sleep(.05)


async def scenario(folder):
    fake = PretendPrinter(context(folder, SERIAL))
    printer.Printer.ports, printer.HERE = fake.ports, folder
    wrong = printer.Printer('127.0.0.1', SERIAL, 'wrong')
    stranger = PretendPrinter(context(folder, 'another-printer'))
    machine = printer.Printer('127.0.0.1', SERIAL, CODE)
    await until(lambda: not machine.problem and machine.state)
    await until(lambda: 'access code' in wrong.problem)
    assert not fake.told
    printer.Printer.ports = stranger.ports
    assert 'not your printer' in str(await fails(machine.certificate))
    visitor = printer.Printer('127.0.0.1', SERIAL, CODE)
    visitor.ports = stranger.ports  # it keeps trying in the background
    await until(lambda: 'not your printer' in visitor.problem)
    assert not stranger.greeted, 'the access code went to another printer'
    printer.Printer.ports = fake.ports

    # the way to the camera: the address is put right, and the password line stays as it was
    door = socket.create_server(('127.0.0.1', 0))
    threading.Thread(target=machine.tunnel, args=(door,), daemon=True).start()
    with socket.create_connection(door.getsockname()) as viewer:
        here = door.getsockname()[1]
        viewer.sendall(f'DESCRIBE rtsp://127.0.0.1:{here}/streaming/live/1 RTSP/1.0\r\nAuthorization: uri="rtsp://127.0.0.1:{here}/x"\r\n\r\n'.encode())
        assert viewer.recv(100).startswith(b'RTSP/1.0 200')
    assert fake.asked.split(b'\r\n')[0] == b'DESCRIBE rtsps://127.0.0.1:%d/streaming/live/1 RTSP/1.0' % fake.ports['camera'], fake.asked
    assert b'uri="rtsp://127.0.0.1:%d/x"' % here in fake.asked
    seen = []
    machine.frame = lambda: seen.append(machine.light()) or JPEG
    printer.time = types.SimpleNamespace(time=time.time, sleep=lambda seconds: time.sleep(min(seconds, .3)))

    app.machine, robot = machine, bot.Bot(machine)
    robot.boss = 7
    await places(robot)
    robot.chat, robot.call = Chat(), '<@7>'
    chat = robot.chat

    # nothing is in the queue, so there is nothing to ask
    await robot.check_orders()
    await robot.check_print()
    assert not chat.messages and robot.seen == 'idle'

    # orders from before the bot stay quiet, a new one is announced once
    model = app.load_models()['GBA']
    with app.db() as d:
        d.execute('insert into estimates values (?, ?, 40, 10, 0)', [model['file'], model['stamp']])
    order('old', 'GBA_black', 'Black', 1, '#1')
    app.mark({'ids': ['old'], 'event': 'printed'})
    order('a', 'GBA_black', 'Black', 2, '#2')
    order('b', 'GBA_red', 'Red', 1, '#2')
    app.change_stock({'sku': 'GBA', 'colour': 'red', 'add': 1})
    await robot.check_orders()
    await robot.check_orders()
    assert len(chat.messages) == 1
    news = chat.messages[0]
    assert 'New order: #2' in news.text and '2 × ' in news.text and '1 in stock' in news.text and 'Not loaded in the printer: red' in news.text, news.text
    assert 'black · about 1 h 20 min, 20 g · #2' in news.text and '#2 · Online store' in news.text and 'waiting' not in news.text and bot.ASK in news.text, news.text
    assert chat.called == '<@7>'
    first, second = chat.edits  # the news comes at once, the photo and the question follow in the same message
    assert 'New order: #2' in first and bot.WAIT in first and bot.ASK not in first and bot.WAIT not in second
    assert news.photo and seen == [True] and not machine.light(), 'the light was not on for the photo, or stayed on'
    assert list(news.buttons) == ['Print 2 black', 'Print 1 red', news_stock(news), 'New photo'], list(news.buttons)

    # only the owner, only what is loaded, only with a fresh photo
    assert 'owner' in (await click(robot, news, 'Print 2 black', user=8))[0] and len(chat.messages) == 1
    said = await click(robot, news, 'Print 1 red')
    assert 'slot 3, but not loaded' in said[0] and not fake.files, said
    with app.db() as d:
        d.execute('update offers set taken = taken - 1000')
    photos, count = len(seen), len(chat.messages)
    await click(robot, news, 'Print 2 black')
    assert bot.ASK_AGAIN in news.text and len(seen) == photos + 1 and len(chat.messages) == count and not fake.files
    await click(robot, news, 'Use 1 from stock')
    assert len(seen) == photos + 1 and news.photo, 'nothing was printed, so the last photo is good enough'
    await robot.check_orders()  # the message shows this already
    assert left('b') == 0 and 'red' not in news.text and chat.messages == [news]

    # files go in pieces, also over an older one with the same name, and a failure is noticed
    for size in 1, 255 * 1024, 255 * 1024 + 1, 700_000:
        await asyncio.to_thread(machine.upload, 'x', os.urandom(size))
        assert len(fake.files['x']) == size and fake.pieces == -(-size // (255 * 1024))
    fake.full = True
    assert 'did not arrive' in str(await fails(lambda: machine.upload('x', b'12')))
    fake.full = False

    # a refusal by the printer is reported and changes nothing
    fake.refuse = True
    await click(robot, news, 'Print 2 black')
    assert 'New order: #2' in news.text and 'Not printed: ' in news.text and 'Developer Mode' in news.text and 'Print 2 black' in news.buttons
    assert left('a') == 2 and chat.messages == [news] and chat.news == ['<@7> ⚠️ The print did not start link-1000'], chat.news
    fake.refuse = False

    # one click: slice, send, start
    fake.files.clear()
    fake.told.clear()
    shown = news.text
    await click(robot, news, 'Print 2 black')
    first = chat.messages[-1]
    assert chat.messages == [news, first] and news.text == shown and news.photo == 'bed.jpg' and not news.buttons, 'the queue stays, without buttons'
    assert 'Did not fit' not in first.text and '⚙️ 0.20mm Standard, Bambu Lab P3C 0.4 nozzle' in first.text
    assert 'Printing: 2 black' in first.text and '#2' in first.text and list(first.buttons) == ['Photo', 'Pause', 'Skip a part', 'Stop print'], first.text
    assert first.photo == 'plate.png' and [text for text in chat.edits if 'Slicing' in text] and 'About 1 h' in next(text for text in chat.edits if 'Sending' in text)
    (name, project), = fake.files.items()
    command = next(message['print'] for message in fake.told if 'print' in message)
    assert bambu.details(project)[2] == [('PLA', '#000000')] + [None] * 6
    assert (command['command'], command['file'], command['url'], command['param']) == ('project_file', name, f'brtc://emmc/{name}', 'Metadata/plate_1.gcode')
    assert command['ams_mapping'] == [37] + [-1] * 6 and command['ams_mapping2'][:2] == [{'ams_id': 33, 'slot_id': 0}, {'ams_id': 255, 'slot_id': 255}]
    with bambu.ZipFile(bambu.io.BytesIO(project)) as z:
        assert z.read(bambu.PICTURE) == robot.cover[1] and 'Metadata/plate_1.gcode' in z.namelist() and 'Metadata/plate_2.gcode' not in z.namelist()
        assert len(set(re.findall(r'\(\d of 2\)', z.read(bambu.MODEL).decode()))) == 2  # both can be cancelled on their own

    # while it prints, a new order gets its own message and nothing else can start
    before = news
    fake.change(gcode_state='RUNNING', mc_percent=40, mc_remaining_time=30)
    await until(lambda: machine.report()['mc_percent'] == 40)
    order('c', 'GBA_black', 'Black', 1, '#3')
    await robot.check_orders()
    news = chat.messages[-1]
    assert list(news.buttons) == ['Pause', 'Skip a part', 'Stop print', 'New photo'] and news.photo and '#2' not in news.text and 'And 2 more in the queue' in news.text
    assert 'New order: #3' in news.text and 'The printer is busy: 40 % done, free <t:' in news.text, news.text
    asked = types.SimpleNamespace(user=types.SimpleNamespace(id=7), response=types.SimpleNamespace(send_message=nothing))
    await robot.show_queue(asked)
    await robot.show_queue(asked)
    assert '2 printing now' in chat.messages[-1].text and '#3' in chat.messages[-1].text and 'opened once' not in chat.messages[-1].text
    assert len(chat.messages) == 4 and chat.messages[:3] == [before, first, news], 'only the last answer to /queue stays'

    # a pause shows once in the message of the order, and goes away
    chat.news.clear()
    await robot.check_print()
    fake.change(gcode_state='PAUSE', print_error=0x03008003)
    await until(lambda: machine.report()['gcode_state'] == 'PAUSE')
    await robot.check_print()
    await robot.check_print()
    assert 'paghetti' in first.text and '#2' in first.text and first.photo == 'bed.jpg' and len(chat.news) == 1 and 'Paused' in chat.news[0] and left('a') == 2
    assert list(first.buttons) == ['Continue', 'Skip a part', 'Stop print', 'New photo'], list(first.buttons)

    # one of the parts is left out from here on, after a question
    fake.told.clear()
    await click(robot, first, 'Skip a part')
    parts = first.buttons['Part to skip'].options
    assert len(parts) == 2 and '(1 of 2)' in parts[0].label and first.photo and 'Skip nothing' in first.buttons
    await click(robot, first, 'Part to skip', pick=[parts[0].value])
    assert '(1 of 2)' in first.text and not fake.told
    await click(robot, first, 'Yes, skip it')
    numbers = next(message['print']['obj_list'] for message in fake.told if message.get('print', {}).get('command') == 'skip_objects')
    with bambu.ZipFile(bambu.io.BytesIO(project)) as z:
        assert f'identify_id="{numbers[0]}" name="#2 (1 of 2)' in z.read('Metadata/slice_info.config').decode()
    assert 'Skipped: #2 (1 of 2)' in first.text and 'Skip a part' not in first.buttons, first.text
    job = app.running_job()['id']
    assert 'last part' in str(await fails(lambda: app.skip_part(job, parts[1].value)))

    # an answer reaches the printer with the error it is about, and an old button does nothing
    fake.told.clear()
    old = first.buttons['Continue']
    await click(robot, first, 'Continue')
    command = next(message['print'] for message in fake.told if message.get('print', {}).get('command') == 'resume')
    assert command['err'] == str(0x03008003) and command['param'] == 'reserve'
    assert 'paghetti' not in first.text and 'The printer is busy' in first.text and 'Pause' in first.buttons
    first.buttons['Continue'] = old
    assert 'not waiting' in (await click(robot, first, 'Continue'))[0]
    await robot.check_print()
    assert len(chat.news) == 1 and len(chat.messages) == 4
    await click(robot, first, 'Pause')
    assert machine.report()['gcode_state'] == 'PAUSE' and 'Continue' in first.buttons
    await robot.check_print()
    await click(robot, first, 'Continue')
    assert machine.report()['gcode_state'] == 'RUNNING' and len(chat.news) == 1, 'what the owner did is no news'

    # the page can only do what is safe while it prints
    assert 'busy' in str(await fails(lambda: machine.control('home'))) and 'busy' in str(await fails(lambda: machine.control('move', 10, 'X')))
    assert 'Enter 0 to 300' in str(await fails(lambda: machine.control('nozzle', 301))) and 'cannot do' in str(await fails(lambda: machine.control('gcode', 'x')))
    status = await asyncio.to_thread(app.get_printer)
    assert status['busy'] and status['job'] == job and [part['state'] for part in status['parts']] == ['skipped', ''] and status['picture']
    assert await fails(lambda: app.print_now({'ids': ['c'], 'taken': 0})) and not app.preparing.locked()

    # the printer's own reminders are passed on once, stay when the queue changes, and go when the printer drops them
    fake.change(hms=[{'attr': 0x05010400, 'code': 0x30002}, {'attr': 0x05010400, 'code': 0x40099}, {'attr': 0x05000100, 'code': 0x30007}])
    await until(lambda: machine.report().get('hms'))
    assert list(machine.alerts()) == ['0501040000030002'], 'the missing USB drive is not worth a message'
    await robot.check_alerts()
    await robot.check_alerts()
    reminder = chat.messages.pop()
    assert 'lubrication' in reminder.text and len(chat.messages) == 4
    chat.messages.append(reminder)

    # a lost connection comes back by itself, and the bed counts as unknown again
    before = machine.last_busy
    fake.link.shutdown(socket.SHUT_RDWR)
    await until(lambda: machine.last_busy > before and not machine.problem and machine.report()['gcode_state'] == 'RUNNING')

    # finished: the message of the print says so. One new message shows the queue, and the others about it are gone.
    chat.news.clear()
    fake.change(gcode_state='FINISH')
    await until(lambda: machine.report()['gcode_state'] == 'FINISH')
    await robot.check_orders()  # the end of the print comes first
    photos = len(seen)
    assert len(chat.messages) == 5
    await robot.check_print()
    await robot.check_print()
    await robot.check_orders()
    queue = chat.messages[-1]
    assert len(seen) == photos + 1, 'one photo is enough for both messages'
    assert chat.messages == [first, reminder, queue] and queue is not news and not chat.news and chat.called == '<@7>', [m.text for m in chat.messages]
    fake.change(hms=[])
    await until(lambda: not machine.report()['hms'])
    await robot.check_alerts()
    assert chat.messages == [first, queue]
    assert left('a') == 1 and 'Finished' in first.text and first.photo == 'bed.jpg' and list(first.buttons) == ['New photo', 'Something failed']
    assert '#3' not in first.text and 'Skipped, so back in the queue: #2 (1 of 2)' in first.text
    assert (app.PHOTOS / f'{job}.jpg').read_bytes() == JPEG and next(item for item in app.load_items() if item['id'] == 'a')['photos'] == [job]
    assert '#3' in queue.text and queue.photo and bot.ASK_NEXT in queue.text and list(queue.buttons) == ['Print 2 black', 'New photo'], queue.text
    await click(robot, first, 'New photo')
    assert 'Finished' in first.text and '#3' not in first.text and list(first.buttons) == ['New photo', 'Something failed']
    app.mark({'ids': ['a'], 'event': 'printed'})  # for the counts below
    await robot.check_orders()
    queue = chat.messages[-1]
    assert list(queue.buttons) == ['Print 1 black', 'New photo']

    # the next print starts from there, as the bed was looked at since. With nothing left, a short line tells of the end.
    fake.files.clear()
    await click(robot, queue, 'Print 1 black')
    second = chat.messages[-1]
    assert chat.messages == [first, queue, second] and '#3' in queue.text and not queue.buttons
    assert 'Printing: 1 black' in second.text and '#3' in second.text and fake.files, second.text
    fake.change(gcode_state='FINISH')
    await until(lambda: not machine.busy())
    await robot.check_print()
    assert 'Finished' in second.text and 'Nothing left to print' in second.text and left('c') == 0 and chat.messages == [first, second]
    assert len(chat.news) == 1 and 'Finished' in chat.news[0] and second.jump_url in chat.news[0], chat.news

    # its last good part turns out bad after all, and the queue shows again. The reason is kept.
    await click(robot, first, 'Something failed')
    queue = chat.messages[-1]
    assert left('a') == 1 and 'Failed, back in the queue: #2 (2 of 2)' in first.text and chat.messages == [first, second, queue]
    assert list(first.buttons) == list(app.REASONS) and 'Print 1 black' in queue.buttons
    await click(robot, first, 'Came loose')
    events = next(item['events'] for item in app.load_items() if item['id'] == 'a')
    assert [(e['copies'], e['reason']) for e in events if e['event'] == 'failed'] == [(1, 'Skipped'), (1, 'Came loose')], events
    app.mark({'ids': ['a'], 'event': 'undo'})
    robot.shown = app.left_to_print()

    # the queue changes while the printer is free: a new message takes the place of the old one, once, with the same photo.
    # That still shows the last print, so it is not enough to start from.
    photos = len(seen)
    job = next(button.custom_id for button in second.buttons.values() if button.custom_id.startswith('failed')).split(':')[1]
    app.parts_failed({'job': job, 'parts': [0], 'reason': 'Other'})
    assert 'already marked' in str(await fails(lambda: app.parts_failed({'job': job, 'parts': [0]})))
    await robot.check_orders()
    await robot.check_orders()
    assert len(chat.messages) == 3 and queue not in chat.messages and 'queue has changed' in chat.messages[-1].text
    assert 'Print 3 black' in chat.messages[-1].buttons and chat.messages[-1].photo
    app.mark({'ids': ['c'], 'event': 'printed'})
    await robot.check_orders()
    queue = chat.messages[-1]
    assert chat.messages == [first, second, queue] and '#3' not in queue.text and 'Print 2 black' in queue.buttons, queue.text
    assert len(seen) == photos and queue.photo and bot.WAIT not in chat.edits[-1] and bot.ASK_NEXT in queue.text, queue.text
    fake.files.clear()
    await click(robot, queue, 'Print 2 black')
    assert len(seen) == photos + 1 and bot.ASK_AGAIN in queue.text and not fake.files

    # stopping asks first, in the same message, and a stopped print stays in the queue
    await click(robot, queue, 'Print 2 black')
    stopped = chat.messages[-1]
    assert chat.messages == [first, second, queue, stopped] and not queue.buttons
    assert 'Printing: 2 black' in stopped.text, stopped.text
    await click(robot, stopped, 'Stop print')
    assert machine.busy() and 'cannot be continued' in stopped.text and stopped.photo == 'plate.png'
    await click(robot, stopped, 'Keep printing')
    assert machine.busy() and '2 printing now' in stopped.text
    await click(robot, stopped, 'Stop print')
    await click(robot, stopped, 'Yes, stop it')
    await until(lambda: not machine.busy())
    await robot.check_print()
    assert 'Stopped or failed' in stopped.text and stopped.photo == 'bed.jpg' and left('a') == 2 and chat.messages[:-1] == [first, second, stopped]
    queue = chat.messages[-1]
    assert 'Print 2 black' in queue.buttons and queue.photo == 'bed.jpg' and list(stopped.buttons)[1:] == list(app.REASONS)
    await click(robot, stopped, 'Spaghetti')
    assert 'Reason: Spaghetti' in stopped.text and left('a') == 2 and not stopped.buttons

    # a print that was started elsewhere is reported too
    fake.change(gcode_state='RUNNING', subtask_id='77', subtask_name='From_Studio')
    await until(machine.busy)
    count = len(chat.messages)
    await robot.check_print()
    assert not queue.buttons and '#2' in queue.text and queue.photo, 'the buttons go when the printer turns out to be busy'
    fake.change(gcode_state='FINISH')
    await until(lambda: not machine.busy())
    await robot.check_print()
    await robot.check_print()
    ended = chat.messages[-1]
    assert len(chat.messages) == count and 'Finished: From Studio' in ended.text and 'mark it as printed' in ended.text and ended.photo
    assert 'Print 2 black' in ended.buttons and 'Something failed' not in ended.buttons

    # something added on the page is announced too, with the rest of the queue. The last photo may show the print that
    # ended, so there is a new one, and Print works from it at once.
    photos = len(seen)
    app.add_item({'sku': 'GBA', 'colour': 'black', 'copies': 1})
    await robot.check_orders()
    added = chat.messages[-1]
    assert len(seen) == photos + 1 and bot.ASK in added.text and bot.ASK_NEXT not in added.text, added.text
    assert bot.WAIT in chat.edits[-2] and robot.offered(message=added)['taken'] > machine.last_busy
    assert 'Added to the queue: Stock' in added.text and '__Also waiting__' in added.text and '#2' in added.text and 'Print 3 black' in added.buttons, added.text

    # orders and prints from the same minute share the message, and leaving the queue counts as a change too
    order('d', 'GBA_black', 'Black', 1, '#4')
    order('e', 'GBA_black', 'Black', 1, '#5')
    await robot.check_orders()
    assert added not in chat.messages and 'New order: #4, #5**' in chat.messages[-1].text and 'Print 5 black' in chat.messages[-1].buttons
    assert len(seen) == photos + 2, 'every new order gets a new photo'
    app.mark({'ids': ['d', 'e'], 'event': 'printed'})
    await robot.check_orders()
    assert len(seen) == photos + 2, 'nothing new, so the last photo is good enough'
    assert len(chat.messages) == count and '#4' not in chat.messages[-1].text and 'Print 3 black' in chat.messages[-1].buttons

    # switched on again with prints waiting: it asks once
    queue, bot.AWAY, machine.problem = chat.messages[-1], 0, 'off'
    await robot.check_print()
    assert robot.seen is None and chat.messages[-1] is queue
    machine.problem = ''
    await robot.check_print()
    asking = chat.messages[-1]
    await robot.check_print()
    assert len(chat.messages) == count and queue is not asking is chat.messages[-1] and 'Waiting to be printed' in asking.text and 'Print 3 black' in asking.buttons

    # a new one takes the place of a print's message that was deleted
    arrange = bambu.arrange

    def small_bed(files):
        if len(re.findall(bambu.OBJECT, files[bambu.MODEL], re.S)) > 2:
            raise bambu.TooBig('full')
        return arrange(files)
    bambu.arrange = small_bed
    await click(robot, asking, 'Print 3 black')
    bambu.arrange = arrange
    gone = chat.messages[-1]
    assert 'Printing: 2 black' in gone.text and gone is not asking, gone.text
    assert 'stays in the queue: 1 × Nintendo Game Boy Advance Stand (Stock)' in gone.text, gone.text
    assert next(text for text in reversed(chat.edits) if 'Sending' in text).count('Did not fit') == 1
    await gone.delete()
    fake.change(gcode_state='FAILED')
    await until(lambda: not machine.busy())
    await robot.check_print()
    texts = [message.text for message in chat.messages[count - 1:]]
    assert len(texts) == 2 and sum('Stopped or failed' in text for text in texts) == 1 and sum('Next in the queue' in text for text in texts) == 1, texts

    # two photos at the same time: the light is on for both, and off afterwards
    seen.clear()
    await asyncio.gather(asyncio.to_thread(machine.photo), asyncio.to_thread(machine.photo))
    assert seen == [True, True]

    # an old photo says how old it is, and Print takes a new one first
    await robot.photo(fresh=True)
    robot.picture = robot.picture[0], time.time() - 1000
    machine.last_busy = time.time() - 2000
    photos = len(seen)
    await robot.offer('Queue', None, renew=True)
    assert len(seen) == photos and 'Photo from <t:' in chat.messages[-1].text and bot.ASK in chat.messages[-1].text
    await click(robot, chat.messages[-1], 'Print 3 black')
    assert len(seen) == photos + 1 and bot.ASK_AGAIN in chat.messages[-1].text and 'Photo from' not in chat.messages[-1].text

    # without a photo there is nothing to press
    machine.frame = lambda: (_ for _ in ()).throw(ValueError('camera off'))
    await robot.offer('Queue', None, fresh=True)
    assert 'No photo: camera off' in chat.messages[-1].text and chat.messages[-1].buttons['Print 3 black'].disabled
    assert not machine.light()

    # started on the page: only with a new photo, and the print gets its message. Two of three parts fail.
    machine.frame, robot.picture = lambda: JPEG, None
    machine.last_busy = 0
    fake.change(ams={'ams': [{'id': '33', 'tray': [{'id': '0', 'tray_type': 'PLA', 'tray_color': '000000FF', 'remain': 1, 'remain_g': 12}]}]})
    await until(lambda: machine.slots()[0]['grams'] == 12)
    ids = [item['id'] for item in app.load_items() if item['left']]
    assert 'too old' in str(await fails(lambda: app.print_now({'ids': ids, 'taken': 1}))) and not app.preparing.locked()
    seen_bed = await asyncio.to_thread(app.look_at_bed, {'ids': ids})
    assert seen_bed['warnings'] == ['black: about 12 g left on the roll, and these need about 30 g'], seen_bed
    app.print_now({'ids': ids, 'taken': seen_bed['taken']})
    assert 'Another print' in str(await fails(lambda: app.print_now({'ids': ids})))
    await until(lambda: not app.preparing.locked(), 40)
    assert not app.progress['problem'], app.progress
    await until(machine.busy)
    await robot.check_print()
    page = chat.messages[-1]
    assert 'Printing: 3 black' in page.text and page.photo == 'plate.png' and list(page.buttons) == ['Photo', 'Pause', 'Skip a part', 'Stop print'], page.text
    fake.change(gcode_state='FINISH')
    await until(lambda: not machine.busy())
    await robot.check_print()
    assert 'Finished' in page.text and left('a') == 0
    await click(robot, page, 'Something failed')
    choices = page.buttons['Failed parts']
    assert len(choices.options) == 3 == choices.max_values
    await click(robot, page, 'Failed parts', pick=[option.value for option in choices.options if '#2' in option.label])
    assert left('a') == 2 and sum(item['left'] for item in app.load_items()) == 2 and app.stock_left()[('GBA', 'black')] == 1
    assert list(page.buttons) == [*app.REASONS, 'Something failed'], list(page.buttons)

    # a file sent with /print: kept, and on the queue once its parts and colour are chosen
    app.LIBRARY, source = folder / 'library', next(app.LIBRARY.rglob('order 1115.3mf'))
    app.LIBRARY.mkdir()
    said = []

    async def note(text, ephemeral): said.append(text)

    async def send(name, data, user=7):
        async def read(): return data
        await robot.receive(types.SimpleNamespace(user=types.SimpleNamespace(id=user), delete_original_response=nothing, followup=types.SimpleNamespace(send=note),
                                                  response=types.SimpleNamespace(defer=nothing, send_message=note)), types.SimpleNamespace(filename=name, read=read), 2)
    count = len(chat.messages)
    await send('kit.3mf', source.read_bytes(), user=8)
    await send('kit.3mf', b'nothing')
    assert 'owner' in said[0] and 'not a Bambu Studio project' in said[1] and len(chat.messages) == count and not list(app.LIBRARY.rglob('*.3mf'))
    await send('my_kit.3mf', source.read_bytes())
    asked, options = chat.messages[-1], chat.messages[-1].buttons['Plates and parts'].options
    assert 'my kit' in asked.text and [option.value for option in options][:4] == ['1', '2', '3', '4'] and len(options) == 16, [option.label for option in options]
    await click(robot, asked, 'Plates and parts', pick=['3', options[4].value])
    assert 'which colour' in asked.text and 'Sky blue' in asked.buttons
    await click(robot, asked, 'Black')
    added = sorted((item for item in app.load_items() if item['channel'] == 'oneoff'), key=lambda item: item['pick']['plate'])
    assert '⚙️ 0.20mm Standard' in asked.text and [(item['left'], item['colour'], item['pick']['plate'], item['pieces']) for item in added] == [(2, 'black', 1, 1), (2, 'black', 3, 1)] and 'Added to the queue' in asked.text
    await click(robot, asked, 'Choose more parts')
    asked = chat.messages[-1]
    await click(robot, asked, 'Plates and parts', pick=['4'])  # two colours, so there is nothing to ask
    assert 'fixed colours' in asked.text, asked.text
    await click(robot, asked, 'Choose more parts')
    await click(robot, chat.messages[-1], 'Never mind')
    assert chat.messages[-1] is asked
    # from the queue message: only some parts of a line are still needed
    await robot.check_orders()
    queue = chat.messages[-1]
    assert 'Added to the queue: One-off' in queue.text and 'Print 4 black' in queue.buttons and 'Choose parts' in queue.buttons, [queue.text, list(queue.buttons)]
    await click(robot, queue, 'Choose parts')
    asked = chat.messages[-1]
    assert 'counts as done' in asked.text
    await click(robot, asked, 'Plates and parts', pick=[asked.buttons['Plates and parts'].options[1].value])
    lines = [item for item in app.load_items() if item['channel'] == 'oneoff' and item['pick']['plate'] == 4]
    assert [(item['left'], item['pieces']) for item in lines] == [(0, 2), (2, 1)] or [(item['left'], item['pieces']) for item in lines] == [(2, 1), (0, 2)], lines
    for item in added:
        app.remove_item({'id': item['id']})
    app.remove_item({'id': next(item['id'] for item in lines if item['left'])})
    app.remove_item({'id': next(item['id'] for item in lines if not item['left'])})
    robot.shown = app.left_to_print()

    # an order that is complete is told once, and again if a part of it turns out bad. So is what has to go today.
    app.here = lambda moment=None: moment.astimezone() if moment else app.datetime.now().astimezone().replace(hour=12)
    app.mark({'ids': ['a', 'b', 'c', 'd', 'e'], 'event': 'printed'})
    app.set_settings({'handling_days': 0})
    with app.db() as d:
        d.execute("delete from announced where item like 'due:%'")  # today was looked at before
    await robot.check_shipping()
    ready, urgent = chat.messages[-2:]
    assert 'Ready to pack' in ready.text and '[#2](https://admin.shopify.com/store/' in ready.text and '2 × ' in ready.text and 'To send today' in urgent.text
    count = len(chat.messages)
    await robot.check_shipping()
    assert len(chat.messages) == count
    app.mark({'ids': ['a'], 'event': 'undo'})
    await robot.check_shipping()
    app.mark({'ids': ['a'], 'event': 'printed'})
    await robot.check_shipping()
    assert len(chat.messages) == count + 1 and 'Ready to pack' in chat.messages[-1].text

    # an empty queue is a change too
    app.mark({'ids': [item['id'] for item in app.load_items() if item['left']], 'event': 'printed'})
    count = len(chat.messages)
    await robot.check_orders()
    assert 'Nothing left to print' in chat.messages[-1].text and list(chat.messages[-1].buttons) == ['New photo'] and len(chat.messages) <= count, [chat.messages[-1].text, list(chat.messages[-1].buttons), len(chat.messages), count]


async def places(robot):
    """It writes in the channel only if it has every right there, and otherwise says in private what is missing."""
    told, rights = [], dict.fromkeys(bot.RIGHTS, True)

    def later(value):
        async def call(*_): return value
        return call

    async def tell(text): told.append(text)
    private = types.SimpleNamespace(send=tell)
    channel = types.SimpleNamespace(permissions_for=lambda me: types.SimpleNamespace(**rights), guild=types.SimpleNamespace(id=1))
    robot._connection.user = types.SimpleNamespace(id=5)
    robot.fetch_user, robot.fetch_channel = later(types.SimpleNamespace(create_dm=later(private))), later(channel)
    robot.fetch_guild = later(types.SimpleNamespace(fetch_channel=later(channel), fetch_member=later(None)))
    bot.CONFIG['discord'] = {'token': ''}
    assert await robot.place() == (private, None) and not told
    bot.CONFIG['discord']['channel'] = '12'
    assert await robot.place() == (channel, '<@7>') and not told
    rights['attach_files'] = False
    assert await robot.place() == (private, None) and 'Attach Files' in told[0]


def news_stock(message):
    return next(label for label in message.buttons if label.startswith('Use 1 from stock'))


async def fails(work):
    try:
        await asyncio.to_thread(work)
    except ValueError as e:
        return e
    raise SystemExit('this should have failed')


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as place:
    place = Path(place)
    certificates(place)
    shutil.copy(app.LIST, place / 'models.csv')
    app.PHOTOS = place / 'photos'
    app.LIST, app.DATABASE, app.start_estimates, app.sync, app.POWER = place / 'models.csv', place / 'history.db', lambda: None, lambda: None, ''
    with app.db() as database:
        database.executescript(app.TABLES)
    asyncio.run(scenario(place))
print('ok')
