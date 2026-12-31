"""The Discord bot: it reports by itself what is new in the queue and what the printer does, and starts prints with one click.

It writes in the channel from config.json, or else in a private chat with the owner of the Discord application. Nobody but
that owner can use its buttons. The app's functions take a while, so they run in threads, to keep the connection to Discord alive.

While the printer is free, one message shows the queue. When the queue changes, a new message takes its place. While something
prints, it stays without its buttons. Each print has a message of its own, with a picture of the plate. When the print ends, a
photo of the bed takes the place of that picture, and there is a new message about the queue. Discord does not notify anyone
of a change, so a short line with a link says when there is news, and removes itself. If the printer waits for an answer, the
message of the print gets the printer's own buttons. Its requests for maintenance and complete orders get a message each.

A 3MF file that the owner sends with /print goes on the queue too, once the bot knows which parts of it, and in what colour.
"""
import asyncio
import io
import json
import threading
import time
import traceback
from asyncio import to_thread
from datetime import date

import discord

import app
import printer
from app import PHOTO_AGE, REASONS, plain
from bambu import COLOURS, CONFIG

FORBIDDEN = 'I may not message you. Add the bot to a server that you are on too, and allow private messages from its members.'
RIGHTS = {'view_channel': 'View Channel', 'send_messages': 'Send Messages', 'embed_links': 'Embed Links', 'attach_files': 'Attach Files'}
NEWS = 10 * 60  # seconds after which the line about a changed message removes itself
AWAY = 5 * 60  # seconds without the printer after which it counts as switched off
SHOPS = {'ebay': 'eBay', 'web': 'Online store'}
WAIT = 'Taking a photo of the bed…'
ASK = 'What do you want to print? If the bed is clear, press Print.'
ASK_AGAIN = '📷 Nothing was started yet. This is a new photo: if the bed is clear, press Print again.'
ASK_NEXT = 'What do you want to print next? Take this print off the bed first. After you press Print, I show you a new photo.'


def length(minutes):
    return f"{f'{minutes // 60} h ' if minutes >= 60 else ''}{minutes % 60} min"


def send_by(item):
    day = date.fromisoformat(item['due'])
    return {'': 'send by', 'today': '⏰ send today,', 'late': '⏰ late, was due'}[item['late']] + f' {day:%a} {day.day} {day:%b}'


def reasons(job):
    """Return the buttons that ask why a print failed."""
    return [(reason, f'why:{job}:{n}', 'grey') for n, reason in enumerate(REASONS)]


def describe(item, printing):
    """Return the lines about one item. 'printing' is how many copies of it are being printed now."""
    minutes, parts = round((item['minutes'] or 0) * item['left']), [item['colour'] or 'fixed colours']
    if minutes:
        parts.append(f"about {length(minutes)}, {round((item['grams'] or 0) * item['left'])} g")
    parts += filter(None, [item['order_name'], SHOPS.get(item['channel'])])
    if item['due']:
        parts.append(send_by(item))
    if not item['found']:
        parts.append('⚠️ no model linked')
    if (item['plates'] or 1) > 1:
        parts.append(f"⚠️ {item['plates']} plates, so choose first which parts to print")
    if printing:
        parts.append(f'🖨️ {printing} printing now')
    elif item['events'] and item['events'][-1]['event'] == 'opened':
        parts.append('⚠️ already opened once, so check that it is not printed yet')
    lines = [f"**{item['left']} × {item['label'] or item['title']}**", ' · '.join(parts)]
    if item['note']:
        lines.append('📝 The customer left a note. Read it on the queue page.')
    if item['stock']:
        lines.append(f"📦 Already printed: {item['stock']} in stock")
    return '\n'.join(lines)


class Bot(discord.Client):
    def __init__(self, machine):
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=discord.AllowedMentions.none())
        self.machine, self.chat, self.call, self.paused, self.skipped = machine, None, None, None, []
        self.camera, self.picture = asyncio.Lock(), None  # the last photo of the bed and its time, until something is printed
        self.leftover = False  # whether the last photo may show a print that has ended
        self.cover = None  # the last print's message number and the picture of its plate
        self.shown = None  # what was left to print when the bot last showed the queue
        self.looked = asyncio.Event()  # set once the bot has looked for new orders
        self.seen, self.online = None, time.time()  # what the bot last said about the printer: 'busy', 'idle' or nothing yet
        self.actions = {'print': self.print, 'stock': self.use_stock, 'photo': self.look, 'failed': self.failed,
                        'failedparts': self.parts_failed, 'allgood': self.all_good, 'why': self.why, 'pause': self.pause, 'answer': self.answer,
                        'skip': self.ask_skip, 'skipask': self.confirm_skip, 'skipnow': self.skip, 'stop': self.ask_stop, 'stopnow': self.stop,
                        'parts': self.which_item, 'partsof': self.ask_parts, 'pick': self.parts_chosen, 'colour': self.add_parts, 'more': self.more_parts,
                        'nothing': self.close}
        self.commands = discord.app_commands.CommandTree(self)
        self.commands.command(name='queue', description='Show the queue, the print in progress and a photo')(self.show_queue)
        self.commands.command(name='print', description='Put a 3MF file on the print queue')(self.receive)

    async def setup_hook(self):
        info = await self.application_info()
        self.boss = info.team.owner_id if info.team else info.owner.id
        self.chat, self.call = await self.place()
        await self.commands.sync()
        self.jobs = [asyncio.create_task(self.repeat(60, self.check_orders)), asyncio.create_task(self.repeat(10, self.check_print)),
                     asyncio.create_task(self.repeat(30, self.check_alerts))]

    async def place(self):
        """Return where to write, and how to call the owner there. A channel may not notify them without a mention."""
        private = await (await self.fetch_user(self.boss)).create_dm()
        number = CONFIG['discord'].get('channel')
        if not number:
            return private, None
        try:
            guild = await self.fetch_guild((await self.fetch_channel(int(number))).guild.id)
            channel, me = await guild.fetch_channel(int(number)), await guild.fetch_member(self.user.id)
            rights = channel.permissions_for(me)
            missing = [name for right, name in RIGHTS.items() if not getattr(rights, right)]
            if not missing:
                return channel, f'<@{self.boss}>'
            problem = f"I still need these permissions there: {', '.join(missing)}."
        except (discord.NotFound, discord.Forbidden):
            problem = 'I cannot see it.'
        await private.send(f'⚠️ I cannot use the channel from config.json. {problem} I write here until I am restarted.')
        return private, None

    async def repeat(self, seconds, work):
        last = ''
        while True:
            try:
                await work()
                last = ''
            except Exception as e:
                if repr(e) != last:  # the same problem is only logged once
                    print(f'Discord bot: {FORBIDDEN if isinstance(e, discord.Forbidden) else f"{type(e).__name__}: {e}"}', flush=True)
                last = repr(e)
            await asyncio.sleep(max(seconds, 120) if last else seconds)  # each try can take a photo, so do not hurry

    def job(self):
        """Return the print that this app started, while the printer is on it."""
        return app.running_job()

    def busy(self):
        return bool(self.machine and not self.machine.problem and self.machine.busy())

    # Which messages show the queue, and which one is about which print

    def post(self, about):
        """Return the message about a print, about the queue ('queue') or the last answer to /queue while printing ('asked')."""
        with app.db() as d:
            row = d.execute('select message from posts where about = ?', [about]).fetchone()
        return self.chat.get_partial_message(int(row['message'])) if row else None

    @staticmethod
    def remember(about, message):
        with app.db() as d:
            d.execute('insert or replace into posts values (?, ?)', [about, str(message.id)])

    @staticmethod
    def forget(message):
        with app.db() as d:
            d.execute('delete from posts where message = ?', [str(message.id)])

    async def remove(self, message):
        try:
            await message.delete()
        except discord.NotFound:
            pass  # it is gone already
        except discord.HTTPException:
            return  # the next change of the queue tries again
        self.forget(message)

    async def clear_queue(self, but):
        """Delete the earlier messages that show the queue. Those about a print or from the printer stay."""
        with app.db() as d:
            rows = d.execute('''select distinct message from posts where message != ? and message not in (
                select message from posts where about in (select id from jobs) or about like 'alert:%')''', [str(but.id)]).fetchall()
        for row in rows:
            await self.remove(self.chat.get_partial_message(int(row['message'])))

    async def hold(self, message):
        """Take the buttons off a message about the queue while the printer is busy. Its text and photo stay."""
        try:
            await message.edit(view=None)
        except discord.HTTPException:
            pass  # it was deleted, or the buttons stay and say that the printer is busy

    def plate(self, message):
        """Return the picture of the plate, if this is the message of the last print."""
        if message and self.cover and self.cover[0] == message.id:
            return discord.File(io.BytesIO(self.cover[1]), 'plate.png')

    @staticmethod
    def note(heading, items, taken=0, message=None):
        """Keep what a message shows, for its buttons. Return the number for them."""
        with app.db() as d:
            return d.execute('insert into offers (heading, items, taken, message) values (?, ?, ?, ?)', [
                heading, json.dumps(items), taken, message and str(message.id)]).lastrowid

    @staticmethod
    def offered(number=None, message=None):
        """Return what a message showed last, by the number in its buttons or by the message."""
        with app.db() as d:
            row = d.execute('select * from offers where id = ? or message = ? order by id desc limit 1', [
                number, str(message.id) if message else None]).fetchone()
        if number and not row:
            raise ValueError('This message is too old. Send /queue for a new one.')
        return {'extra': []} | dict(row) | json.loads(row['items']) if row else None

    # What the bot notices

    async def check_orders(self):
        try:
            if app.preparing.locked() or self.seen == 'busy' and self.machine and not self.machine.problem and not self.busy():
                return  # a print is about to start or has just ended, and that comes first
            orders = {}
            for item in await to_thread(app.new_items):
                kind = '➕ Added to the queue' if item['channel'] in app.MANUAL else '🛒 New order'
                orders.setdefault((kind, item['order_name']), []).append(item['id'])
            if self.busy():
                for (kind, name), ids in orders.items():
                    await self.offer(f'{kind}: {name}', ids)
                    await to_thread(app.set_announced, ids)
            elif orders or self.shown is not None and self.shown != await to_thread(app.left_to_print):
                kinds = {}
                for kind, name in orders:
                    kinds.setdefault(kind, []).append(name)
                heading = ' · '.join(f"{kind}: {', '.join(names)}" for kind, names in kinds.items())
                ids = [number for order in orders.values() for number in order]
                # Something new always gets a new photo: the last one may show a print that was taken off the bed since.
                await self.offer(heading or '📋 The queue has changed', ids or None, renew=True, fresh=bool(ids))
                await to_thread(app.set_announced, ids)
            await self.check_shipping()
        finally:
            self.looked.set()

    async def check_shipping(self):
        """Tell which orders are complete, and which have to be sent today."""
        ready, urgent, told = await to_thread(app.shipping_news)
        for heading, items in ('📦 Ready to pack', ready), ('⏰ To send today', urgent):
            orders = {}
            for item in items:
                orders.setdefault((item['order_name'], item['order_id']), []).append(item)
            blocks = []
            for (name, number), lines in orders.items():
                shop, rest = SHOPS.get(lines[0]['channel'], ''), sum(item['left'] for item in lines)
                about = ' · '.join(filter(None, [shop, lines[0]['due'] and send_by(lines[0]), rest and f'{rest} still to print']))
                blocks.append('\n'.join([f"**[{name}](https://admin.shopify.com/store/{CONFIG['store']}/orders/{number})** {about}", *(
                    f"{item['to_send']} × {item['label'] or item['title']}, {item['colour'] or 'fixed colours'}" for item in lines)]))
            if blocks:
                await self.send(f'**{heading}**\n' + '\n'.join(blocks[:20]) + (f'\n… and {len(blocks) - 20} more.' if len(blocks) > 20 else ''))
        await to_thread(app.set_announced, told)

    async def check_alerts(self):
        """Pass on the printer's messages, each once. Its message here goes when the printer's own does."""
        app.note_rolls()  # also keeps the weight of each roll up to date while nobody looks at the page
        if not self.machine or self.machine.problem or self.machine.trouble() or not self.machine.report():
            return  # what the running print waits for comes first
        alerts = self.machine.alerts()
        with app.db() as d:
            told = [row['about'][6:] for row in d.execute("select about from posts where about like 'alert:%'")]
        for code in told:
            if code not in alerts:
                await self.remove(self.post(f'alert:{code}'))
        for code, text in alerts.items():
            if code not in told:
                self.remember(f'alert:{code}', await self.send(f'**🔧 The printer says**\n{text}'))

    async def adopt(self, job):
        """Give a print that was started on the page its message."""
        path = app.PHOTOS / f"{job['id']}.png"
        picture = path.read_bytes() if path.is_file() else None
        heading = f"🖨️ Printing: {plain(job['name'])}"
        number = self.note(heading, {'all': list(json.loads(job['copies']))})
        message = await self.send(f'**{heading}**', [('Photo', f'photo:{number}', 'grey'), *self.print_buttons(job)],
                                  picture and discord.File(io.BytesIO(picture), 'plate.png'))
        self.cover = picture and (message.id, picture)
        self.remember(job['id'], message)
        with app.db() as d:
            d.execute('update offers set message = ? where id = ?', [str(message.id), number])

    async def check_print(self):
        """Report a print that has ended, whoever started it, and ask what to print when the printer is found free."""
        if not self.machine:
            return
        if self.machine.problem:
            if time.time() - self.online > AWAY:
                self.seen = None  # ask again when it is switched on
            return
        self.online, report, job = time.time(), self.machine.report(), self.job()
        state, name = report.get('gcode_state'), (report.get('subtask_name') or 'a print').replace('_', ' ')
        if not state:
            return
        if state in printer.BUSY:
            if self.seen != 'busy' and (message := self.post('queue')):
                await self.hold(message)
            self.seen = 'busy'
            if app.preparing.locked():
                return  # print() is about to send the message of this print
            if job and not self.post(job['id']):
                await self.adopt(job)
            if job:
                await to_thread(app.job_skipped, job, self.machine.skipped())
            trouble = self.machine.trouble()
            if trouble and self.paused != (found := [report.get('subtask_id'), trouble['code']]):
                news = f"{'⏸️ Paused' if state == 'PAUSE' else '⚠️ Needs attention'}: {name}"
                self.paused = found
                await (self.tell(job, news=news) if job else self.offer(news, []))
            elif not trouble and (self.paused or job and self.skipped != self.left_out(job)):  # that can be done on the page too
                self.paused = None
                if job:
                    await self.tell(job)
            return
        done, self.paused = state == 'FINISH', None
        self.leftover = self.leftover or self.seen == 'busy' or bool(job)
        heading = f"{ {'FINISH': '✅ Finished', 'FAILED': '❌ Stopped or failed'}.get(state, '⏹️ No longer printing')}: {name}"
        if job and state in ('FINISH', 'FAILED'):
            self.seen = 'busy'  # so that it is still reported if this message does not get through
            await to_thread(app.job_skipped, job, self.machine.skipped())
            await to_thread(app.job_ended, job, done)
            skipped = self.left_out(job)
            problem = '' if done else self.machine.ending()
            if skipped and done:
                problem = f"Skipped, so back in the queue: {', '.join(skipped)}"
            extra = [('Something failed', f"failed:{job['id']}", 'grey')] if done else reasons(job['id'])
            waiting = self.shown = await to_thread(app.left_to_print)
            if waiting:
                await asyncio.gather(self.tell(job, heading, extra=extra, ask='', problem=problem),
                                     self.offer('📋 Next in the queue', None, ask=ASK_NEXT, renew=True))
            else:
                await self.tell(job, heading, extra=extra, ask='', problem=problem, news=heading, renew=True)
            if self.last_photo():  # and not one from before this print
                await to_thread(app.save_photo, job['id'], self.picture[0])
        elif self.seen == 'busy':
            await self.offer(heading, [], ask=f'If this print was from the queue, mark it as printed on the page. {ASK_NEXT}', renew=True)
        elif not self.seen:
            await self.looked.wait()
            if not self.seen and await to_thread(app.left_to_print):
                await self.offer('⏳ Waiting to be printed', None, renew=True)
        self.seen = 'idle'

    @staticmethod
    def left_out(job):
        return [part['name'] for part in app.job_parts(app.find_job(job['id'])) if part['state'] == 'skipped']

    async def tell(self, job, heading='', **more):
        """Change the message of a print."""
        heading, message = heading or f"🖨️ Printing: {plain(job['name'])}", self.post(job['id'])
        message = await self.offer(heading, list(json.loads(job['copies'])), message, cover=self.plate(message), **more)
        self.remember(job['id'], message)

    # Messages

    def last_photo(self):
        """Return the last photo and its time, if nothing was printed since."""
        if self.picture and not self.machine.problem and not self.busy() and self.machine.last_busy < self.picture[1]:
            return discord.File(io.BytesIO(self.picture[0]), 'bed.jpg'), self.picture[1]

    async def photo(self, fresh=False):
        """Return a photo as a file, or the reason why there is none, and its time. Only 'fresh' always takes a new one."""
        if not self.machine:
            return 'No photo: The printer is not set up in config.json yet.', 0
        async with self.camera:
            if not fresh and (last := self.last_photo()):
                return last
            taken, busy = time.time(), self.busy()
            try:
                picture = await to_thread(self.machine.photo)
            except (ValueError, OSError) as e:
                return f'No photo: {e}', 0
            self.picture = None if busy else (picture, taken)
            self.leftover = self.leftover and not fresh
            return discord.File(io.BytesIO(picture), 'bed.jpg'), taken

    async def send(self, text, buttons=(), photo=None, message=None, choice=None):
        """Send a message, or change one. A 'choice' is a list to pick from: its action, title, options and whether several may be
        picked. Instead of a photo, there can be words about it. If the message to change was deleted,
        a new one takes its place."""
        # shortcut: Discord allows 25 choices in a list. The page shows all parts of a fuller plate.
        if isinstance(photo, str):
            text, photo = f'{text}\n\n📷 {photo}', None
        view = discord.ui.View(timeout=None)
        for label, action, colour, *off in buttons[:25]:
            view.add_item(discord.ui.Button(label=label[:80], custom_id=action, style=getattr(discord.ButtonStyle, colour), disabled=any(off)))
        if choice:
            action, title, options, several = choice
            view.add_item(discord.ui.Select(custom_id=action, placeholder=title, max_values=len(options[:25]) if several else 1, options=[
                discord.SelectOption(label=label[:100], value=value) for label, value in options[:25]]))
        view.stop()  # clicks are handled in on_interaction, so they also work after a restart
        embed = discord.Embed(description=text[:4000])
        if photo:
            embed.set_image(url=f'attachment://{photo.filename}')
        files = [photo] if photo else []
        if message:
            try:
                return await message.edit(embed=embed, view=view, attachments=files)
            except discord.HTTPException as e:
                if e.code not in (10008, 30046):  # deleted, or changed too often since it became old
                    raise
                files = [discord.File(io.BytesIO(photo.fp.getvalue()), photo.filename)] if photo else []  # the first try used it up
        new = await self.chat.send(self.call, embed=embed, view=view, files=files, allowed_mentions=discord.AllowedMentions(users=True))
        if message:
            with app.db() as d:
                for table in 'posts', 'offers':
                    d.execute(f'update {table} set message = ? where message = ?', [str(new.id), str(message.id)])
        return new

    async def offer(self, heading, new, message=None, extra=(), ask=ASK, problem='', news='', renew=False, fresh=False, cover=None):
        """Send or change a message at once. Unless the last photo still counts, add a new one and working Print buttons a few
        seconds later. Return the message. With
        'renew', it takes the place of the earlier messages that show the queue. Without 'ask', it does not show the queue. The 'cover'
        is there until the photo is."""
        last = None if fresh else self.last_photo()
        shown = await self.show(heading, new, message, extra, ask, problem, *(last or (cover or WAIT, 0)))
        if message and news and shown.id == message.id:  # a new message notifies by itself
            await self.chat.send(' '.join(filter(None, [self.call, news, shown.jump_url])), delete_after=NEWS,
                                 allowed_mentions=discord.AllowedMentions(users=True))
        if renew:
            await self.clear_queue(shown)
        if last:
            return shown
        photo = await self.photo(fresh)
        try:
            await self.show(heading, new, shown, extra, ask, problem, *photo)
        except (discord.HTTPException, OSError) as e:  # the news itself has arrived, and New photo tries again
            print(f'Discord bot: could not add the photo: {type(e).__name__}: {e}', flush=True)
        return shown

    async def show(self, heading, new, message, extra, ask, problem, photo, taken):
        """Show the new items, a photo and what the printer is doing. If it is free, show the rest of the queue too, with a
        Print button for each colour. If 'new' is None, everything counts as new."""
        # A print can only be started from a photo, and not from one that still shows the print before it.
        age = f'📷 Photo from <t:{int(taken)}:R>' if taken and time.time() - taken > 60 else ''
        ask = ASK_NEXT if ask == ASK and self.leftover else ask
        taken = 0 if ask.endswith(ASK_NEXT) else taken
        record = not ask  # it is about a print that has ended
        items = [] if record else sorted((item for item in await to_thread(app.load_items) if item['left']), key=lambda item: (item['due'] or '9999', item['colour']))
        busy = not record and self.busy()
        if not busy and not record:
            self.shown = {item['id']: item['left'] for item in items}
        job = self.job() if busy else None
        self.skipped = self.left_out(job) if job else []
        printing = json.loads(job['copies']) if job else {}
        fresh = [item for item in items if new is None or item['id'] in new]
        others = [item for item in items if item not in fresh]
        trouble = self.machine.trouble() if busy else None
        problem = problem or trouble and trouble['text'][:900]
        lines = [describe(item, printing.get(item['id'], 0)) for item in fresh]
        if others and busy:
            lines.append(f"And {sum(item['left'] for item in others)} more in the queue.")
        elif others:
            lines += ['__Also waiting__', *(describe(item, 0) for item in others)]
        text = [f'**{heading}**', *[f'⚠️ {problem}'] * bool(problem), *(lines[:20] or ['Nothing left to print.'] * (not record or self.shown == {}))]
        if len(lines) > 20:
            text.append(f'… and {len(lines) - 20} more. The queue page shows all.')
        groups = {}
        for item in [] if busy else items:
            if item['found'] and item['plates'] == 1:
                groups.setdefault(item['colour'] or item['id'], []).append(item)
        groups = list(groups.values())
        several = [item['id'] for item in ([] if busy else items) if item['found'] and item['pieces'] > 1]
        stock = [item for item in (fresh if busy else items) if item['stock']]
        if busy:
            report = self.machine.report()
            minutes, state = report.get('mc_remaining_time'), 'paused' if report.get('gcode_state') == 'PAUSE' else 'busy'
            free = int(time.time()) + 60 * (minutes or 0)
            text += [f"⏭️ Skipped: {', '.join(self.skipped)}"] * bool(self.skipped)
            text.append(f"🖨️ The printer is {state}: {report.get('mc_percent', 0)} % done, " + (
                f'free <t:{free}:R>, at <t:{free}:t>.' if minutes else 'it does not say yet for how long.'))
        elif isinstance(photo, discord.File):
            self.seen = self.seen or 'idle'  # this message already asks what to print
            if groups:
                loaded = {slot['colour'] for slot in self.machine.slots() if slot['ready']}
                missing = [colour for colour in dict.fromkeys(group[0]['colour'] for group in groups) if colour and colour not in loaded]
                text += [f"⚠️ Not loaded in the printer: {', '.join(missing)}"] * bool(missing)
                text += [f'⚠️ {warning}' for warning in app.short_rolls([item for group in groups for item in group])]
                text += filter(None, [app.advice(groups), ask])
        text += [age] * bool(age)
        number = self.note(heading, {'all': new, 'print': [[item['id'] for item in group] for group in groups],
                                     'stock': [item['id'] for item in stock], 'extra': extra, 'record': record, 'several': several}, taken)
        # Without a photo nobody can see whether the bed is clear, so nothing can be pressed then.
        buttons = [(f"Print {sum(item['left'] for item in group)} {group[0]['colour']}" if group[0]['colour'] else f"Print {group[0]['label']}",
                    f'print:{number}:{n}', 'green', not isinstance(photo, discord.File)) for n, group in enumerate(groups[:12])]
        buttons += [(f"Use {min(item['left'], item['stock'])} from stock: {item['label']}, {item['colour']}", f'stock:{number}:{n}', 'blurple')
                    for n, item in enumerate(stock[:8])]
        buttons += [('Choose parts', f'parts:{number}', 'grey')] * bool(several)
        if trouble:
            buttons += [(printer.LABELS[answer], f"answer:{answer}:{trouble['code']}", 'green') for answer in trouble['answers']]
        if job:
            buttons += self.print_buttons(job, trouble)
        message = await self.send('\n'.join(text), [*buttons, ('New photo', f'photo:{number}', 'grey'), *extra], photo, message)
        with app.db() as d:
            d.execute('update offers set message = ? where id = ?', [str(message.id), number])
        if not record:
            self.remember(str(message.id), message)
            if not busy:
                self.remember('queue', message)
        return message

    @staticmethod
    def print_buttons(job, waiting=False):
        """Return the buttons for a running print. It cannot be paused while the printer waits for an answer."""
        able = [part for part in app.job_parts(app.find_job(job['id'])) if not part['state']]
        return [*[('Pause', f"pause:{job['id']}", 'grey')] * (not waiting),
                *[('Skip a part', f"skip:{job['id']}", 'grey')] * (len(able) > 1 and any(part['ids'] for part in able)),
                ('Stop print', f"stop:{job['id']}", 'red')]

    # What the owner can do

    async def show_queue(self, interaction: discord.Interaction):
        if interaction.user.id != self.boss:
            return await interaction.response.send_message('This bot only works for its owner.', ephemeral=True)
        await interaction.response.send_message('Here is the queue.', ephemeral=True, delete_after=5)
        if not self.busy():
            await self.offer('📋 The queue', None, renew=True)
            return
        if message := self.post('asked'):
            await self.remove(message)
        self.remember('asked', await self.offer('📋 The queue', None))

    @discord.app_commands.describe(file='A project from Bambu Studio or MakerWorld, as a 3MF file', copies='How many to print')
    async def receive(self, interaction: discord.Interaction, file: discord.Attachment, copies: discord.app_commands.Range[int, 1, 50] = 1):
        if interaction.user.id != self.boss:
            return await interaction.response.send_message('This bot only works for its owner.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            sku = await to_thread(app.add_one_off, file.filename, await file.read())
            name = next(row['product'] for row in app.read_list() if row['sku'] == sku)
            await self.ask_parts(None, self.note(f'🧩 {name}', {'sku': sku, 'copies': copies}))
        except Exception as e:
            return await interaction.followup.send(f'⚠️ {self.explain(e)}', ephemeral=True)
        await interaction.delete_original_response()

    async def on_interaction(self, interaction):
        if interaction.type is not discord.InteractionType.component:
            return
        if interaction.user.id != self.boss:
            return await interaction.response.send_message('This bot only works for its owner.', ephemeral=True)
        await interaction.response.defer()
        action, *details = interaction.data['custom_id'].split(':') + interaction.data.get('values', [])
        try:
            await self.actions[action](interaction.message, *details)
        except Exception as e:
            await interaction.followup.send(f'⚠️ {self.explain(e)}', ephemeral=True)

    @staticmethod
    def explain(e):
        if isinstance(e, ValueError):
            return str(e)
        traceback.print_exception(e)
        return f'Something went wrong: {type(e).__name__}. The container log of print-queue says more.'

    async def look(self, message, number, ask=ASK, fresh=True):
        entry = self.offered(number)
        await self.offer(entry['heading'], entry['all'], message, entry['extra'], '' if entry.get('record') else ask, fresh=fresh)

    # Choosing what to print of a file: which parts, and for a file that was sent here also the colour

    async def which_item(self, message, number):
        """Ask of which print in the queue only some parts are wanted."""
        ids = self.offered(number)['several']
        items = [item for item in await to_thread(app.load_items) if item['id'] in ids and item['left']]
        if not items:
            raise ValueError('These are already printed.')
        numbers = [str(self.note(f"🧩 {item['order_name']}: {item['label'] or item['title']}", {'item': item['id'], 'copies': item['left']})) for item in items]
        if len(items) == 1:
            return await self.ask_parts(None, numbers[0])
        await self.send('**🧩 Of which print do you want to choose the parts?**', [('Never mind', 'nothing', 'grey')], choice=(
            'partsof', 'Print', [(f"{item['label'] or item['title']} · {item['order_name']}", n) for item, n in zip(items, numbers)], False))

    @staticmethod
    def parts(entry):
        return app.get_parts({key: entry[key] for key in ('item', 'sku') if key in entry})

    async def ask_parts(self, message, number):
        """Ask which plates and parts to print, unless there is only one."""
        entry = self.offered(number)
        plates = (await to_thread(self.parts, entry))['plates']
        single = [(one['name'], f"{plate['number']}/{one['id'].replace(':', '.')}") for plate in plates if len(plate['objects']) > 1 for one in plate['objects']]
        if len(plates) == 1 and not single:
            return await self.parts_chosen(message, number, str(plates[0]['number']))
        whole = [(f"All of {plate['name']}: {', '.join(one['name'] for one in plate['objects'])}", str(plate['number'])) for plate in plates]
        if len(plates) > 1:
            names = {plate['number']: plate['name'] for plate in plates}
            single = [(f"{names[int(value.split('/')[0])]}, only {name}", value) for name, value in single]
        options = whole + single
        text = 'What do you want to print? Pick one or more, then click beside the list.' + (
            ' What you do not pick counts as done.' if 'item' in entry else ' Each plate becomes a print of its own.' if len(plates) > 1 else '')
        if len(options) > 25:
            text += f'\n⚠️ Discord shows 25 of the {len(options)} choices. The queue page shows them all.'
        await self.send(f"**{entry['heading']}**\n{text}", [('Never mind', 'nothing', 'grey')], message=message, choice=(f'pick:{number}', 'Plates and parts', options, True))

    async def parts_chosen(self, message, number, *values):
        entry, chosen = self.offered(number), {}
        found = await to_thread(self.parts, entry)
        for plate in found['plates']:
            ids = [one['id'] for one in plate['objects']]
            wanted = ids if str(plate['number']) in values else [one for one in ids if f"{plate['number']}/{one.replace(':', '.')}" in values]
            if wanted:
                chosen[plate['number']] = [one for one in plate['objects'] if one['id'] in wanted]
        picks = [{'plate': plate, 'objects': [one['id'] for one in objects]} for plate, objects in chosen.items()]
        free = [plate for plate, objects in chosen.items() if not app.fixed(objects)]
        warning = '' if len(free) == len(picks) or not found['printer'] else (
            f"\n⚠️ What has more than one colour is set up for {found['printer']}. Open it in Bambu Studio and change the printer before you print it.")
        for pick in picks if 'sku' in entry else ():
            if pick['plate'] not in free:
                pick['colour'] = ''
        more = 'sku' in entry and sum(len(plate['objects']) for plate in found['plates']) > 1
        number = self.note(entry['heading'], {key: entry[key] for key in ('item', 'sku', 'copies') if key in entry} | {
            'picks': picks, 'free': free, 'warning': warning, 'more': more, 'profiles': [found['own_profile'], found['profile']]})
        if 'item' in entry or not free:
            return await self.add_parts(message, number)
        loaded = {slot['colour'] for slot in self.machine.slots() if slot['ready']} if self.machine else set()
        names = ', '.join(one['name'] for plate in free for one in chosen[plate])
        await self.send(f"**{entry['heading']}**\nIn which colour? Green ones are loaded in the printer.\n{names[:1000]}\n⚙️ {found['profile']}{warning}", [
            *((colour.capitalize(), f'colour:{number}:{colour}', 'green' if colour in loaded else 'grey') for colour in list(COLOURS)[:22]),
            *[('As saved in the file', f'colour:{number}:', 'grey')] * (not found['printer']), ('Never mind', 'nothing', 'grey')], message=message)

    async def add_parts(self, message, number, colour=''):
        entry = self.offered(number)
        picks = [pick | ({'colour': colour} if pick['plate'] in entry['free'] and 'sku' in entry else {}) for pick in entry['picks']]
        added = (await to_thread(app.add_item, {'picks': picks, 'copies': entry['copies'], 'replace': 'item' in entry} | (
            {'from': entry['item']} if 'item' in entry else {'sku': entry['sku']})))['ids']
        items = [item for item in await to_thread(app.load_items) if item['id'] in added]
        lines = [f"{item['left']} × {item['label'] or item['title']}, {item['colour'] or 'fixed colours'}" for item in items]
        profiles = dict.fromkeys(f"\n⚙️ {entry['profiles'][bool(item['colour'])]}" for item in items)
        await self.send('\n'.join([f"**{entry['heading']}**", '➕ Added to the queue:', *lines[:30]]) + ''.join(profiles) + entry['warning'],
                        [('Choose more parts', f'more:{number}', 'grey')] * entry['more'], message=message)

    async def more_parts(self, message, number):
        entry = self.offered(number)
        await self.ask_parts(None, self.note(entry['heading'], {'sku': entry['sku'], 'copies': entry['copies']}))

    async def close(self, message):
        await self.remove(message)

    async def use_stock(self, message, number, n):
        await to_thread(app.mark, {'ids': [self.offered(number)['stock'][int(n)]], 'event': 'stock'})
        await self.look(message, number, fresh=False)

    @staticmethod
    def saved(job):
        """Return the photo that was taken when a print ended."""
        path = app.PHOTOS / f'{job}.jpg'
        return discord.File(io.BytesIO(path.read_bytes()), 'bed.jpg') if path.is_file() else None

    async def failed(self, message, job):
        """Ask which parts of a finished print failed, if there are more than one."""
        found = app.find_job(job, 'printed')
        good = [(' · '.join(filter(None, [part['name'], part['place']])), str(n)) for n, part in enumerate(app.job_parts(found)) if not part['state']]
        if len(good) < 2:
            return await self.parts_failed(message, job, *(n for _, n in good))
        await self.send(f"**Which parts of {plain(found['name'])} failed?**\nThey go back to the queue. Pick one or more, then click beside the list.",
                        [('None, all are good', f'allgood:{job}', 'grey')], self.saved(job), message, (f'failedparts:{job}', 'Failed parts', good, True))

    async def parts_failed(self, message, job, *numbers):
        names = (await to_thread(app.parts_failed, {'job': job, 'parts': numbers}))['names']
        await self.send(f"**↩️ Failed, back in the queue: {', '.join(names)}**\nWhy did it fail?", [*reasons(job), *self.more(job)],
                        self.saved(job), message)
        if not self.busy():
            await self.offer('📋 The queue has changed', None, renew=True)

    async def all_good(self, message, job):
        await self.send(f"**✅ Finished: {plain(app.find_job(job)['name'])}**", self.more(job), self.saved(job), message)

    @staticmethod
    def more(job):
        good = any(not part['state'] for part in app.job_parts(app.find_job(job)))
        return [('Something failed', f'failed:{job}', 'grey')] * (good and app.find_job(job)['state'] == 'printed')

    async def why(self, message, job, n):
        await to_thread(app.set_reason, job, REASONS[int(n)])
        await self.send(f"**❌ Failed: {plain(app.find_job(job)['name'])}**\nReason: {REASONS[int(n)]}", self.more(job), self.saved(job), message)

    async def settle(self, message, done):
        """Wait until the printer has followed an order, and show what it does then."""
        for _ in range(20):
            if done(self.machine.trouble()):
                break
            await asyncio.sleep(1)
        trouble = self.machine.trouble()  # it is shown now, so it is no news for check_print()
        self.paused = [self.machine.report().get('subtask_id'), trouble['code']] if trouble else None
        await self.look(message, self.offered(message=message)['id'])

    async def pause(self, message, job):
        self.running(job)
        await to_thread(self.machine.pause)
        await self.settle(message, lambda trouble: trouble)

    async def answer(self, message, answer, code):
        await to_thread(self.machine.respond, answer, int(code))
        await self.settle(message, lambda trouble: not trouble or trouble['code'] != int(code))

    async def ask_skip(self, message, job):
        self.running(job)
        parts = [(' · '.join(filter(None, [part['place'], part['name']])), str(n)) for n, part in enumerate(app.job_parts(app.find_job(job)))
                 if part['ids'] and not part['state']]
        entry = self.offered(message=message)
        await self.send(f"**{entry['heading']}**\nWhich part failed? The printer leaves it out and prints the others. The places are seen from the "
                        'front of the printer.', [('Skip nothing', f"photo:{entry['id']}", 'grey')], self.plate(message), message,
                        (f'skipask:{job}', 'Part to skip', parts, False))

    async def confirm_skip(self, message, job, n):
        self.running(job)
        entry, part = self.offered(message=message), app.job_parts(app.find_job(job))[int(n)]
        await self.send(f"**{entry['heading']}**\nSkip {part['name']} ({part['place'] or 'place unknown'})? It cannot be continued afterwards.", [
            ('Yes, skip it', f'skipnow:{job}:{n}', 'red'), ('Skip nothing', f"photo:{entry['id']}", 'grey')], self.plate(message), message)

    async def skip(self, message, job, n):
        try:
            await to_thread(app.skip_part, job, n)
        finally:
            await self.look(message, self.offered(message=message)['id'])

    async def print(self, message, number, n):
        if not app.preparing.acquire(blocking=False):
            raise ValueError('Another print is being prepared. Wait until it has started.')
        try:
            entry = self.offered(number)
            if not self.machine:
                raise ValueError('The printer is not set up in config.json yet.')
            await to_thread(self.machine.check_free)
            if time.time() - entry['taken'] > PHOTO_AGE or self.machine.last_busy > entry['taken']:
                return await self.look(message, number, ASK_AGAIN)
            ids = entry['print'][int(n)]
            colour = next(item['colour'] for item in await to_thread(app.load_items) if item['id'] in ids)
            if colour:  # find out before slicing that the filament is missing
                self.machine.match([('PLA', app.COLOURS[colour][1])])
            await self.hold(message)
            own = None
            try:
                own = await self.send('**🔪 Slicing…**')
                plate = await to_thread(app.one_plate, ids)
                name = plain(plate['name'])
                later = f"\n⚠️ Did not fit on this plate, so it stays in the queue: {', '.join(plate['later'])}" if plate['later'] else ''
                self.cover = plate['picture'] and (own.id, plate['picture'])
                own = await self.send(f"**🔪 Sliced: {name}**\nAbout {length(plate['minutes'])}, {round(plate['grams'])} g\n⚙️ {plate['profile']}"
                                      f'{later}\n📤 Sending to the printer…', photo=self.plate(own), message=own)
                self.picture = None
                job = await to_thread(self.machine.start, plate['name'], plate['project'], plate['needs'])
            except Exception as e:
                if own:
                    await self.remove(own)
                await self.offer(entry['heading'], entry['all'], message, entry['extra'], problem=f'Not printed: {self.explain(e)}',
                                 news='⚠️ The print did not start', renew=True)
                return
            await to_thread(app.job_started, job, plate)
            self.remember(job, own)
            heading = f'🖨️ Printing: {name}'
            number = self.note(heading, {'all': list(plate['copies'])}, message=own)
            await self.send(f"**{heading}**\n{round(plate['grams'])} g, done <t:{int(time.time()) + plate['minutes'] * 60}:R>\n⚙️ {plate['profile']}{later}",
                            [('Photo', f'photo:{number}', 'grey'), *self.print_buttons(app.find_job(job))], self.plate(own), own)
        finally:
            app.preparing.release()

    def running(self, job):
        running = self.job()
        if not running or running['id'] != job or not self.machine.busy():
            raise ValueError('This print is not running any more.')

    async def ask_stop(self, message, job):
        self.running(job)
        entry = self.offered(message=message)
        await self.send(f"**{entry['heading']}**\nStop this print? It cannot be continued afterwards.", [
            ('Yes, stop it', f'stopnow:{job}', 'red'), ('Keep printing', f"photo:{entry['id']}", 'grey')], self.plate(message), message)

    async def stop(self, message, job):
        self.running(job)
        await to_thread(self.machine.stop)
        await self.send('**Stopping…**', photo=self.plate(message), message=message)


def start():
    async def run():
        async with Bot(app.machine) as bot:
            await bot.start(CONFIG['discord']['token'])

    def work():
        while True:
            try:
                asyncio.run(run())
            except discord.LoginFailure:
                return print('Discord bot: Discord refused the token in config.json.', flush=True)
            except discord.Forbidden:
                print(f'Discord bot: {FORBIDDEN}', flush=True)
            except Exception as e:
                print(f'Discord bot stopped: {type(e).__name__}: {e}', flush=True)
            time.sleep(60)
    threading.Thread(target=work, daemon=True).start()
