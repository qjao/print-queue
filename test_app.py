"""Run with: py test_app.py (needs Bambu Studio, and the models of the shop it was written for). It works on copies in a temporary folder."""
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from zipfile import ZipFile

import app
import bambu
from slicer import slicer

assert app.identify('NGC_SUPPORT_prism_orig_black', 'Black / Prism / Original') == ('NGC_SUPPORT_prism_orig', 'black')
assert app.identify('8BITDO_SN30PRO_yellow-2', 'Yellow / Dual') == ('8BITDO_SN30PRO-2', 'yellow')
assert app.identify('8BITDO_SN30PRO_black-2', 'Blue / Dual') == ('8BITDO_SN30PRO-2', 'blue')
assert app.identify('SMS_red', '') == ('SMS', 'red')
assert app.identify('GM_gbc', 'GameBoy Color') == ('GM_gbc', '')
assert app.identify('', '') == ('', '')

linked = {row['sku']: app.locate(row['file']) for row in app.read_list() if row['file']}
assert all(linked.values()), [sku for sku, path in linked.items() if not path]
assert app.locate('../config.json') is app.locate('config.json') is app.locate('../../x.3mf') is None

ours = '127.0.0.1:8765', 'localhost:8765', 'tower:8765', '10.0.0.5:8765', '[::1]:8765', 'tower.local:8765'
assert all(map(app.trusted, ours)) and not any(map(app.trusted, ('evil.example', '10.0.0.1.evil.example:8765', '')))

supported, eared, plain, big = (linked[sku] for sku in ('NGC_SD2SP2_por', 'PSP_1000', 'GBA', 'PS2_FAT'))

kit, two = (next(app.LIBRARY.rglob(name)) for name in ('order 1115.3mf', '4x1+One+Touch+Base+Stand.3mf'))  # 4 plates, the last in two colours; and 2 plates


def shapes(project):
    """Vertex count of every mesh that the project's objects use."""
    meshes = re.findall(r'<component p:path="/([^"]+)" objectid="(\d+)"', project.read(bambu.ROOT).decode())
    return [re.search(rf'<object id="{mesh}".*?</object>', project.read(path).decode(), re.S)[0].count('<vertex ')
            for path, mesh in meshes]


def must_fail(work, words):
    try:
        work()
    except ValueError as e:
        assert words in str(e), e
    else:
        raise SystemExit(f'should have been refused: {words}')


with tempfile.TemporaryDirectory() as folder:
    # recolouring keeps supports and hand-placed brim ears, and uses the P3C, the preset and the right slot
    slot, colour = app.COLOURS['blue']
    files = bambu.recolour(supported, 'blue')
    settings = json.loads(files[bambu.PROJECT])
    assert settings['filament_colour'][slot - 1] == colour
    assert set(re.findall(r'key="extruder" value="(\d+)"', files[bambu.MODEL])) == {str(slot)}
    assert settings['printer_settings_id'] == 'Bambu Lab P3C 0.4 nozzle'
    assert settings['print_settings_id'] == '0.20mm Standard'
    assert settings['enable_support'] == '1'
    assert json.loads(bambu.recolour(linked['GW_dual_horiz'], 'blue')[bambu.PROJECT])['brim_type'] == 'brim_ears'
    must_fail(lambda: bambu.recolour(linked['SW_ALB'], 'blue'), 'more than one colour')

    # different models together: each copy keeps its shape, supports and ears, and has its own name and cancel number
    sources = [supported, eared, plain, plain]
    parts = [bambu.name_objects(bambu.recolour(source, 'blue'), f'#1 ({n} of 4)') for n, source in enumerate(sources, 1)]
    placed, plates = bambu.arrange(bambu.combine(parts))
    assert plates >= 1
    target = io.BytesIO()
    bambu.save(placed, target)
    with ZipFile(target) as z:
        assert sorted(shapes(z)) == sorted(count for source in sources for count in shapes(ZipFile(source)))
        objects = z.read(bambu.MODEL).decode()
        assert json.loads(z.read(bambu.PROJECT))['exclude_object'] == '1'
    names, numbers = bambu.object_names(objects), re.findall(r'key="identify_id" value="(\d+)"', objects)
    assert sorted(names) == [f'#1 ({n} of 4)' for n in range(1, 5)], names
    assert len(numbers) == len(set(numbers)) == 4
    assert objects.count('key="enable_support" value="1"') == len(shapes(ZipFile(supported)))
    assert objects.count('key="brim_type" value="brim_ears"') == len(shapes(ZipFile(eared)))
    assert set(re.findall(r'key="extruder" value="(\d+)"', objects)) == {str(slot)}
    must_fail(lambda: bambu.arrange(bambu.combine([bambu.recolour(source, 'blue') for source in (eared, big)])), 'Too big')

    # some of a file: only those objects are left, at the same place on the only plate
    full = bambu.outline(kit, app.stamp(kit))
    assert [len(plate['objects']) for plate in full] == [4, 6, 1, 2] and bambu.sizes(kit, '') == (4, 13)
    assert app.fixed(full[3]['objects']) and not app.fixed(full[3]['objects'][:1]) and not app.fixed(full[1]['objects'])
    whole = {'plate': 4, 'objects': [one['id'] for one in full[3]['objects']]}
    must_fail(lambda: bambu.recolour(kit, 'blue', whole), 'more than one colour')
    must_fail(lambda: bambu.read(kit, {'plate': 1, 'objects': whole['objects']}), 'has changed')
    some = bambu.recolour(kit, 'blue', {'plate': 4, 'objects': whole['objects'][1:]})
    assert bambu.object_names(some[bambu.MODEL])[0] == full[3]['objects'][1]['name'] and some[bambu.MODEL].count('<object id=') == 1
    where = [float(x) for x in bambu.picture.attribute(re.search('<item [^>]*>', some[bambu.ROOT].decode())[0], 'transform').split()[9:11]]
    assert all(0 < x < 256 for x in where), where
    made = bambu.objects(bambu.studio('/slice', some))
    assert [name for name, _, _ in made] == [full[3]['objects'][1]['name']], made

    # a file for another printer gets the shop's printer and preset, and keeps its own colours and how much to flush between them
    foreign, other_bed = Path(folder) / 'foreign.3mf', bambu.read(kit, whole)
    ours = bambu.base_settings()
    moved = json.loads(other_bed[bambu.PROJECT]) | {'printer_settings_id': 'Bambu Lab H2D 0.4 nozzle', 'print_settings_id': 'Theirs', 'printable_area': ['0x0', '350x0', '350x320', '0x320'],
        'filament_colour': ['#F5547C', '#FFFFFF'], 'filament_type': ['PLA', 'PLA'], 'flush_volumes_matrix': ['0', '11', '22', '0'], 'enable_support': '1', 'support_type': 'tree(auto)'}
    bambu.save(other_bed | {bambu.PROJECT: json.dumps(moved)}, foreign)
    changed = bambu.as_saved(foreign)
    settings = json.loads(changed[bambu.PROJECT])
    assert [settings[key] for key in ('printer_settings_id', 'enable_support')] == ['Bambu Lab P3C 0.4 nozzle', '1'] and settings['filament_colour'][:3] == ['#F5547C', '#FFFFFF', ours['filament_colour'][2]]
    assert (settings['flush_volumes_matrix'][1], settings['flush_volumes_matrix'][7]) == ('11', '22')
    before, after = ([[float(x) for x in bambu.picture.attribute(tag, 'transform').split()[9:11]] for tag in re.findall('<item [^>]*>', files[bambu.ROOT].decode())] for files in (other_bed, changed))
    assert all(abs(a[0] - b[0] + 47) < .01 and abs(a[1] - b[1] + 32) < .01 for a, b in zip(after, before)), (before, after)
    assert bambu.profile(settings).startswith('0.20mm Standard, Bambu Lab P3C 0.4 nozzle, 0.2 mm layers') and 'supports: tree(auto)' in bambu.profile(settings)
    assert bambu.profiles(moved) == (bambu.profile(settings),) * 2
    assert not bambu.converts(moved | {'filament_type': ['PLA', 'PETG']}) and not bambu.converts(moved | {'filament_type': ['PLA'] * 8})
    bambu.save(other_bed | {bambu.PROJECT: json.dumps(moved | {'printer_settings_id': ours['printer_settings_id']})}, foreign)
    assert json.loads(bambu.as_saved(foreign)[bambu.PROJECT])['print_settings_id'] == 'Theirs'  # already for the shop's printer, so it stays as it is
    used = bambu.details(bambu.studio('/slice', bambu.as_saved(kit, whole)))[2]
    # its wipe tower goes to a free spot, although the saved one is on top of a part
    x, y = after[0]
    bambu.save(other_bed | {bambu.PROJECT: json.dumps(moved | {'wipe_tower_x': [f'{x + 47:g}'], 'wipe_tower_y': [f'{y + 32:g}']})}, foreign)
    changed = bambu.as_saved(foreign)
    tower = [float(json.loads(changed[bambu.PROJECT])[key][0]) for key in ('wipe_tower_x', 'wipe_tower_y')]
    for points, _ in bambu.picture.meshes(changed, bambu.ROOT, changed[bambu.MODEL]):
        assert any(max(p[n] for p in points) < tower[n] or min(p[n] for p in points) > tower[n] + 35 for n in (0, 1)), tower
    assert bambu.picture.attribute('<component p:path="/A &amp; B.model"/>', 'p:path') == '/A & B.model'
    assert len(list(filter(None, used))) == 2, used

    # painted all over in one filament is one colour, and can be recoloured. Painted in part is not
    def paint(code, every=1):
        files, count = dict(some), iter(range(10 ** 9))
        files |= {name: re.sub(rb'<triangle ', lambda m: b'<triangle ' + (b'paint_color="%s" ' % code) * (next(count) % every == 0), data) for name, data in files.items() if name.endswith('.model')}
        return files
    assert [list(bambu.filaments(paint(*about)).values()) for about in ((b'4',), (b'8',), (b'0C',), (b'1C',), (b'8', 2), (b'841',))] == [
        [([1], False)], [([2], False)], [([3], False)], [([4], False)], [(sorted({2, slot}), False)], [([slot], True)]]
    target = Path(folder) / 'painted.3mf'
    bambu.save(paint(b'8'), target)
    plain_again = bambu.recolour(target, 'blue')
    assert not any(b'paint_color' in data for name, data in plain_again.items() if name.endswith('.model'))
    bambu.save(paint(b'8', 2), target)
    must_fail(lambda: bambu.recolour(target, 'blue'), 'more than one colour')

    # the picture of the plate: Bambu Studio's own if there is one, else ours, which shows the same places as filled
    sliced = bambu.studio('/slice', bambu.arrange(bambu.combine(parts[2:]))[0])
    assert bambu.with_picture(sliced)[0] is sliced
    bare, stripped = io.BytesIO(), {}
    with ZipFile(io.BytesIO(sliced)) as z:
        stripped = {name: z.read(name) for name in z.namelist() if not name.endswith('.png')}
    stripped['_rels/.rels'] = re.sub(rb' *<Relationship [^>]*(png)[^>]*/>\n?', b'', stripped['_rels/.rels'])
    bambu.save(stripped, bare)
    drawn, image = bambu.with_picture(bare.getvalue())
    with ZipFile(io.BytesIO(drawn)) as z:
        assert z.testzip() is None and z.read(bambu.PICTURE) == image and z.read('Metadata/plate_1.gcode') == stripped['Metadata/plate_1.gcode']
        assert [struct.unpack('>II', z.read(name)[16:24]) for name in (bambu.PICTURE, bambu.SMALL_PICTURE)] == [(512, 512), (128, 128)]
        links = z.read('_rels/.rels').decode()
        assert links.count('.png') == 3 and 'cover-thumbnail-small' in links and '3dmodel.model' in links
        rows = bambu.picture.draw(bambu.picture.meshes({name: z.read(name) for name in z.namelist()}, bambu.ROOT, z.read(bambu.MODEL).decode()), (0, 0, 255))
    solid = sum(pixel != bambu.picture.BACKGROUND for row in rows for pixel in row) / 512 ** 2
    assert .1 < solid < .7 and all(pixel[2] > pixel[0] for row in rows for pixel in row if pixel != bambu.picture.BACKGROUND), solid
    assert bambu.studio('/slice', {name: data for name, data in ((n, ZipFile(io.BytesIO(drawn)).read(n)) for n in ZipFile(io.BytesIO(drawn)).namelist())
                                   if 'gcode' not in name}), 'Bambu Studio cannot read the file with our picture'

    # the same through the helper, as on the server
    slicer.STUDIO, slicer.Handler.log_message = bambu.CONFIG['bambu_studio'], lambda *args: None
    helper = ThreadingHTTPServer(('127.0.0.1', 0), slicer.Handler)
    threading.Thread(target=helper.serve_forever, daemon=True).start()
    both = bambu.estimate(two)  # several plates are added up
    each = [bambu.estimate(two, {'plate': plate['number'], 'objects': [one['id'] for one in plate['objects']]}) for plate in bambu.outline(two, '')]
    assert len(each) == 2 and both[0] == sum(one[0] for one in each) > 0, (both, each)
    here = bambu.estimate(plain)
    bambu.CONFIG['slicer'] = f'http://127.0.0.1:{helper.server_port}'
    assert bambu.estimate(plain) == here and here[0] > 20, here
    assert bambu.arrange(bambu.combine(parts))[1] == plates
    must_fail(lambda: bambu.arrange(bambu.combine([bambu.recolour(source, 'blue') for source in (eared, big)])), 'Too big')
    must_fail(lambda: bambu.studio('/slice', {'a': 'b'}), 'can not be parsed')
    must_fail(lambda: slicer.show(sys.executable, b'1/0', 'self-check'), 'ZeroDivisionError')  # a window that quits at once
    helper.shutdown()
    helper.server_close()
    try:
        bambu.estimate(plain)
    except bambu.Offline:  # so the app tries again later instead of saving "no estimate"
        pass
    else:
        raise SystemExit('a missing helper went unnoticed')
    del bambu.CONFIG['slicer']

    # from here on, use a small copy of the list, the files and the history
    app.LIBRARY, app.LIST, app.DATABASE = Path(folder, 'library'), Path(folder, 'models.csv'), Path(folder, 'history.db')
    app.BACKUPS, app.start_estimates = Path(folder, 'backup'), lambda: None
    (app.LIBRARY / 'Stands').mkdir(parents=True)
    for name, source in (('a+b.3mf', plain), ('two parts.3mf', big)):
        shutil.copy2(source, app.LIBRARY / 'Stands' / name)
    with app.db() as d:
        d.executescript(app.TABLES)
    rows = [{'sku': 'GBA', 'file': 'Stands/a+b.3mf', 'check': '', 'product': 'Stand: "GB/GBA"', 'variant': 'One, Two', 'shade': ''},
            {'sku': 'PS2_FAT', 'file': 'Stands/two parts.3mf', 'check': 'é', 'product': 'PS2 Stand', 'variant': '', 'shade': ''}]
    app.write_list(rows)
    assert app.read_list() == rows

    # renaming changes the file and object names and nothing else, and undo brings the originals back
    before = {path.name: path.read_bytes() for path in app.LIBRARY.rglob('*.3mf')}
    with app.db() as d:
        d.execute("insert into estimates values ('Stands/a+b.3mf', ?, 34, 16.9, 0)", [app.stamp(app.LIBRARY / 'Stands/a+b.3mf')])
    assert app.rename_files() == {'renamed': 2, 'problems': []}
    assert sorted(path.name for path in app.LIBRARY.rglob('*')) == ['PS2 Stand - PS2_FAT.3mf', 'Stand- GB-GBA - One, Two - GBA.3mf', 'Stands']
    assert [row['file'] for row in app.read_list()] == ['Stands/Stand- GB-GBA - One, Two - GBA.3mf', 'Stands/PS2 Stand - PS2_FAT.3mf']
    old, new = bambu.read(big), bambu.read(app.LIBRARY / 'Stands/PS2 Stand - PS2_FAT.3mf')
    assert bambu.object_names(new.pop(bambu.MODEL)) == ['PS2 Stand - PS2_FAT part 1', 'PS2 Stand - PS2_FAT part 2']
    assert old.pop(bambu.MODEL) and old == new
    assert app.rename_plan() == [] and app.get_models()['undo'] == 2
    assert app.load_models()['GBA']['minutes'] == 34  # the estimate moves along
    assert app.undo_rename() == {'renamed': 2, 'problems': []}
    assert {path.name: path.read_bytes() for path in app.LIBRARY.rglob('*.3mf')} == before and app.read_list() == rows
    assert app.load_models()['GBA']['minutes'] == 34
    # only capitals differ: still one file, with the new name
    os.rename(app.LIBRARY / 'Stands/a+b.3mf', app.LIBRARY / 'Stands/stand- gb-gba - one, two - gba.3mf')
    app.write_list([rows[0] | {'file': 'Stands/stand- gb-gba - one, two - gba.3mf'}])
    assert app.rename_files() == {'renamed': 1, 'problems': []}
    assert sorted(path.name for path in (app.LIBRARY / 'Stands').iterdir()) == ['Stand- GB-GBA - One, Two - GBA.3mf', 'two parts.3mf']
    assert app.undo_rename() == {'renamed': 1, 'problems': []}
    assert sorted(path.name for path in (app.LIBRARY / 'Stands').iterdir()) == ['stand- gb-gba - one, two - gba.3mf', 'two parts.3mf']
    os.rename(app.LIBRARY / 'Stands/stand- gb-gba - one, two - gba.3mf', app.LIBRARY / 'Stands/a+b.3mf')
    app.write_list(rows)
    # a taken name is left alone and reported
    (app.LIBRARY / 'Stands/PS2 Stand - PS2_FAT.3mf').write_text('mine')
    result = app.rename_files()
    assert result['renamed'] == 1 and 'already has the new name' in result['problems'][0]
    assert (app.LIBRARY / 'Stands/PS2 Stand - PS2_FAT.3mf').read_text() == 'mine' and (app.LIBRARY / 'Stands/two parts.3mf').is_file()

    # editing the list
    must_fail(lambda: app.save_model({'sku': 'GBA'}), 'already in the list')
    must_fail(lambda: app.save_model({'sku': 'X', 'file': 'Stands/none.3mf'}), 'no 3MF file')
    app.save_model({'old': 'GBA', 'sku': 'GBA2', 'file': '', 'check': 'To be designed', 'product': 'p', 'variant': 'v'})
    assert [row['sku'] for row in app.read_list()] == ['GBA2', 'PS2_FAT']

    # an order: sold, partly sent, printed, and a reprint
    def order(unsent, cancelled=None, line_id='L1'):
        line = {'id': line_id, 'title': 'PS2 Stand[Black]', 'variantTitle': 'Black', 'sku': 'PS2_FAT_black', 'currentQuantity': 3,
                'unfulfilledQuantity': unsent, 'discountedUnitPriceAfterAllDiscountsSet': {'shopMoney': {'amount': '9.99', 'currencyCode': 'GBP'}}}
        found = {'legacyResourceId': '1', 'name': '#1', 'createdAt': '2026-11-01T10:00:00Z', 'updatedAt': app.now(), 'cancelledAt': cancelled, 'closedAt': None,
                 'displayFulfillmentStatus': 'UNFULFILLED', 'sourceName': 'ebay', 'note': None, 'currentShippingPriceSet': {'shopMoney': {'amount': '2.79'}}, 'events': {'nodes': timeline}, 'lineItems': {'pageInfo': {'hasNextPage': False}, 'nodes': [line]}}
        app.shopify = lambda query, variables: {'orders': {'nodes': [found], 'pageInfo': {'hasNextPage': False}}}
        return app.get_queue()['items']

    timeline = []
    bought = lambda price: {'message': f'<a href="/1.23">Someone</a> purchased a shipping label for £{price}.', 'action': 'shipping_label_created_success'}
    assert app.label_price([bought('2.29')]) == 2.29 and app.label_price([]) is app.label_price([{'message': 'A note about 9.99'}]) is None
    assert app.label_price([bought('1,002.95'), {'message': 'Someone voided a shipping label.', 'action': 'x'}, bought('2.29')]) == 1002.95
    left = lambda items: [(item['order_name'], item['title'], item['colour'], item['left']) for item in items]
    assert left(order(3)) == [('#1', 'PS2 Stand', 'black', 3)] and app.load_items()[0]['postage'] == 2.79
    with app.db() as d:
        d.execute("insert into postage values ('0', 0, 3)")
    price = lambda: (app.load_items()[0]['shipping'], app.load_items()[0]['shipping_from'])
    assert price() == (3, 'average')  # until its own label is bought
    timeline.append(bought('2.29'))
    order(3)
    assert price() == (2.29, 'label')
    assert left(order(2)) == [('#1', 'PS2 Stand', 'black', 2)]  # the sent one counts as printed
    app.mark({'ids': ['L1'], 'event': 'failed'})
    app.mark({'ids': ['L1'], 'event': 'printed'})
    assert left(order(2)) == [('#1', 'PS2 Stand', 'black', 0)]  # printed, waiting to be sent
    assert order(0) == []
    assert [(e['event'], e['copies']) for e in app.load_items()[0]['events']] == [('printed', 1), ('failed', 1), ('printed', 2)]
    again = app.add_item({'from': 'L1', 'copies': 2})['id']
    stock = app.add_item({'sku': 'PS2_FAT', 'colour': 'red', 'copies': 1})['id']
    assert sorted(left(app.get_queue()['items'])) == [('#1 reprint', 'PS2 Stand', 'black', 2), ('Stock', 'PS2 Stand', 'red', 1)]
    must_fail(lambda: app.open_items({'ids': [again, stock]}), 'same colour')
    must_fail(lambda: app.add_item({'sku': 'PS2_FAT', 'colour': 'pink', 'copies': 1}), 'not one of the colours')
    app.mark({'ids': [again], 'event': 'printed'})
    app.remove_item({'id': stock})
    app.remove_item({'id': 'L1'})  # sold items cannot be removed
    assert app.get_queue()['items'] == [] and len(app.load_items()) == 2
    assert order(3, cancelled=app.now()) == []
    order(0, line_id='L2')  # sent before the app first saw it
    dates = {item['id']: [e['date'][:10] for e in item['events'] if e['event'] == 'printed'] for item in app.load_items()}
    assert dates['L2'] == ['2026-11-01'] and '2026-11-01' not in dates['L1']

    # printed parts in stock: offered to an order, used, given back, and never used twice
    shelf = lambda: {f'{sku} {colour}': copies for (sku, colour), copies in app.stock_left().items()}
    stock = app.add_item({'sku': 'PS2_FAT', 'colour': 'black', 'copies': 2})['id']
    app.mark({'ids': [stock], 'event': 'printed'})
    app.change_stock({'sku': 'PS2_FAT', 'colour': 'red', 'add': 1})
    assert shelf() == {'PS2_FAT black': 2, 'PS2_FAT red': 1}
    item = order(3, line_id='L3')[0]
    assert (item['left'], item['stock']) == (3, 2)
    app.mark({'ids': ['L3'], 'event': 'stock'})
    item = order(3, line_id='L3')[0]
    assert (item['left'], item['stock']) == (1, 0) and shelf() == {'PS2_FAT red': 1}
    must_fail(lambda: app.mark({'ids': ['L3'], 'event': 'stock'}), 'no printed part left')
    app.mark({'ids': ['L3'], 'event': 'undo'})
    assert order(3, line_id='L3')[0]['left'] == 3 and shelf() == {'PS2_FAT black': 2, 'PS2_FAT red': 1}
    order(3, line_id='L4')
    must_fail(lambda: app.mark({'ids': ['L3', 'L4'], 'event': 'stock'}), 'no printed part left')
    assert shelf()['PS2_FAT black'] == 2  # refused as a whole
    app.mark({'ids': ['L3'], 'event': 'stock'})
    order(0, line_id='L3')  # sent: only the third one counts as printed
    events = next(item['events'] for item in app.load_items() if item['id'] == 'L3')
    assert sorted((e['event'], e['copies']) for e in events) == [('printed', 1), ('stock', 2)]
    must_fail(lambda: app.change_stock({'sku': 'PS2_FAT', 'colour': 'red', 'add': -2}), 'not a possible number')
    must_fail(lambda: app.change_stock({'sku': 'NONE', 'colour': 'red', 'add': 1}), 'not in the model list')
    app.save_model({'old': 'PS2_FAT', 'sku': 'PS2_NEW', 'file': 'Stands/two parts.3mf'})
    assert shelf() == {'PS2_NEW red': 1} and app.get_stock()['items'][0]['found']

    # some of a print fails: the numbers go down, and the reason is kept
    def job(number, copies, parts):
        with app.db() as d:
            d.execute("insert into jobs values (?, 'x', ?, 'printing', ?, ?)", [number, json.dumps(copies), app.now(), json.dumps(parts)])
        return app.find_job(number)
    order(3, line_id='L5')
    parts = [{'item': 'L5', 'name': f'part {n}', 'place': '', 'ids': [n]} for n in range(3)]
    made = job('901', {'L5': 3}, parts)
    assert app.job_skipped(made, {2}) and not app.job_skipped(app.find_job('901'), {2})
    app.job_ended(made, True)
    line = lambda: next(item for item in app.load_items() if item['id'] == 'L5')
    assert line()['left'] == 1
    assert app.parts_failed({'job': '901', 'parts': [0], 'reason': 'Spaghetti'})['names'] == ['part 0'] and line()['left'] == 2
    must_fail(lambda: app.parts_failed({'job': '901', 'parts': [2]}), 'already')
    assert sorted((e['event'], e['copies'], e['reason']) for e in line()['events']) == [
        ('failed', 1, 'Skipped'), ('failed', 1, 'Spaghetti'), ('printed', 1, None)]
    app.job_ended(job('902', {'L5': 2}, None), False)  # one from before the parts were kept
    app.set_reason('902', 'Other')
    assert line()['left'] == 2 and ('failed', 2, 'Other') in [(e['event'], e['copies'], e['reason']) for e in line()['events']]

    # by when to send: working days, unless Shopify says it. Marking as sent needs a complete order and the permission.
    friday = app.datetime(2026, 11, 6).date()
    assert [app.workdays(friday, n).day for n in (0, 1, 3)] == [6, 9, 11]
    assert line()['due'] == '2026-11-04' and line()['late'] == 'late' and app.get_queue()['items'][0]['due'] <= line()['due']
    with app.db() as d:
        d.execute("insert into dues values ('1', '2999-01-01')")
    assert (line()['due'], line()['late']) == ('2999-01-01', '')
    must_fail(lambda: app.mark_sent({'order_id': '1'}), 'Not everything')
    with app.db() as d:
        d.execute("update items set to_send = 0 where id != 'L5'")
    app.mark({'ids': ['L5'], 'event': 'printed'})
    normal, sent, app.sync = app.shopify, [], lambda: None

    def shop(query, variables):
        if 'mutation' in query:
            sent.append(variables['fulfillment'])
            return {'fulfillmentCreate': {'userErrors': []}}
        return {'order': {'fulfillmentOrders': {'nodes': [{'id': 'F1', 'status': 'CLOSED'}, {'id': 'F2', 'status': 'OPEN'}]}}}
    app.shopify = shop
    app.mark_sent({'order_id': '1', 'tracking': ' AB1 ', 'company': 'Royal Mail', 'notify': True})
    assert sent == [{'lineItemsByFulfillmentOrder': [{'fulfillmentOrderId': 'F2'}], 'notifyCustomer': True,
                     'trackingInfo': {'number': 'AB1', 'company': 'Royal Mail'}}]

    def refused(query, variables):
        raise RuntimeError('Shopify: [{"message": "Access denied for fulfillmentOrders field."}]')
    app.shopify = refused
    must_fail(lambda: app.mark_sent({'order_id': '1'}), 'write_merchant_managed_fulfillment_orders')
    app.read_shipping()
    assert not app.shipping['allowed']
    app.shopify = lambda query, variables: {'orders': {'nodes': [], 'pageInfo': {'hasNextPage': False}}}  # nothing to send, so nothing is refused
    for scope in 'read_orders', 'read_orders,write_merchant_managed_fulfillment_orders':
        app.shipping['asked'], app.token['scope'] = 0, scope
        app.read_shipping()
        assert app.shipping['allowed'] == ('write' in scope)
    app.shopify = normal

    # what to print when: urgent first, short by day, long by night
    group = lambda colour, minutes, late='': [{'colour': colour, 'label': '', 'minutes': minutes, 'left': 1, 'late': late}]
    clock, app.here = app.here, lambda moment=None: app.datetime(2026, 11, 6, hour)
    hour = 12
    assert 'Red is the shortest' in app.advice([group('blue', 300), group('red', 60)])
    hour = 21
    assert 'Blue is the longest' in app.advice([group('blue', 300), group('red', 60)])
    assert 'Red first' in app.advice([group('blue', 300), group('red', 60, 'today')]) and not app.advice([group('red', 60)])
    app.here = clock
    must_fail(lambda: app.set_settings({'fee_web': -1}), 'positive')

    # filament: spare rolls, and the rolls that the printer recognises
    slot = {'roll': 'A1', 'kind': 'PLA Matte', 'hex': '#000000', 'weight': 1000, 'grams': 990, 'ready': True, 'colour': 'black', 'place': {'slot_id': 1}}
    machine, app.machine = app.machine, type('Printer', (), {'problem': '', 'slots': lambda self: inside})()
    inside = []
    app.set_filament({'kind': 'PLA Matte', 'hex': '#000000', 'grams': '1000', 'copies': '2'})
    assert app.filament_left() == {'black': 2000} and app.rolls()[0]['name'] == 'Charcoal' and app.rolls()[0]['place'] is None
    inside.append(slot)
    assert app.filament_left() == {'black': 1990}  # one of the spares went into the printer
    slot['grams'] = 400
    assert [(r['grams'], r['place'], r['ready']) for r in app.rolls() if r['id'] == 'A1'] == [(400, 2, True)] and len(app.rolls()) == 2
    inside.clear()
    assert [(r['grams'], r['place']) for r in app.rolls() if r['id'] == 'A1'] == [(400, None)]  # taken out, but not forgotten
    inside.append(slot | {'roll': '', 'kind': 'PLA', 'grams': None})
    assert app.filament_left() == {} and len(app.rolls()) == 3  # the printer cannot weigh a roll without a tag
    inside.clear()
    app.set_filament({'id': 'A1', 'grams': '350'})
    assert app.filament_left() == {'black': 1350}
    app.set_filament({'id': 'A1', 'remove': True})
    assert app.filament_left() == {'black': 1000}
    must_fail(lambda: app.set_filament({'kind': 'PLA Matte', 'hex': '#123456', 'grams': 1000}), 'Choose')
    must_fail(lambda: app.set_filament({'id': 'A1', 'grams': 'nan'}), 'grams')
    app.machine = machine

    # a one-off file: in its own folder, in the list, and only once. Each of its plates is a line in the queue.
    before, data = app.read_list(), two.read_bytes()
    must_fail(lambda: app.add_one_off('x.stl', b''), 'not a 3MF')
    must_fail(lambda: app.add_one_off('x.3mf', b'nothing'), 'not a Bambu Studio project')
    sku = app.add_one_off('../My_stand_black.3mf', data)
    assert (app.LIBRARY / 'One-offs/My stand black.3mf').read_bytes() == data and app.identify(sku, '') == (sku, ''), sku
    assert app.add_one_off('My_stand_black.3mf', data) == sku and len(app.read_list()) == len(before) + 1
    other = app.add_one_off('My_stand_black.3mf', kit.read_bytes())
    assert other != sku and app.load_models()[other]['file'] == 'One-offs/My stand black (2).3mf'
    assert sorted(path.name for path in (app.LIBRARY / 'One-offs').iterdir()) == ['My stand black (2).3mf', 'My stand black.3mf']
    assert not any(change['sku'].startswith('ONEOFF') for change in app.rename_plan())
    find = lambda number: next((item for item in app.load_items() if item['id'] == number), None)
    first, second = (find(number) for number in app.add_item({'sku': sku, 'colour': 'red', 'copies': 1})['ids'])
    assert [(i['channel'], i['order_name'], i['colour'], i['label'], i['due'], i['pick']['plate']) for i in (first, second)] == [
        ('oneoff', 'One-off', 'red', f'My stand black: {name}', '', n) for n, name in ((1, 'Display Stand Base'), (2, 'Card Holder'))]
    app.mark({'ids': [first['id']], 'event': 'printed'})
    assert not find(first['id'])['left'] and not any(key[0] == sku for key in app.stock_left())
    plate = app.one_plate([second['id']])
    assert plate['minutes'] > 5 and plate['copies'] == {second['id']: 1} and [part['name'] for part in plate['parts']] == ['One-off My stand black: Card Holder']
    app.to_estimate, todo = lambda: [t for t in todo() if t[0] == app.pick_key(second['file'], second['pick'])], app.to_estimate
    app.estimate_models()
    app.to_estimate = todo
    assert find(second['id'])['minutes'] == plate['minutes'] and not find(first['id'])['minutes']
    parts = [one['id'] for one in app.get_parts({'sku': other})['plates'][0]['objects']]
    must_fail(lambda: app.add_item({'sku': other, 'copies': 1, 'picks': [{'plate': 1, 'objects': ['99:0']}]}), 'not in the file')
    must_fail(lambda: app.add_item({'sku': other, 'copies': 1, 'picks': [{'plate': 1, 'objects': parts, 'colour': 'pink'}]}), 'not one of the colours')
    blue, red = (find(number) for number in app.add_item({'sku': other, 'copies': 2, 'picks': [
        {'plate': 1, 'objects': parts[:2], 'colour': 'blue'}, {'plate': 3, 'objects': [app.get_parts({'sku': other})['plates'][2]['objects'][0]['id']], 'colour': 'red'}]})['ids'])
    assert (blue['colour'], blue['pieces'], blue['left'], red['colour'], red['pieces']) == ('blue', 2, 2, 'red', 1)
    again = find(app.add_item({'from': blue['id'], 'copies': 1})['id'])  # the same parts once more
    assert again['pick'] == blue['pick'] and again['channel'] == 'oneoff' and again['colour'] == 'blue'

    # a sold item of which only some parts are still needed: those take its place, and the order waits for them
    app.save_model({'sku': 'KIT', 'file': 'One-offs/My stand black.3mf', 'product': 'Kit'})
    with app.db() as d:
        d.execute("insert into items (id, order_name, order_id, date, title, variant, sku, quantity, to_send, price, channel, note) values ('K', '#7', '7', ?, 'Kit', 'Black', 'KIT_black', 2, 2, 5, 'web', '')", [app.now()])
    must_fail(lambda: app.one_plate(['K']), 'has 2 plates')
    choice = app.get_parts({'item': 'K'})['plates'][1]
    only = {'from': 'K', 'replace': True, 'picks': [{'plate': 2, 'objects': [choice['objects'][0]['id']]}]}
    must_fail(lambda: app.add_item(only | {'copies': 3}), 'not that many')
    part = app.add_item(only | {'copies': 2})['id']
    assert (find('K')['left'], find(part)['left'], find(part)['order_name'], find(part)['colour']) == (0, 2, '#7', 'black') and find(part)['due'] == find('K')['due'] != ''
    assert app.waiting_orders()['7'] == 2
    must_fail(lambda: app.mark_sent({'order_id': '7'}), 'Not everything')
    app.remove_item({'id': part})
    assert find('K')['left'] == 2 and app.waiting_orders()['7'] == 2 and not find(part)
    part = app.add_item(only | {'copies': 2})['id']
    app.mark({'ids': ['K'], 'event': 'undo'})
    assert find('K')['left'] == 2 and not find(part)
    part = app.add_item(only | {'copies': 2})['id']
    app.mark({'ids': [part], 'event': 'printed'})
    assert app.waiting_orders()['7'] == 0 and find('K')['left'] == 0
    with app.db() as d:
        d.execute("delete from items where channel = 'oneoff' or order_id = '7'")
    app.write_list(before)

    # a model that is sold as blue, but printed in sky blue
    app.save_model({'sku': 'SKY', 'file': 'Stands/two parts.3mf', 'product': 'Sky'})
    app.change_stock({'sku': 'SKY', 'colour': 'blue', 'add': 2})
    app.add_item({'sku': 'SKY', 'colour': 'blue', 'copies': 1})
    sky = lambda: next((i['variant'], i['colour'], i['hex']) for i in app.load_items() if i['key'] == 'SKY')
    assert sky() == ('Blue', 'blue', '#0056B8') and app.stock_left()['SKY', 'blue'] == 2
    model = {'old': 'SKY', 'sku': 'SKY', 'file': 'Stands/two parts.3mf', 'product': 'Sky'}
    app.save_model(model | {'shade': 'sky blue'})
    assert sky() == ('Blue', 'sky blue', '#56B7E6') and app.stock_left()['SKY', 'sky blue'] == 2
    app.change_stock({'sku': 'SKY', 'colour': 'blue', 'add': 1})
    assert app.stock_left()['SKY', 'sky blue'] == 3 and app.shaded({'shade': 'sky blue'}, 'red') == 'red'
    assert app.bambu.shade('#56B7E6') == 'sky blue' and app.bambu.shade('#0056B8') == 'blue'  # the rolls in the printer
    must_fail(lambda: app.save_model(model | {'shade': 'sea blue'}), 'not one of the colours')
    app.save_model(model)
    assert sky()[1] == 'blue' and app.stock_left()['SKY', 'blue'] == 3
    app.remove_item({'id': next(i['id'] for i in app.load_items() if i['key'] == 'SKY')})
    app.change_stock({'sku': 'SKY', 'colour': 'blue', 'add': -3})
    app.delete_model({'sku': 'SKY'})

    # comparing with the store, over two pages
    def variant(sku, *options):
        return {'title': ' / '.join(options), 'sku': sku, 'selectedOptions': [{'value': o} for o in options], 'product': {'title': 'Stand'}}
    pages = {None: [variant('NEW_blue', 'Blue', 'SNES (Europe) / Super Famicon')], 'x': [variant('PS2_NEW_red', 'Red'), variant('', 'Red', 'Case')]}
    app.shopify = lambda query, v: {'productVariants': {'nodes': pages[v['after']], 'pageInfo': {'hasNextPage': not v['after'], 'endCursor': 'x'}}}
    assert app.check_store() == {
        'missing': [{'sku': 'NEW', 'product': 'Stand', 'variant': 'SNES (Europe) / Super Famicon'}], 'gone': ['GBA2'],
        'without_sku': [{'product': 'Stand', 'variants': 1, 'options': ['Case']}]}

    def denied(query, variables):
        raise RuntimeError('Shopify: [{"extensions": {"code": "ACCESS_DENIED"}}]')
    app.shopify = denied
    must_fail(app.check_store, 'read_products')

    # starting Bambu Studio: only when it is off, and wait until its helper answers
    asked, state = [], {'on': False, 'tries': 0}

    def online():
        state['tries'] += state['on']
        return state['tries'] > 1
    bambu.online, app.time.sleep, app.POWER = online, lambda seconds: None, 'http://power'
    app.power = lambda action='': asked.append(action) or state.update(on=True)
    app.wake()
    app.wake()
    assert asked == ['start']

    # while a print is sliced and models are estimated, it stays on until both are done. An opened window keeps it on
    asked.clear()
    state.update(on=False, tries=0)
    app.power = lambda action='': asked.append(action) or state.update(on=action == 'start', tries=0)
    with app.studio():
        with app.studio():
            pass
        assert asked == ['start']
    assert asked == ['start', 'stop']
    with app.studio():
        app.windows['opened'] += 1
    assert asked == ['start', 'stop', 'start']

    # new models are estimated although it is off. Without anything to do, it stays off
    asked.clear()
    state.update(on=False, tries=0)
    model, app.to_estimate = {'file': 'x.3mf', 'found': True, 'stamp': 'new', 'estimated': False}, lambda: [('x.3mf', model, None)]
    bambu.estimate = lambda path, pick: model.update(estimated=True) or (90, 40.5, False)
    app.estimate_models()
    app.estimate_models()
    with app.db() as d:
        assert tuple(d.execute("select minutes, grams from estimates where file = 'x.3mf'").fetchone()) == (90, 40.5) and asked == ['start', 'stop']
print('ok')
