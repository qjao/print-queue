"""Print queue: lists sold prints from Shopify, opens them in Bambu Studio, and keeps a history of orders and prints."""
import csv
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import bambu
from bambu import COLOURS, CONFIG, HERE, MODEL, PROJECT

ADDRESS, PORT = os.environ.get('LISTEN', '127.0.0.1'), 8765  # the server's container sets LISTEN to 0.0.0.0
POWER = os.environ.get('POWER', '')  # address of power.py, which starts and stops Bambu Studio on the server
LIST, DATABASE, BACKUPS, PHOTOS = HERE / 'models.csv', HERE / 'history.db', HERE / 'backup', HERE / 'photos'
LIBRARY = Path(CONFIG['models_folder'])
FIELDS = 'sku', 'file', 'check', 'product', 'variant', 'shade'
MANUAL = 'reprint', 'stock', 'oneoff'  # channels of the items that were added by hand
ONE_OFFS = 'One-offs'  # the folder in the models folder for files that were sent through Discord
REASONS = 'Spaghetti', 'Came loose', 'Bad surface', 'Wrong colour or model', 'Other'
SETTINGS = {'handling_days': 3, 'day_start': 8, 'day_end': 22, 'filament_kg': 0, 'power_watts': 0, 'power_kwh': 0, 'printer_hour': 0,
            'packaging': 0, 'fee_web': 0, 'fee_web_fixed': 0, 'fee_ebay': 0, 'fee_ebay_fixed': 0}
PHOTO_AGE = 15 * 60  # seconds. After that, or after another print, the bed has to be looked at again.
PAGES = {'/': ('index.html', 'text/html'), '/page.js': ('page.js', 'text/javascript'), '/page.css': ('page.css', 'text/css')}
ORDERS = '''query($after: String, $filter: String) {
  orders(first: 10, after: $after, sortKey: UPDATED_AT, query: $filter) {
    pageInfo { hasNextPage endCursor }
    nodes {
      legacyResourceId name createdAt updatedAt cancelledAt closedAt displayFulfillmentStatus sourceName note
      currentShippingPriceSet { shopMoney { amount } }
      events(first: 50, reverse: true) { nodes { message ... on BasicEvent { action } } }
      lineItems(first: 30) {
        pageInfo { hasNextPage }
        nodes {
          id title variantTitle sku currentQuantity unfulfilledQuantity
          discountedUnitPriceAfterAllDiscountsSet { shopMoney { amount currencyCode } }
        }
      }
    }
  }
}'''
FULFILMENT = '''query($after: String) {
  orders(first: 50, after: $after, query: "fulfillment_status:unshipped,partial status:open") {
    pageInfo { hasNextPage endCursor }
    nodes { legacyResourceId fulfillmentOrders(first: 10) { nodes { id status fulfillBy } } }
  }
}'''
SENT = '''mutation($fulfillment: FulfillmentInput!) {
  fulfillmentCreate(fulfillment: $fulfillment) { userErrors { message } }
}'''
VARIANTS = '''query($after: String) {
  productVariants(first: 100, after: $after, query: "product_status:active") {
    pageInfo { hasNextPage endCursor }
    nodes { title sku selectedOptions { value } product { title } }
  }
}'''
TABLES = '''
create table if not exists items (
    id text primary key, order_name text, order_id text, date text, updated text, title text, variant text, sku text,
    quantity integer, to_send integer, price real, currency text, channel text, note text, more integer,
    pick text, origin text);
create table if not exists prints (
    item text, date text, event text, copies integer, reason text, job text);
create index if not exists prints_item on prints (item);
create table if not exists estimates (file text primary key, stamp text, minutes integer, grams real, fixed integer);
create table if not exists rolls (id text primary key, kind text, hex text, weight real, grams real, date text);
create table if not exists stock (sku text, colour text, copies integer, date text, item text);
create table if not exists announced (item text primary key);
create table if not exists offers (id integer primary key, heading text, items text, taken real, message text);
create table if not exists posts (about text primary key, message text);
create table if not exists jobs (id text primary key, name text, copies text, state text, date text, parts text);
create table if not exists dues (order_id text primary key, due text);
create table if not exists postage (order_id text primary key, paid real, label real);
create table if not exists settings (name text primary key, value real);
create table if not exists renames (batch text, old text, new text, stamp text);
'''

token = {'value': '', 'expires': 0}
syncing, listing, estimating = threading.Lock(), threading.RLock(), threading.Lock()
preparing = threading.Lock()  # held while a print is sliced and sent, so that only one starts
machine = None  # the printer, if it is set up
progress = {'text': '', 'problem': ''}  # of a print that was started on the page
bed = {'photo': None, 'taken': 0}  # the last photo for the page
shipping = {'asked': 0, 'allowed': False}
using, users = threading.Lock(), {'count': 0, 'stop': False}  # work that needs Bambu Studio, and whether to turn it off after that
windows = {'opened': 0}  # so that a print from Discord does not stop Bambu Studio while someone is using it


@contextmanager
def db():
    connection = sqlite3.connect(DATABASE, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def here(moment=None):
    """Return the time in the shop. The server's own clock runs on UTC."""
    try:
        zone = ZoneInfo(CONFIG.get('timezone', 'Europe/London'))
    except ZoneInfoNotFoundError:  # Windows has no list of time zones, but its clock is right
        zone = None
    return (moment or datetime.now(timezone.utc)).astimezone(zone)


def settings():
    with db() as d:
        return SETTINGS | {row['name']: row['value'] for row in d.execute('select * from settings')}


def set_settings(body):
    values = {name: float(body[name] or 0) for name in SETTINGS if name in body}
    if any(not 0 <= value < 1e6 for value in values.values()):
        raise ValueError('Enter positive numbers.')
    with db() as d:
        d.executemany('insert or replace into settings values (?, ?)', values.items())
    return {}


# Shopify

def post(url, body, headers={}):
    with urlopen(Request(url, body, headers), timeout=20) as reply:
        return json.load(reply)


def shopify(query, variables):
    admin = f"https://{CONFIG['store']}.myshopify.com/admin"
    if not (CONFIG['client_id'] and CONFIG['client_secret']):
        raise RuntimeError('Add client_id and client_secret to config.json, then restart the app.')
    if time.time() > token['expires']:
        login = {k: CONFIG[k] for k in ('client_id', 'client_secret')} | {'grant_type': 'client_credentials'}
        new = post(f'{admin}/oauth/access_token', urlencode(login).encode())
        token.update(value=new['access_token'], scope=new.get('scope', ''), expires=time.time() + new['expires_in'] - 60)
    reply = post(f'{admin}/api/2026-10/graphql.json', json.dumps({'query': query, 'variables': variables}).encode(),
                 {'Content-Type': 'application/json', 'X-Shopify-Access-Token': token['value']})
    if any(error.get('extensions', {}).get('code') == 'THROTTLED' for error in reply.get('errors', [])):
        time.sleep(3)
        return shopify(query, variables)
    if reply.get('errors'):
        raise RuntimeError(f"Shopify: {json.dumps(reply['errors'])[:300]}")
    return reply['data']


def sync():
    """Save every order that changed since the last time. Shopify only gives the last 60 days, so old ones stay here."""
    with syncing, db() as d:
        last, after = d.execute('select max(updated) from items').fetchone()[0], None
        if not d.execute('select 1 from postage where label is not null limit 1').fetchone():
            last = None  # the orders from before the app kept the price of their label are read once more
        while True:
            orders = shopify(ORDERS, {'after': after, 'filter': f"updated_at:>='{last}'" if last else ''})['orders']
            for order in orders['nodes']:
                paid = order['currentShippingPriceSet']['shopMoney']['amount']
                d.execute('insert or replace into postage values (?, ?, ?)', [
                    order['legacyResourceId'], float(paid), label_price(order['events']['nodes'])])
                for item in order['lineItems']['nodes']:
                    save_item(d, order, item)
            d.commit()
            if not orders['pageInfo']['hasNextPage']:
                break
            after = orders['pageInfo']['endCursor']
    read_shipping()


def label_price(events):
    """Return what the shipping labels of an order cost, or None. Shopify only says so in the order's timeline, newest first here."""
    prices = []
    for event in reversed(events):
        text = re.sub('<[^>]+>', '', event['message'])
        amount = re.search(r'\d[\d,]*\.\d\d', text)
        if event.get('action') == 'shipping_label_created_success' and amount:
            prices.append(float(amount[0].replace(',', '')))
        elif re.search(r'\bvoided\b.*\blabel', text) and prices:  # shortcut: takes off the last label, enough while an order has one at a time
            prices.pop()
    return sum(prices) if prices else None


def save_item(d, order, item):
    closed = order['cancelledAt'] or order['closedAt'] or order['displayFulfillmentStatus'] == 'FULFILLMENT_NOT_REQUIRED'
    quantity = 0 if order['cancelledAt'] else item['currentQuantity']
    unsent = min(item['unfulfilledQuantity'], quantity)
    price = item['discountedUnitPriceAfterAllDiscountsSet']['shopMoney']
    values = {
        'id': item['id'], 'order_name': order['name'], 'order_id': order['legacyResourceId'], 'date': order['createdAt'],
        'updated': order['updatedAt'], 'title': item['title'], 'variant': item['variantTitle'] or '', 'sku': item['sku'] or '',
        'quantity': quantity, 'to_send': 0 if closed else unsent, 'price': float(price['amount']),
        'currency': price['currencyCode'], 'channel': order['sourceName'] or '', 'note': order['note'] or '',
        'more': order['lineItems']['pageInfo']['hasNextPage']}
    known = d.execute('select 1 from items where id = ?', [item['id']]).fetchone()
    d.execute(f"insert or replace into items ({', '.join(values)}) values ({', '.join(f':{name}' for name in values)})", values)
    # Whatever was sent must have been printed, even if nobody clicked Printed.
    printed = d.execute("select total(copies) from prints where item = ? and event in ('printed', 'stock', 'split')", [item['id']]).fetchone()[0]
    if quantity - unsent > printed:  # an order that was already sent when first seen gets its order date
        date = order['updatedAt' if known else 'createdAt']
        d.execute("insert into prints (item, date, event, copies) values (?, ?, 'printed', ?)", [item['id'], date, quantity - unsent - printed])


def read_shipping():
    """Read by when Shopify wants orders sent. Without that permission, the dates come from the order date."""
    if time.time() - shipping['asked'] < 600:
        return
    shipping['asked'], after, dues = time.time(), None, {}
    try:
        while True:
            found = shopify(FULFILMENT, {'after': after})['orders']
            for order in found['nodes']:
                dates = [f['fulfillBy'] for f in order['fulfillmentOrders']['nodes'] if f['fulfillBy'] and f['status'] in ('OPEN', 'IN_PROGRESS', 'SCHEDULED')]
                if dates:
                    dues[order['legacyResourceId']] = here(datetime.fromisoformat(min(dates))).date().isoformat()
            if not found['pageInfo']['hasNextPage']:
                break
            after = found['pageInfo']['endCursor']
    except Exception as e:  # the orders themselves have arrived, so this never stops the rest
        if 'denied' in str(e).lower():
            shipping['allowed'], token['expires'] = False, 0  # the next try logs in again, in case the permission was added
        return
    # Without unsent orders, Shopify does not say that the permission is missing.
    shipping['allowed'] = 'write_merchant_managed_fulfillment_orders' in token.get('scope', '')
    if not shipping['allowed']:
        token['expires'] = 0  # the next try logs in again, in case the permission was added
    with db() as d:
        d.execute('delete from dues')
        d.executemany('insert into dues values (?, ?)', dues.items())


def mark_sent(body):
    """Tell Shopify that everything in an order was sent."""
    lines = [item for item in load_items() if item['order_id'] == body['order_id'] and item['to_send'] and item['channel'] not in MANUAL]
    if not lines or any(item['left'] for item in lines) or parts_missing().get(body['order_id']):
        raise ValueError('Not everything in this order is printed yet.')
    if lines[0]['more']:
        raise ValueError('This order has more than 30 lines, so send it in Shopify.')
    number, company = (str(body.get(key) or '').strip() for key in ('tracking', 'company'))
    try:
        found = shopify('query($id: ID!) { order(id: $id) { fulfillmentOrders(first: 10) { nodes { id status } } } }',
                        {'id': f"gid://shopify/Order/{int(body['order_id'])}"})['order']['fulfillmentOrders']['nodes']
        ready = [{'fulfillmentOrderId': f['id']} for f in found if f['status'] in ('OPEN', 'IN_PROGRESS')]
        if not ready:
            raise ValueError('Shopify has nothing left to send in this order.')
        fulfilment = {'lineItemsByFulfillmentOrder': ready, 'notifyCustomer': bool(body.get('notify'))}
        if number:
            fulfilment['trackingInfo'] = {'number': number} | ({'company': company} if company else {})
        problems = shopify(SENT, {'fulfillment': fulfilment})['fulfillmentCreate']['userErrors']
    except RuntimeError as e:
        if 'denied' not in str(e).lower():
            raise
        raise ValueError('Shopify does not let this app mark orders as sent yet. It needs the scopes read_merchant_managed_fulfillment_orders '
                         'and write_merchant_managed_fulfillment_orders. Until then, mark the order as sent in Shopify.')
    if problems:
        raise ValueError(f"Shopify did not accept it: {problems[0]['message']}")
    sync()
    return {}


def store_variants():
    """Return every variant that is for sale."""
    after, variants = None, []
    while True:
        try:
            found = shopify(VARIANTS, {'after': after})['productVariants']
        except RuntimeError as e:
            if 'ACCESS_DENIED' not in str(e):
                raise
            token['expires'] = 0  # the next try logs in again, with the new permission
            raise ValueError('Shopify does not let this app read your products yet. In the Shopify Dev Dashboard, open your app, create '
                             'a version that also has the scope read_products, and release it. Then open the app in your Shopify admin '
                             'and approve the change right away: new orders can stay out until you do.')
        variants += found['nodes']
        if not found['pageInfo']['hasNextPage']:
            return variants
        after = found['pageInfo']['endCursor']


# Models: models.csv links each SKU, without its colour, to a file

def identify(sku, variant):
    """Return (sku without its colour, colour name or ''). A version after the colour stays: X_red-2 gives X-2."""
    ending = re.search(rf"_({'|'.join(COLOURS)})(-\d+)?$", sku, re.I)
    options = [option.strip().lower() for option in variant.split('/')]
    # The variant title wins: orders placed before a SKU was corrected can still name the wrong colour.
    colour = next((option for option in options if option in COLOURS), ending[1].lower() if ending else '')
    return (sku[:ending.start()] + (ending[2] or '') if ending else sku), colour


def shaded(model, colour):
    """Return the filament for a sold colour: a model whose shade is 'sky blue' is printed in that when it is sold as 'blue'."""
    shade = (model or {}).get('shade') or ''
    return shade if colour and shade in COLOURS and shade.endswith(f' {colour}') else colour


def read_list():
    with open(LIST, encoding='utf-8-sig', errors='replace', newline='') as f:
        return [dict.fromkeys(FIELDS, '') | {key: value or '' for key, value in row.items() if key} for row in csv.DictReader(f)]


def write_list(rows):
    temp = LIST.with_suffix('.tmp')
    with open(temp, 'w', encoding='utf-8-sig', newline='') as f:
        out = csv.DictWriter(f, list(dict.fromkeys([*FIELDS, *(key for row in rows for key in row)])), restval='')
        out.writeheader()
        out.writerows(rows)
    try:
        os.replace(temp, LIST)
    except PermissionError:
        temp.unlink()
        raise ValueError('models.csv is open in another program, such as Excel. Close it there and try again.')


def locate(name):
    """Return the path of a linked file, or None. Files of this app come first, then the models folder."""
    for root in (HERE, LIBRARY):
        path = Path(os.path.normpath(root / name))  # takes out any '..' without asking the network drive
        if name.lower().endswith('.3mf') and path.is_relative_to(root) and path.is_file():
            return path


def stamp(path):
    stat = path.stat()
    return f'{stat.st_size}-{stat.st_mtime_ns // 1000}'  # Windows and Linux agree up to microseconds


def label(row):
    """Product and variant, without colour, for example: GameCube Support, Prism, Original."""
    return ', '.join(filter(None, [CONFIG.get('short_names', {}).get(row['product'], row['product']), row['variant']]))


def load_models():
    with db() as d:
        estimates = {row['file']: row for row in d.execute('select * from estimates')}
    models, rows = {}, read_list()
    with ThreadPoolExecutor(16) as pool:  # the models folder can be a slow network drive
        stamps = pool.map(lambda row: (path := locate(row['file'])) and (found := stamp(path)) and (found, *bambu.sizes(path, found)), rows)
    for row, about in zip(rows, stamps):
        found, plates, pieces = about or ('', 1, 1)
        known = estimates.get(row['file'])
        fresh = found and known and known['stamp'] == found
        models[row['sku']] = row | {
            'label': label(row), 'one_off': row['file'].startswith(f'{ONE_OFFS}/'), 'plates': plates, 'pieces': pieces, 'found': bool(found), 'stamp': found or '', 'estimated': bool(fresh),
            'minutes': known['minutes'] if fresh else None, 'grams': known['grams'] if fresh else None,
            'fixed': bool(known['fixed']) if fresh else None}
    return models


def get_models():
    files = [path.relative_to(LIBRARY).as_posix() for path in LIBRARY.rglob('*.3mf')]
    files += [path.relative_to(HERE).as_posix() for path in (HERE / 'models').glob('*.3mf')]
    with db() as d:
        undo = d.execute('select count(*) from renames where batch = (select max(batch) from renames)').fetchone()[0]
    return {'models': list(load_models().values()), 'files': sorted(files, key=str.lower), 'undo': undo}


def save_model(body):
    row = {field: str(body.get(field) or '').strip() for field in FIELDS}
    row['file'] = row['file'].replace('\\', '/')
    if row['file'].lower().startswith(LIBRARY.as_posix().lower() + '/'):  # a full path was pasted
        row['file'] = row['file'][len(LIBRARY.as_posix()) + 1:]
    if not row['sku']:
        raise ValueError('Enter a SKU.')
    if row['shade'] and row['shade'] not in COLOURS:
        raise ValueError(f"{row['shade']} is not one of the colours in config.json.")
    if row['file']:
        path = locate(row['file'])
        if not path:
            raise ValueError(f"There is no 3MF file {row['file']} in the models folder.")
        bambu.read(path)
    with listing:
        rows, old = read_list(), body.get('old')
        if row['sku'] != old and any(r['sku'] == row['sku'] for r in rows):
            raise ValueError(f"{row['sku']} is already in the list.")
        if old:
            rows = [r | row if r['sku'] == old else r for r in rows]
            with db() as d:
                d.execute('update stock set sku = ? where sku = ?', [row['sku'], old])
                before = next((r['shade'] for r in read_list() if r['sku'] == old), '')
                if row['shade'] != before:  # the parts on the shelf still count for the orders of that colour
                    sold = (row['shade'] or before).split()[-1]
                    d.execute('update stock set colour = ? where sku = ? and colour in (?, ?)', [row['shade'] or sold, row['sku'], sold, before])
        else:
            rows.append(row)
        write_list(rows)
    start_estimates()
    return {}


def delete_model(body):
    with listing:
        write_list([row for row in read_list() if row['sku'] != body['sku']])
    return {}


def check_store():
    """Compare the store with the list: fill in empty product and variant names, and report what is missing."""
    live, without_sku = {}, {}
    for variant in store_variants():
        options, title = [option['value'] for option in variant['selectedOptions']], variant['product']['title']
        name = ', '.join(o for o in options if o.lower() not in COLOURS and o != 'Default Title')
        if variant['sku']:
            live[identify(variant['sku'], variant['title'])[0]] = {'product': title, 'variant': name}
        else:
            without_sku.setdefault(title, []).append(name)
    with listing:
        rows = read_list()
        filled = [row | {key: row[key] or live.get(row['sku'], {}).get(key, '') for key in ('product', 'variant')} for row in rows]
        if filled != rows:
            write_list(filled)
    known = {row['sku'] for row in rows}
    return {
        'missing': [{'sku': sku, **names} for sku, names in live.items() if sku not in known],
        'gone': sorted({row['sku'] for row in rows if not row['file'].startswith(f'{ONE_OFFS}/')} - set(live)),
        'without_sku': [{'product': title, 'variants': len(names), 'options': sorted(set(names))} for title, names in without_sku.items()]}


# One-off files, and choosing what to print of a file

def add_one_off(name, data):
    """Keep a 3MF file in its own folder and in the model list. Return its SKU. The same file is only kept once."""
    if not name.lower().endswith('.3mf'):
        raise ValueError(f'{name} is not a 3MF file. Save it as a project in Bambu Studio, or download the 3MF.')
    stem = re.sub(r'\s+', ' ', re.sub(r'[^\w .()-]', ' ', name[:-4].replace('_', ' '))).strip(' .')[:80].strip(' .') or 'Print'
    folder = LIBRARY / ONE_OFFS
    try:
        folder.mkdir(exist_ok=True)
        temp = folder / f'{uuid.uuid4()}.part'
        temp.write_bytes(data)
    except OSError as e:
        raise ValueError(f'Cannot save in the models folder: {e}')
    try:
        try:
            pieces = bambu.outline(temp, stamp(temp))
        except (BadZipFile, KeyError, ValueError):
            raise ValueError(f'{name} is not a Bambu Studio project. Open it in Bambu Studio, save it as a project and send that.')
        if not pieces:
            raise ValueError(f'{name} has nothing on its plates. If it is a sliced file, send the project itself.')
        with listing:
            rows, n = read_list(), 1
            while True:
                own = f'{stem} ({n})' if n > 1 else stem
                target, linked = folder / f'{own}.3mf', f'{ONE_OFFS}/{own}.3mf'
                row = next((row for row in rows if row['file'].lower() == linked.lower()), None)
                same = target.is_file() and target.read_bytes() == data
                if same and row:
                    return row['sku']
                if same or not row and not target.exists():
                    break
                n += 1
            skus, first = {row['sku'] for row in rows}, 'ONEOFF-' + re.sub(r'[\W_]+', '-', own).strip('-')  # without '_', so that no colour is read from it
            sku = next(sku for sku in (first, *(f'{first}-v{n}' for n in range(2, 1000))) if sku not in skus)
            if not same:
                os.replace(temp, target)
            write_list([*rows, dict.fromkeys(FIELDS, '') | {'sku': sku, 'file': linked, 'product': own}])
    finally:
        temp.unlink(missing_ok=True)
    start_estimates()
    return sku


def get_parts(body):
    """Return what can be chosen of a model, or of an item in the queue: its plates with their objects."""
    if body.get('item'):
        about = next((item for item in load_items() if item['id'] == body['item']), None)
    else:
        about = load_models().get(body['sku'])
    if not about:
        raise ValueError('This is not in the list any more.')
    path, pick = find(about | {'key': about.get('key') or about.get('sku')}), about.get('pick')
    plates = bambu.outline(path, stamp(path))
    if pick:
        plates = [plate | {'objects': [one for one in plate['objects'] if one['id'] in pick['objects']]} for plate in plates if plate['number'] == pick['plate']]
    with ZipFile(path) as z:
        saved = json.loads(z.read(PROJECT))
    printer, wanted = saved['printer_settings_id'], bambu.base_settings()['printer_settings_id']
    one, own = bambu.profiles(saved)
    return {'plates': [plate | {'objects': [one | {'colour': bambu.shade(one['hexes'][0]) if one['hexes'] else ''} for one in plate['objects']]} for plate in plates],
            # A printer is only named if its settings cannot be changed to those of the shop's printer
            'printer': '' if printer == wanted or bambu.converts(saved) else printer, 'profile': one, 'own_profile': own}


def fixed(objects):
    """Whether these objects have more than one colour, so that they can only be printed as they were saved."""
    return len({slot for one in objects for slot in one['slots']}) > 1 or any(one['painted'] for one in objects)


def picks(body, plates):
    """Return a pick for each plate that something was chosen of, or None for a file that is printed as a whole."""
    chosen = body.get('picks') or [{'plate': plate['number'], 'objects': [one['id'] for one in plate['objects']]} for plate in plates]
    found, known = [], {plate['number']: plate for plate in plates}
    for pick in chosen:
        plate = known.get(pick['plate'])
        objects = [one for one in plate['objects'] if one['id'] in pick['objects']] if plate else []
        if not objects or len(objects) != len(set(pick['objects'])):
            raise ValueError('These parts are not in the file. Choose them again.')
        whole = len(objects) == len(plate['objects'])
        name = plate['name'] if whole and len(plates) > 1 else ', '.join(one['name'] for one in objects)
        found.append({'plate': pick['plate'], 'objects': [one['id'] for one in objects], 'name': name if len(name) <= 80 else f'{len(objects)} parts',
                      'all': whole and len(plates) == 1} | ({'colour': pick['colour']} if 'colour' in pick else {}))
    return found


def pick_key(file, pick):
    """Return the name under which the estimate for a part of a file is kept."""
    return f"{file}|{pick['plate']}|{','.join(pick['objects'])}"


# Renaming the linked files and the objects inside them

def new_stem(row):
    parts = [CONFIG.get('short_names', {}).get(row['product'], row['product']), row['variant'], row['sku']]
    name = re.sub(r'[/\\:|]', '-', re.sub(r'["<>?*]', '', ' - '.join(filter(None, parts))))  # not allowed in file names
    return re.sub(r'\s+', ' ', name).strip(' .')


def rename_plan():
    changes, seen = [], set()
    for row in read_list():
        path = locate(row['file']) if row['file'] else None
        # A file that two SKUs share is named after the first. One-offs keep the name they were sent with.
        if not path or not row['product'] or path in seen or row['file'].startswith(f'{ONE_OFFS}/'):
            continue
        seen.add(path)
        stem = new_stem(row)
        files = bambu.read(path)
        before, after = (bambu.object_names(f[MODEL]) for f in (files, bambu.name_objects(files, stem)))
        if path.stem != stem or before != after:
            changes.append({'sku': row['sku'], 'old': row['file'], 'new': str(Path(row['file']).with_name(f'{stem}.3mf').as_posix()),
                            'objects': list(dict.fromkeys(before))})
    return changes


def rename_files():
    with listing:
        rows = read_list()
        write_list(rows)  # if models.csv is locked, stop now and not halfway
        batch, done, problems = now().replace(':', ''), {}, []
        for change in rename_plan():
            source = locate(change['old'])
            target = source.with_name(Path(change['new']).name)
            temp = target.with_suffix('.renaming')
            try:
                if target.exists() and not target.samefile(source):
                    raise ValueError('another file already has the new name')
                backup = BACKUPS / batch / change['old']
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, backup)
                files = bambu.name_objects(bambu.read(source), target.stem)
                bambu.save(files, temp)
                if bambu.read(temp) != files:
                    raise ValueError('the new copy could not be verified')
                old_stamp = stamp(source)
                if target.name.lower() != source.name.lower():
                    os.rename(temp, target)
                    try:
                        source.unlink()
                    except OSError:  # open in another program: keep the old file as it was
                        target.unlink()
                        raise
                else:
                    os.replace(temp, source)
                    os.rename(source, target)  # at most the capitals change
                done[change['old']] = change['new']
                with db() as d:
                    d.execute('insert into renames values (?, ?, ?, ?)', [batch, change['old'], change['new'], stamp(target)])
                    d.execute('update or replace estimates set file = ?, stamp = ? where file = ? and stamp = ?',
                              [change['new'], stamp(target), change['old'], old_stamp])
            except (OSError, ValueError) as e:
                temp.unlink(missing_ok=True)
                problems.append(f"{change['old']}: {e}")
        relink(rows, done)
    return {'renamed': len(done), 'problems': problems}


def relink(rows, names):
    write_list([row | {'file': names.get(row['file'], row['file'])} for row in rows])


def undo_rename():
    with listing:
        rows = read_list()
        write_list(rows)
        with db() as d:
            changes = d.execute('select * from renames where batch = (select max(batch) from renames)').fetchall()
        done, problems = {}, []
        for change in changes:
            path = locate(change['new'])
            try:
                if not path:
                    raise ValueError('the file is gone')
                old, new_stamp = path.with_name(Path(change['old']).name), stamp(path)
                if old.exists() and not old.samefile(path):
                    raise ValueError('another file already has the old name')
                if new_stamp == change['stamp']:
                    temp = old.with_suffix('.renaming')
                    shutil.copy2(BACKUPS / change['batch'] / change['old'], temp)
                    os.replace(temp, old)
                    if old != path:
                        path.unlink()
                else:  # edited since: keep the edits, only the file name goes back
                    os.rename(path, old)
                done[change['new']] = change['old']
                with db() as d:
                    d.execute('delete from renames where batch = ? and new = ?', [change['batch'], change['new']])
                    d.execute('update or replace estimates set file = ?, stamp = ? where file = ? and stamp = ?',
                              [change['old'], stamp(old), change['new'], new_stamp])
            except (OSError, ValueError) as e:
                problems.append(f"{change['new']}: {e}")
        relink(rows, done)
    start_estimates()
    return {'renamed': len(done), 'problems': problems}


# Items: sold lines from Shopify, plus reprints and stock prints added on the page

def left_to_print():
    """Return how many copies of each item in the queue are left. The bot asks often, so this does not look at the models folder."""
    with db() as d:
        return {row['id']: row['many'] for row in d.execute("""
            select id, min(to_send, quantity - coalesce((
                select sum(copies) from prints where item = items.id and event in ('printed', 'stock', 'split')), 0)) as many
            from items where many > 0""")}


def workdays(start, days):
    """Return the date that is this many working days after another."""
    while days > 0:
        start += timedelta(1)
        days -= start.weekday() < 5
    return start


def load_items():
    models, stock, left, handling = load_models(), stock_left(), left_to_print(), settings()['handling_days']
    photos = {path.stem for path in PHOTOS.glob('*.jpg')} if PHOTOS.is_dir() else set()
    pictures, today = {}, here().date().isoformat()
    with db() as d:
        rows = [dict(row) for row in d.execute('select * from items order by date, id')]
        dues = dict(d.execute('select order_id, due from dues').fetchall())
        postage = {row['order_id']: row for row in d.execute('select * from postage')}
        estimates = {row['file']: row for row in d.execute('select * from estimates')} if any(row['pick'] for row in rows) else {}
        average = d.execute('select avg(label) from postage').fetchone()[0] or 0
        for job in d.execute("select id, copies, parts from jobs where state = 'printed' order by date"):
            good = {part['item'] for part in job_parts(job) if not part['state']}
            for number in good if job['id'] in photos else ():
                pictures.setdefault(number, []).append(job['id'])
        events = {}
        for event in d.execute('select * from prints order by date'):
            events.setdefault(event['item'], []).append({key: event[key] for key in ('date', 'event', 'copies', 'reason')})
    unsent = {row['order_id'] for row in rows if row['to_send']}
    for item in rows:
        item['key'], item['colour'] = identify(item['sku'], item['variant'])
        item['title'] = re.sub(r'\[[^\]]*\]$', '', item['title'])  # eBay repeats the variant here
        model = models.get(item['key'], {})
        item['colour'] = shaded(model, item['colour'])
        item['hex'] = COLOURS[item['colour']][1] if item['colour'] else ''
        for key in ('file', 'check', 'label', 'found', 'stamp', 'minutes', 'grams', 'estimated', 'plates', 'pieces'):
            item[key] = model.get(key)
        pick = item['pick'] = json.loads(item['pick'] or 'null')
        if pick:
            known = estimates.get(pick_key(item['file'], pick))
            fresh = item['estimated'] = bool(known and known['stamp'] == item['stamp'])
            item |= {'minutes': known['minutes'] if fresh else None, 'grams': known['grams'] if fresh else None, 'plates': 1, 'pieces': len(pick['objects']),
                     'title': f"{item['title']}: {pick['name']}", 'label': f"{item['label'] or item['title']}: {pick['name']}"}
        item['events'] = events.get(item['id'], [])
        item['left'] = left.get(item['id'], 0)
        item['stock'] = 0 if item['channel'] == 'stock' or pick else stock.get((item['key'], item['colour']), 0)
        item['photos'] = pictures.get(item['id'], [])
        # For the whole order: what the customer paid for the postage, and what its label cost
        paid = None if item['channel'] in MANUAL else postage.get(item['order_id'])
        item['postage'], item['shipping'], item['shipping_from'] = paid['paid'] if paid else 0, 0, ''
        if paid and paid['label'] is not None:
            item['shipping'], item['shipping_from'] = paid['label'], 'label'
        elif paid and item['order_id'] in unsent:  # it is not bought yet
            item['shipping'], item['shipping_from'] = average, 'average'
        waiting = item['channel'] not in ('stock', 'oneoff') and (item['left'] or item['to_send'] and item['channel'] != 'reprint')
        item['due'] = '' if not waiting else (item['channel'] != 'reprint' or item['origin']) and dues.get(item['order_id']) or workdays(
            here(datetime.fromisoformat(item['date'])).date(), handling).isoformat()
        item['late'] = '' if not item['due'] or item['due'] > today else 'today' if item['due'] == today else 'late'
    return rows


def get_queue():
    problem = ''
    try:
        sync()
    except HTTPError as e:
        problem = f'Shopify answered {e.code} {e.reason}. Check store, client_id and client_secret in config.json.'
    except Exception as e:
        problem = f'Could not load new orders: {e}'
    items = [item for item in load_items() if item['left'] or item['to_send'] and item['channel'] not in MANUAL]
    items.sort(key=urgency)
    return {'problem': problem, 'items': items, 'filament': filament_left(), 'sending': shipping['allowed'], 'store': CONFIG['store']}


def urgency(item):
    return item['due'] or '9999', item['date']


def get_orders():
    return {'items': load_items(), 'store': CONFIG['store']}


def add_item(body):
    """Add a reprint of an item, or a print of a model, to the queue. With 'picks' it is only some parts of the file, with a line for
    each plate. With 'replace', those take the place of copies of the item that are still in the queue."""
    copies = int(body['copies'])
    if not 1 <= copies <= 50:
        raise ValueError('Enter 1 to 50 copies.')
    replace, models = body.get('replace'), load_models()
    if body.get('from'):
        with db() as d:
            sold = d.execute('select * from items where id = ?', [body['from']]).fetchone()
        if not sold:
            raise ValueError('This is not in the list any more.')
        name, own = sold['order_name'].removesuffix(' reprint'), sold['channel'] in MANUAL[1:]
        key, colour = identify(sold['sku'], sold['variant'])
        model, rest = models.get(key, {}), ' / '.join(option for option in sold['variant'].split(' / ') if option.lower() not in COLOURS)
        item = {key: sold[key] for key in ('title', 'variant', 'sku', 'order_id', 'pick')} | {
            'order_name': name if own or replace else f'{name} reprint', 'channel': sold['channel'] if own else 'reprint'}
        if replace and copies > left_to_print().get(sold['id'], 0):
            raise ValueError('There are not that many left in the queue.')
    else:
        model, colour, key = models[body['sku']], body.get('colour', ''), body['sku']
        rest = model['variant']
        item = {'title': model['product'] or model['sku'], 'sku': model['sku'], 'order_id': '', 'order_name': 'One-off' if model['one_off'] else 'Stock',
                'variant': ' / '.join(filter(None, [colour.capitalize(), rest])), 'channel': 'oneoff' if model['one_off'] else 'stock', 'pick': None}
    chosen = [None]
    if body.get('picks') or model.get('plates', 1) > 1 and not item['pick']:
        chosen = picks(body, get_parts({'item': body['from']} if body.get('from') else {'sku': body['sku']})['plates'])
    lines = []
    for pick in chosen:
        line = item | {'id': f'manual-{uuid.uuid4()}', 'date': sold['date'] if replace else now(), 'quantity': copies, 'to_send': copies, 'price': 0,
                       'origin': sold['id'] if replace else None}
        wanted = pick.pop('colour', None) if pick else None
        if (wanted or colour) and (wanted or colour) not in COLOURS:
            raise ValueError(f'{wanted or colour} is not one of the colours in config.json.')
        if wanted is not None and wanted != colour:
            line |= {'sku': key, 'variant': ' / '.join(filter(None, [wanted.capitalize(), rest]))}
        if pick and not (pick.pop('all') and not item['pick']):  # all of a file with one plate is an ordinary print
            line['pick'] = json.dumps(pick)
        lines.append(line)
    with db() as d:
        d.executemany(f"insert into items ({', '.join(lines[0])}) values ({', '.join(f':{key}' for key in lines[0])})", lines)
        if replace:
            d.execute("insert into prints (item, date, event, copies) values (?, ?, 'split', ?)", [sold['id'], now(), copies])
    if any(line['pick'] for line in lines):
        start_estimates()
    return {'id': lines[0]['id'], 'ids': [line['id'] for line in lines]}


def remove_item(body):
    with db() as d:
        row = d.execute(f"select origin from items where id = ? and channel in {MANUAL}", [body['id']]).fetchone()
        if row:
            forget(d, [body['id']])
            # Once the last of the parts that took the place of an item is gone, that item is in the queue again
            if row['origin'] and not d.execute('select 1 from items where origin = ?', [row['origin']]).fetchone():
                d.execute("delete from prints where item = ? and event = 'split'", [row['origin']])
    return {}


def forget(d, ids):
    """Remove items that were added by hand, with the lines for their parts."""
    for number in ids:
        forget(d, [row['id'] for row in d.execute('select id from items where origin = ?', [number]).fetchall()])
        d.execute('delete from prints where item = ?', [number])
        d.execute('delete from items where id = ?', [number])


def mark(body):
    """Note what happened to items. 'copies' can hold how many of each were printed, if not all that were left."""
    items, stock, date = {item['id']: item for item in load_items()}, stock_left(), now()
    with db() as d:
        for item in (items[number] for number in body['ids']):
            if body['event'] == 'undo':
                d.execute("delete from prints where item = ? and event in ('printed', 'stock', 'split')", [item['id']])
                forget(d, [row['id'] for row in d.execute("""select id from items where origin = ? and id not in (
                    select item from prints where event in ('printed', 'split'))""", [item['id']]).fetchall()])
                d.execute('delete from stock where item = ?', [item['id']])  # used parts go back on the shelf
            elif body['event'] == 'stock':
                part = item['key'], item['colour']
                copies = min(item['left'], stock.get(part, 0))
                if copies < 1:
                    raise ValueError('There is no printed part left in stock for this.')
                stock[part] -= copies
                d.execute("insert into prints (item, date, event, copies) values (?, ?, 'stock', ?)", [item['id'], now(), copies])
                d.execute('insert into stock values (?, ?, ?, ?, ?)', [*part, -copies, now(), item['id']])
            elif body['event'] == 'failed':
                copies = max(1, int(body.get('copies', {}).get(item['id'], 1)))
                d.execute("insert into prints values (?, ?, 'failed', ?, ?, ?)", [
                    item['id'], date, copies, body.get('reason'), body.get('job')])
            elif body['event'] == 'printed' and item['left']:
                copies = min(item['left'], body.get('copies', {}).get(item['id'], item['left']))
                d.execute("insert into prints (item, date, event, copies) values (?, ?, 'printed', ?)", [item['id'], date, copies])
                if item['channel'] == 'stock' and not item['pick']:  # a part of a model is not one to sell
                    d.execute('insert into stock values (?, ?, ?, ?, ?)', [item['key'], item['colour'], copies, date, item['id']])
    return {'date': date}


# Stock: printed parts on the shelf. Each row adds or takes some, so an undone order gives its parts back.

def stock_left():
    with db() as d:
        return {(row['sku'], row['colour']): row['copies'] for row in d.execute(
            'select sku, colour, sum(copies) as copies from stock group by sku, colour having sum(copies) > 0')}


def get_stock():
    models = load_models()
    return {'models': [{key: row[key] for key in ('sku', 'label', 'fixed', 'found')} for row in models.values()], 'items': [
        {'label': sku, 'file': '', 'found': False, 'stamp': '', 'minutes': None, 'grams': None, 'fixed': None} | models.get(sku, {}) |
        {'sku': sku, 'colour': colour, 'hex': COLOURS[colour][1] if colour in COLOURS else '', 'copies': copies}
        for (sku, colour), copies in stock_left().items()]}


def change_stock(body):
    sku, copies, models = body['sku'], int(body['add']), {row['sku']: row for row in read_list()}
    colour = shaded(models.get(sku), body['colour'])
    if sku not in models and (sku, colour) not in stock_left():
        raise ValueError(f'{sku} is not in the model list.')
    if colour and colour not in COLOURS:
        raise ValueError(f'{colour} is not one of the colours in config.json.')
    if stock_left().get((sku, colour), 0) + copies < 0 or abs(copies) > 1000:
        raise ValueError('That is not a possible number of parts.')
    with db() as d:
        d.execute('insert into stock values (?, ?, ?, ?, ?)', [sku, colour, copies, now(), ''])
    return {}


def note_rolls():
    """Remember the rolls that the printer recognises, so that they are still known once they are taken out. Return what is in it."""
    slots, today = machine.slots() if machine else [], str(here().date())
    with db() as d:
        known = {row['id']: row for row in d.execute('select * from rolls')}
        for slot in slots:
            old = known.get(slot['roll'])
            if not slot['roll'] or old and old['date'] == today and slot['grams'] in (None, old['grams']):
                continue
            if d.execute('insert or ignore into rolls (id, kind, hex, weight, grams) values (?, ?, ?, ?, ?)', [
                    slot['roll'], slot['kind'], slot['hex'].upper(), slot['weight'] or 1000, slot['weight'] or 1000]).rowcount and slot['grams'] is not None:
                # A roll that was entered as a spare is in the printer now, so it must not count twice
                d.execute("""delete from rolls where id = (select id from rolls where id like 'spare-%' and kind = ? and hex = ? and abs(grams - ?) <= 100
                    order by abs(grams - ?) limit 1)""", [slot['kind'], slot['hex'].upper(), slot['grams'], slot['grams']])
            d.execute('update rolls set grams = coalesce(?, grams), date = ? where id = ?', [slot['grams'], today, slot['roll']])
    return slots


def rolls():
    """Return every known roll: 'place' is its slot in the printer, or None for one on the shelf."""
    slots = note_rolls()
    inside = {slot['roll']: slot for slot in slots if slot['roll']}
    with db() as d:
        found = [dict(row) for row in d.execute('select * from rolls order by date, grams')]
    # A roll without a tag is only known while it is in the printer, which cannot weigh it
    found += [{'id': '', 'kind': slot['kind'], 'hex': slot['hex'].upper(), 'weight': None, 'grams': slot['grams'], 'date': None, 'slot': slot} for slot in slots if not slot['roll']]
    for roll in found:
        slot = roll.pop('slot', None) or inside.get(roll['id'])
        roll |= {'place': slot['place']['slot_id'] + 1 if slot else None, 'ready': bool(slot and slot['ready']), 'colour': bambu.shade(roll['hex']),
                 'name': kinds().get(roll['kind'], {}).get(roll['hex'], '')}
    return [roll for roll in found if roll['place'] or roll['grams'] > 0]


@cache
def kinds():
    """The colours that Bambu Lab sells of each kind of filament, and the shop's own for other brands."""
    return json.loads((HERE / 'filaments.json').read_text('utf-8')) | {'Other brand': {value.upper(): name.capitalize() for name, (_, value) in COLOURS.items()}}


def filament_left():
    """Grams left of each colour on all rolls together, for the colours whose rolls are all weighed."""
    left = {}
    for roll in rolls():
        left.setdefault(roll['colour'], []).append(roll['grams'])
    return {colour: round(sum(grams)) for colour, grams in left.items() if colour and None not in grams}


def get_filament():
    return {'rolls': rolls(), 'kinds': kinds(), 'problem': machine.problem if machine else ''}


def set_filament(body):
    """Add spare rolls, or correct or remove one."""
    with db() as d:
        if body.get('remove'):
            d.execute('delete from rolls where id = ?', [body['id']])
            return {}
        grams, copies = float(body['grams']), int(body.get('copies', 1))
        if not 0 <= grams <= 10000 or not 1 <= copies <= 50:
            raise ValueError('Enter 0 to 10000 grams, and 1 to 50 rolls.')
        if 'id' in body:
            d.execute('update rolls set grams = ? where id = ?', [grams, body['id']])
        elif body['hex'] not in kinds().get(body['kind'], {}) or not grams:
            raise ValueError('Choose a kind and a colour, and enter the grams.')
        else:
            for _ in range(copies):
                d.execute('insert into rolls values (?, ?, ?, ?, ?, ?)', [f'spare-{uuid.uuid4()}', body['kind'], body['hex'], max(grams, 1000), grams, str(here().date())])
    return {}


# Opening prints in Bambu Studio

def power(action=''):
    """Start or stop the server's bambustudio container, or only return its state: 'running', 'stopped' or '' if unknown."""
    if not POWER:
        return ''
    try:
        with urlopen(Request(f'{POWER}/{action}', b'' if action else None), timeout=70) as reply:
            return reply.read().decode()
    except HTTPError as e:
        raise ValueError(e.read().decode())
    except OSError:
        if action:
            raise ValueError('Cannot start or stop Bambu Studio: the print-queue-power container does not answer.')
        return ''


def wake():
    """Start Bambu Studio's container if it is off, and wait until it can take work."""
    if not POWER or bambu.online():
        return
    power('start')
    limit = time.time() + 90
    while not bambu.online():
        if time.time() > limit:
            raise ValueError('Bambu Studio has started, but the print queue helper in it does not answer.')
        time.sleep(1)


def get_studio():
    try:
        return {'state': power()}
    except ValueError as e:
        return {'state': '', 'problem': str(e)}


def set_studio(body):
    if body['on']:
        windows['opened'] += 1
        wake()
    else:
        power('stop')
    return get_studio()


def find(item):
    if not item['file']:
        raise ValueError(f"No model is linked to {item['key'] or 'this item, because it has no SKU'}. Add it on the Models page.")
    source = locate(item['file'])
    if not source:
        raise ValueError(f"Cannot find {item['file']}. Is the models folder connected?")
    return source


def choose(ids):
    """Return the items and their one colour."""
    items = {item['id']: item for item in load_items()}
    chosen = [items[number] for number in ids]
    colours = {item['colour'] for item in chosen}
    if len(colours) != 1 or len(chosen) > 1 and '' in colours:
        raise ValueError('Only prints of the same colour can be opened together.')
    return chosen, colours.pop()


def title(item, extra=''):
    return f"{item['order_name']}{extra} {item['label'] or item['title']}"


def separate(item, copies):
    """Return a project for each copy, with its own object names."""
    files = bambu.recolour(find(item), item['colour'], item['pick'])
    return [bambu.name_objects(files, title(item, f' ({n} of {copies})' if copies > 1 else '')) for n in range(1, copies + 1)]


def printers(files):
    """Return the printer that a project was saved for, and the shop's printer."""
    with ZipFile(HERE / 'base.3mf') as base:
        return [json.loads(data)['printer_settings_id'] for data in (files[PROJECT], base.read(PROJECT))]


def open_items(body):
    """Open every copy that is left of the chosen items as separate objects, and return a note for the user."""
    chosen, colour = choose(body['ids'])
    windows['opened'] += 1
    wake()
    first = chosen[0]
    copies = {item['id']: item['left'] or 1 for item in chosen}
    total, note = sum(copies.values()), ''
    name = f'{title(first)} {colour}'
    if colour and total > 1:
        parts = [part for item in chosen for part in separate(item, copies[item['id']])]
        try:
            files, plates = bambu.arrange(bambu.combine(parts))
            orders = ' '.join(dict.fromkeys(item['order_name'] for item in chosen))
            name = f"{total} {colour} {time.strftime('%H%M%S')} {orders}"
            note = f"{total} {colour} prints are opening on {plates} plate{'s' * (plates > 1)}. Each one can be cancelled on its own."
        except bambu.TooBig as e:
            if len(chosen) > 1:
                raise ValueError(f'{e} Untick it and open it on its own.')
            files = bambu.name_objects(bambu.recolour(find(first), colour, first['pick']), title(first))
            note = f'Only one fits on a plate. Print it {total} times.'
    elif colour:
        files = bambu.name_objects(bambu.recolour(find(first), colour, first['pick']), title(first))
    else:
        files = bambu.name_objects(bambu.as_saved(find(first), first['pick']), title(first))
        printer, wanted = printers(files)
        if total > 1:
            note = f'Print it {total} times. '
        if printer != wanted:
            note += f'It opens with its saved colours, but it is set up for {printer}. Change the printer to {wanted}.'
    bambu.studio('/open', files, name)
    with db() as d:
        d.executemany("insert into prints (item, date, event, copies) values (?, ?, 'opened', ?)", [[number, now(), many] for number, many in copies.items()])
    return {'note': note or f'{title(first)} is opening in Bambu Studio.'}


# Printing without a window, for the Discord bot

@contextmanager
def studio():
    """Bambu Studio for work without a window. If it was off, turn it off after the last work, unless a window was opened meanwhile."""
    with using:
        if not users['count']:
            users.update(stop=POWER and not bambu.online(), opened=windows['opened'])
        users['count'] += 1
    try:
        wake()
        yield
    finally:
        with using:
            users['count'] -= 1
            if not users['count'] and users['stop'] and windows['opened'] == users['opened']:
                power('stop')


def one_plate(ids):
    """Slice as many copies of the items as fit on one plate. Return its name, file, picture, needed filaments, copies, minutes and
    grams, and what is left for a later plate."""
    chosen, colour = choose(ids)
    chosen = [item for item in chosen if item['left']]
    if not chosen:
        raise ValueError('These are already printed.')
    check_plates(chosen)
    with studio():
        names = [(item['id'], title(item, f" ({n} of {item['left']})" if item['left'] > 1 else '')) for item in chosen for n in range(1, item['left'] + 1)]
        if colour:
            parts = [(item['id'], part) for item in chosen for part in separate(item, item['left'])]
            files, fitting, most, n = parts[0][1], 1, len(parts), len(parts)
            while n > fitting:
                try:
                    placed, plates = bambu.arrange(bambu.combine([part for _, part in parts[:n]]))
                except bambu.TooBig:
                    plates = 0
                if plates == 1:
                    files, fitting = placed, n
                else:
                    most = n - 1
                n = (fitting + most + 1) // 2
            parts = [number for number, _ in parts[:fitting]]
        else:
            files, parts = bambu.name_objects(bambu.as_saved(find(chosen[0]), chosen[0]['pick']), title(chosen[0])), [chosen[0]['id']]
            printer, wanted = printers(files)
            if printer != wanted:
                raise ValueError(f'{title(chosen[0])} is set up for {printer}. Open it in Bambu Studio and change the printer to {wanted}.')
        sliced = bambu.studio('/slice', files)
    minutes, grams, needs = bambu.details(sliced)
    found, names = bambu.objects(sliced), names[:len(parts)]
    pieces = []
    for number, name in names:
        own = [(cancel, place) for other, cancel, place in found if other == name or other.startswith(f'{name} part ')]
        alone = sum(other == name for _, other in names) == 1  # two lines with the same name cannot be told apart
        pieces.append({'item': number, 'name': name, 'place': own[0][1] if own and alone else '', 'ids': [cancel for cancel, _ in own] if alone else []})
    try:
        sliced, picture = bambu.with_picture(sliced)
    except Exception as e:  # it prints just as well without one
        print(f'Could not draw the plate: {type(e).__name__}: {e}', flush=True)
        picture = None
    copies = {number: parts.count(number) for number in dict.fromkeys(parts)}
    later = [f"{item['left'] - copies.get(item['id'], 0)} × {item['label'] or item['title']} ({item['order_name']})"
             for item in chosen if item['left'] > copies.get(item['id'], 0)]
    orders = dict.fromkeys(item['order_name'] if len(copies) > 1 else title(item) for item in chosen if item['id'] in copies)
    name = re.sub(r'[^\w#-]+', '_', f"{len(parts)} {colour} {' '.join(orders)}")[:80].strip('_')
    return {'name': f'{name}.gcode.3mf', 'project': sliced, 'picture': picture, 'needs': needs, 'copies': copies, 'minutes': minutes,
            'grams': grams, 'later': later, 'parts': pieces, 'profile': bambu.profile(json.loads(files[PROJECT]))}


def check_plates(items):
    """The printer gets one plate at a time, so of a file with several it has to be known which one."""
    for item in items:
        if item['plates'] and item['plates'] > 1:
            raise ValueError(f"{title(item)} has {item['plates']} plates. Choose first which parts to print.")


def new_items():
    """Load new orders and return everything in the queue that was not announced yet. Orders from before are never announced."""
    with db() as d:
        first = not d.execute('select 1 from announced limit 1').fetchone()
    sync()
    if first:
        set_announced([item['id'] for item in load_items()] or ['none yet'])
        return []
    with db() as d:  # this runs every minute, so it only looks at the models folder if there is something new
        new = {row['id'] for row in d.execute('select id from items where to_send > 0 and id not in (select item from announced)')}
    items = [item for item in load_items() if item['id'] in new] if new else []
    set_announced([item['id'] for item in items if not item['left']])
    return [item for item in items if item['left']]


def set_announced(ids):
    with db() as d:
        d.executemany('insert or ignore into announced values (?)', [[number] for number in ids])


def save_photo(job, data, kind='jpg'):
    """Keep the photo of a finished print, or the picture of its plate ('png')."""
    PHOTOS.mkdir(exist_ok=True)
    (PHOTOS / f'{job}.{kind}').write_bytes(data)


def job_started(number, plate):
    with db() as d:
        d.execute("update jobs set state = 'lost' where state = 'printing'")  # its end was never seen
        d.execute("insert into jobs values (?, ?, ?, 'printing', ?, ?)", [
            number, plate['name'], json.dumps(plate['copies']), now(), json.dumps(plate['parts'])])
        d.executemany("insert into prints (item, date, event, copies) values (?, ?, 'opened', ?)", [
            [item, now(), many] for item, many in plate['copies'].items()])
    if plate['picture']:
        save_photo(number, plate['picture'], 'png')


def find_job(number, state=''):
    with db() as d:
        job = d.execute('select * from jobs where id = ?', [number]).fetchone()
    if not job or state and job['state'] != state:
        raise ValueError('This print is not known any more.' if not state else 'This print is not running any more.')
    return job


def job_parts(job):
    """Return the parts of a print. 'state' is '' for a good one, else 'skipped' or 'failed'."""
    parts = json.loads(job['parts'] or 'null') or [  # a print from before the app kept its parts
        {'item': item, 'name': f'Part {n}', 'place': '', 'ids': []} for item, many in json.loads(job['copies']).items() for n in range(1, many + 1)]
    return [{'state': ''} | part for part in parts]


def set_parts(job, parts):
    with db() as d:
        d.execute('update jobs set parts = ? where id = ?', [json.dumps(parts), job['id']])


def job_skipped(job, numbers):
    """Note which parts the printer leaves out, also when that was done at its screen. Return whether anything is new."""
    parts, new = job_parts(job), False
    for part in parts:
        if not part['state'] and part['ids'] and set(part['ids']) <= numbers:
            part['state'], new = 'skipped', True
    if new:
        set_parts(job, parts)
    return new


def job_ended(job, done):
    """Count a finished job as printed, without its skipped parts. A stopped or failed one stays in the queue."""
    job = find_job(job['id'])
    copies, known = json.loads(job['copies']), {item['id'] for item in load_items()}
    good, skipped = {item: many for item, many in copies.items() if item in known} if done else {}, {}
    for part in job_parts(job):
        if part['state'] and part['item'] in good:
            good[part['item']] -= 1
            skipped[part['item']] = skipped.get(part['item'], 0) + 1
    good = {item: many for item, many in good.items() if many > 0}
    date = mark({'ids': list(good), 'event': 'printed', 'copies': good})['date']
    failed, reason = (skipped, 'Skipped') if done else ({item: many for item, many in copies.items() if item in known}, None)
    mark({'ids': list(failed), 'event': 'failed', 'copies': failed, 'reason': reason, 'job': job['id']})
    with db() as d:
        d.execute('update jobs set state = ?, date = ? where id = ?', ['printed' if done else 'failed', date, job['id']])


def parts_failed(body):
    """The printer was happy but the user is not: take back what job_ended() counted for some parts, so these return to the queue.
    Return their names."""
    job = find_job(body['job'], 'printed')
    parts = job_parts(job)
    chosen = [parts[int(n)] for n in set(body['parts'])]
    if not chosen or any(part['state'] for part in chosen):
        raise ValueError('This print was already marked as failed.')
    for part in chosen:
        part['state'] = 'failed'
    with db() as d:
        for item in {part['item'] for part in chosen}:
            many = sum(part['item'] == item for part in chosen)
            for table, extra in ('prints', "and event = 'printed'"), ('stock', ''):
                d.execute(f'update {table} set copies = copies - ? where item = ? and date = ? {extra}', [many, item, job['date']])
            d.execute("delete from prints where item = ? and event = 'printed' and copies < 1", [item])
            d.execute('delete from stock where item = ? and copies < 1 and date = ?', [item, job['date']])
            d.execute("insert into prints values (?, ?, 'failed', ?, ?, ?)", [item, now(), many, body.get('reason') or None, job['id']])
        d.execute('update jobs set parts = ? where id = ?', [json.dumps(parts), job['id']])
    return {'names': [part['name'] for part in chosen]}


def set_reason(job, reason):
    with db() as d:
        d.execute("update prints set reason = ? where job = ? and event = 'failed' and reason is null", [reason, job])


def plain(name):
    return name.removesuffix('.gcode.3mf').replace('_', ' ')


# The printer on the page

def running_job():
    """Return the print that this app started, while the printer is on it."""
    with db() as d:
        job = d.execute("select * from jobs where state = 'printing'").fetchone()
    return job if job and machine and not machine.problem and machine.current(job['id'], job['name']) else None


def get_printer():
    if not machine:
        return {'problem': 'The printer is not set up in config.json.', 'progress': progress}
    status = machine.status()
    if status.get('busy') and (job := running_job()):
        job_skipped(job, machine.skipped())
        status |= {'job': job['id'], 'name': plain(job['name']), 'parts': job_parts(find_job(job['id'])),
                   'picture': (PHOTOS / f"{job['id']}.png").is_file()}
    return status | {'progress': progress}


def control_printer(body):
    if not machine:
        raise ValueError('The printer is not set up in config.json.')
    machine.control(body['what'], body.get('value'), body.get('kind'))
    return {}


def skip_part(number, n):
    job = running_job()
    if not job or job['id'] != number:
        raise ValueError('This print is not running any more.')
    parts = job_parts(job)
    part = parts[int(n)]
    if part['state'] or not part['ids']:
        raise ValueError('This part cannot be skipped.')
    if sum(not other['state'] for other in parts) < 2:
        raise ValueError('This is the last part. Stop the print instead.')
    machine.skip(part['ids'])
    job_skipped(job, machine.skipped())
    return part['name']


def look_at_bed(body):
    if not machine:
        raise ValueError('The printer is not set up in config.json.')
    taken = time.time()
    bed.update(photo=machine.photo(), taken=taken)
    return {'taken': taken, 'warnings': short_rolls([item for item in load_items() if item['id'] in body.get('ids', [])])}


def print_now(body):
    """Slice and print items from the page, once the user has seen a photo of the clear bed. It goes on in the background."""
    if not machine:
        raise ValueError('The printer is not set up in config.json.')
    if not preparing.acquire(blocking=False):
        raise ValueError('Another print is being prepared. Wait until it has started.')
    try:
        machine.check_free()
        if not bed['taken'] or body.get('taken') != bed['taken'] or time.time() - bed['taken'] > PHOTO_AGE or machine.last_busy > bed['taken']:
            raise ValueError('This photo of the bed is too old. Take a new one first.')
        items, colour = choose(body['ids'])
        check_plates(items)
        if colour:  # find out before slicing that the filament is missing
            machine.match([('PLA', COLOURS[colour][1])])
        progress.update(text='Slicing…', problem='', later=[])
        threading.Thread(target=print_plate, args=(body['ids'],), daemon=True).start()
    except BaseException:
        preparing.release()
        raise
    return {}


def print_plate(ids):
    try:
        plate = one_plate(ids)
        progress.update(text=f"Sending {plain(plate['name'])} to the printer… Profile: {plate['profile']}", later=plate['later'])
        job_started(machine.start(plate['name'], plate['project'], plate['needs']), plate)
    except Exception as e:
        progress['problem'] = str(e) if isinstance(e, ValueError) else f'{type(e).__name__}: {e}'
    finally:
        progress['text'] = ''
        preparing.release()


def short_rolls(items):
    """Warn about each colour whose roll holds less than these prints need. The printer weighs Bambu Lab's own rolls."""
    warnings, loaded = [], {}
    for slot in machine.slots() if machine else []:
        if slot['ready'] and slot['grams'] is not None:
            loaded[slot['colour']] = loaded.get(slot['colour'], 0) + slot['grams']
    for colour in dict.fromkeys(item['colour'] for item in items if item['colour']):
        need = sum(item['left'] * (item['grams'] or 0) for item in items if item['colour'] == colour)
        left = loaded.get(colour)
        if left is not None and need > left:
            warnings.append(f'{colour}: about {max(0, round(left))} g left on the roll, and these need about {round(need)} g')
    return warnings


def advice(groups):
    """Say which of several groups of items fits the time of day best: what is urgent, else short ones by day and the longest overnight."""
    if len(groups) < 2 or any(not item['minutes'] for group in groups for item in group):
        return ''
    urgent = next((group for group in groups if any(item['late'] for item in group)), None)
    if urgent:
        return f"⏰ {urgent[0]['colour'].capitalize() or urgent[0]['label']} first: it has to be sent {'today' if urgent[0]['late'] == 'today' else 'and is late'}."
    length = lambda group: sum(item['minutes'] * item['left'] for item in group)
    limits, moment = settings(), here()
    hour = moment.hour + moment.minute / 60
    night = not limits['day_start'] <= hour < limits['day_end'] - 2
    best = (max if night else min)(groups, key=length)
    name = best[0]['colour'].capitalize() or best[0]['label']
    return f'🌙 {name} is the longest, so it is best overnight.' if night else f'☀️ {name} is the shortest. Keep the long ones for the night.'


# Sending: what is complete, and what has to go today

def waiting_orders():
    """Return the orders that are not sent yet, with the number of prints that are missing."""
    left = left_to_print()
    with db() as d:
        rows = d.execute(f'select id, order_id from items where to_send > 0 and channel not in {MANUAL}').fetchall()
    orders = {}
    for row in rows:
        orders[row['order_id']] = orders.get(row['order_id'], 0) + left.get(row['id'], 0)
    for number, missing in parts_missing().items():
        if number in orders:
            orders[number] += missing
    return orders


def parts_missing():
    """Return how many prints are left of the parts that took the place of a sold item, for each order."""
    left, found = left_to_print(), {}
    with db() as d:
        for row in d.execute("select id, order_id from items where origin is not null and order_id != ''"):
            found[row['order_id']] = found.get(row['order_id'], 0) + left.get(row['id'], 0)
    return found


def shipping_news():
    """Return the items of orders that became complete, those of orders that have to be sent today or are late, and what to pass to
    set_announced() once both are told."""
    orders, day = waiting_orders(), f'due:{here().date()}'
    with db() as d:
        d.executemany('delete from announced where item = ?', [[f'ready:{number}'] for number, missing in orders.items() if missing])
        told = {row['item'] for row in d.execute("select item from announced where item like 'ready:%' or item like 'due:%'")}
    ready = {number for number, missing in orders.items() if not missing and f'ready:{number}' not in told}
    morning = day not in told and here().hour >= settings()['day_start']  # once a day
    items = [item for item in load_items() if item['order_id'] in orders and item['to_send'] and item['channel'] not in MANUAL] if ready or morning else []
    return ([item for item in items if item['order_id'] in ready], [item for item in items if item['late']] if morning else [],
            [f'ready:{number}' for number in ready] + [day] * morning)


def start_estimates():
    threading.Thread(target=estimate_models, daemon=True).start()


def to_estimate():
    """Return every model, and the parts of models in the queue."""
    return [*((pick_key(item['file'], item['pick']), item, item['pick']) for item in load_items() if item['pick'] and item['left'] and item['file']),
            *((model['file'], model, None) for model in load_models().values())]


def estimate_models():
    """Slice each new or changed file once, one at a time, to learn its print time and weight. Bambu Studio is only on for as long as that takes."""
    if not estimating.acquire(blocking=False):
        return
    try:
        tried = set()
        waiting = lambda: [(name, m, pick) for name, m, pick in to_estimate() if m['found'] and not m['estimated'] and (name, m['stamp']) not in tried]
        if not waiting():
            return
        with studio():
            while todo := waiting():
                name, model, pick = todo[0]
                try:
                    result = bambu.estimate(locate(model['file']), pick)
                except bambu.Offline:
                    if POWER:  # someone turned it off, so leave the rest for the next time
                        return
                    time.sleep(60)
                    continue
                except Exception:
                    result = None, None, None
                tried.add((name, model['stamp']))
                with db() as d:
                    d.execute('insert or replace into estimates values (?, ?, ?, ?, ?)', [name, model['stamp'], *result])
    except ValueError as e:  # Bambu Studio did not start
        print(f'No estimates: {e}', flush=True)
    finally:
        estimating.release()


def get_settings():
    return {'colours': {name: value for name, (_, value) in COLOURS.items()}, 'studio': CONFIG.get('studio', ''), 'reasons': REASONS,
            'costs': settings(), 'shipping': shipping['allowed'], 'printer': bool(machine)}


def trusted(host):
    """Whether a request used this app's own address. Another website can only reach the app through a full domain name."""
    name = urlsplit(f'//{host}').hostname or '.'
    return '.' not in name or ':' in name or name.replace('.', '').isdigit() or name.endswith('.local') or name in CONFIG.get('hosts', [])


GET = {'/api/settings': get_settings, '/api/printer': get_printer, '/api/studio': get_studio, '/api/stock': get_stock, '/api/filament': get_filament, '/api/queue': get_queue,
       '/api/orders': get_orders, '/api/models': get_models, '/api/rename': lambda: {'changes': rename_plan()}}
POST = {'/api/open': open_items, '/api/mark': mark, '/api/add': add_item, '/api/parts': get_parts, '/api/remove': remove_item, '/api/model': save_model,
        '/api/model-delete': delete_model, '/api/store': lambda body: check_store(), '/api/rename': lambda body: rename_files(),
        '/api/rename-undo': lambda body: undo_rename(), '/api/filament': set_filament,
        '/api/stock': change_stock, '/api/studio': set_studio,
        '/api/settings': set_settings, '/api/control': control_printer, '/api/bed': look_at_bed, '/api/print': print_now,
        '/api/skip': lambda body: {'name': skip_part(body['job'], body['part'])}, '/api/sent': mark_sent}


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, kind='application/json', cache='no-store'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', kind if kind.startswith('image') else f'{kind}; charset=utf-8')
        self.send_header('Content-Length', len(data))
        self.send_header('Cache-Control', cache)
        self.end_headers()
        self.wfile.write(data)

    def answer(self, work):
        try:
            self.reply(200, work())
        except ValueError as e:
            self.reply(400, {'error': str(e)})
        except Exception as e:
            self.reply(500, {'error': f'{type(e).__name__}: {e}'})

    def film(self):
        """Send the live picture until the browser stops looking."""
        self.connection.settimeout(20)
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=picture')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Accel-Buffering', 'no')  # so that Nginx Proxy Manager passes it on at once
        self.end_headers()
        pictures = machine.video()
        try:
            for picture in pictures:
                self.wfile.write(b'--picture\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%b\r\n' % (len(picture), picture))
        except OSError:
            pass
        finally:
            pictures.close()

    # The Host and Content-Type checks stop other websites from using this server through the browser.
    def do_GET(self):
        url = urlsplit(self.path)
        if not trusted(self.headers['Host']):
            self.reply(403, {'error': 'Forbidden'})
        elif url.path in PAGES:
            name, kind = PAGES[url.path]
            self.reply(200, (HERE / name).read_bytes(), kind)
        elif url.path == '/preview':  # the address holds the file's stamp, so a changed file is fetched again
            query = parse_qs(url.query)
            path = locate(query.get('file', [''])[0])
            try:
                self.reply(200, bambu.preview(path, int(query.get('plate', ['1'])[0])), 'image/png', 'max-age=31536000')
            except Exception:
                self.reply(404, {'error': 'No preview'})
        elif url.path == '/video' and machine:
            self.film()
        elif url.path == '/bed' and bed['photo']:
            self.reply(200, bed['photo'], 'image/jpeg')
        elif (match := re.fullmatch(r'/photo/(\d+\.(jpg|png))', url.path)) and (PHOTOS / match[1]).is_file():
            self.reply(200, (PHOTOS / match[1]).read_bytes(), 'image/png' if match[2] == 'png' else 'image/jpeg', 'max-age=31536000')
        elif url.path in GET:
            self.answer(GET[url.path])
        else:
            self.reply(404, {'error': 'Not found'})

    def do_POST(self):
        if not trusted(self.headers['Host']) or self.headers['Content-Type'] != 'application/json':
            return self.reply(403, {'error': 'Forbidden'})
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path in POST:
            self.answer(lambda: POST[self.path](body))
        else:
            self.reply(404, {'error': 'Not found'})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != 'nt'  # on Windows, True would let a second copy share the port


with db() as d:
    d.executescript(TABLES)
    for table, column, kind in (('offers', 'message', 'text'), ('prints', 'reason', 'text'), ('prints', 'job', 'text'), ('jobs', 'parts', 'text'),
                                ('postage', 'label', 'real'), ('items', 'pick', 'text'), ('items', 'origin', 'text')):
        if column not in {row['name'] for row in d.execute(f'pragma table_info({table})')}:
            d.execute(f'alter table {table} add column {column} {kind}')


def main():
    global machine
    try:
        server = Server((ADDRESS, PORT), Handler)
    except OSError:
        if ADDRESS != '127.0.0.1':
            raise
        server = None  # already running: only show the page
    if ADDRESS == '127.0.0.1':
        webbrowser.open(f'http://{ADDRESS}:{PORT}/')
    if server:
        start_estimates()
        if CONFIG.get('printer', {}).get('access_code'):
            import printer
            machine = printer.Printer(**CONFIG['printer'])
        if CONFIG.get('discord', {}).get('token'):
            import bot
            bot.start()
        print('Print queue is running. Close this window to stop it.', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    import app  # the bot imports it too, and both have to share one printer and one set of locks
    app.main()
