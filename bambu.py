"""Reads and writes Bambu Studio projects (3MF files are zip archives) and hands them to Bambu Studio."""
import html
import io
import itertools
import json
import math
import re
from functools import lru_cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZIP_DEFLATED, ZipFile

import picture
from slicer import slicer

HERE = Path(__file__).parent
CONFIG = json.loads((HERE / 'config.json').read_text('utf-8'))
COLOURS = CONFIG['colours']  # name: [filament slot in base.3mf, colour]
PROJECT, MODEL = 'Metadata/project_settings.config', 'Metadata/model_settings.config'
ROOT, LINKS = '3D/3dmodel.model', '3D/_rels/3dmodel.model.rels'
PICTURE, SMALL_PICTURE = 'Metadata/plate_1.png', 'Metadata/plate_1_small.png'
BRIM_EARS = 'Metadata/brim_ear_points.txt'
PER_OBJECT = BRIM_EARS, 'Metadata/layer_heights_profile.txt'
SEQUENCE, LAYERS = 'Metadata/filament_sequence.json', 'Metadata/custom_gcode_per_layer.xml'  # these have a part for each plate
OBJECT = r'<object id=.*?</object>'  # one object in MODEL
PLATE = r'<plate>.*?</plate>'
KEPT = 'enable_support', 'support_type', 'brim_type'  # settings a model may keep from its own file


class TooBig(ValueError):
    pass


class Offline(ValueError):
    """Bambu Studio on the server cannot be reached."""


def shade(colour):
    """Return the shop's name of the colour that comes closest to a hex colour, or '' if none does."""
    rgb = lambda text: [int(text.lstrip('#')[i:i + 2], 16) for i in (0, 2, 4)]
    distance = {name: sum((a - b) ** 2 for a, b in zip(rgb(colour), rgb(value))) ** .5 for name, (_, value) in COLOURS.items()}
    name = min(distance, key=distance.get)
    return name if distance[name] <= 60 else ''


def read(source, pick=None):
    """Return the files inside a saved project, or only what 'pick' names of it: a plate, and the objects on that."""
    with ZipFile(source) as src:
        files = {name: src.read(name) for name in src.namelist()}
    if PROJECT not in files or MODEL not in files:
        raise ValueError(f'{source.name} has no print settings. Open it in Bambu Studio and save it as a project.')
    files[MODEL] = files[MODEL].decode()
    return keep(files, **pick) if pick else files


def value(text, key):
    found = re.search(rf'key="{key}" value="([^"]*)"', text)
    return html.unescape(found[1]) if found else ''


def plates(model):
    """Return the plates that hold something: number, name and objects. An object is known by its number and that of its copy."""
    names, found = {re.search(r'id="(\d+)"', own)[1]: value(own, 'name') for own in re.findall(OBJECT, model, re.S)}, []
    for number, plate in enumerate(re.findall(PLATE, model, re.S), 1):
        objects, seen = [], {}
        for one in re.findall(r'<model_instance>.*?</model_instance>', plate, re.S):
            name = names.get(value(one, 'object_id')) or 'Part'
            seen[name] = seen.get(name, 0) + 1
            objects.append({'id': f"{value(one, 'object_id')}:{value(one, 'instance_id')}", 'name': name + f' ({seen[name]})' * (seen[name] > 1)})
        if objects:
            found.append({'number': number, 'name': value(plate, 'plater_name') or f'Plate {number}', 'objects': objects})
    return found


@lru_cache(1000)
def sizes(source, stamp):
    """Return the number of plates and of objects in a file. The stamp makes sure that a changed file is read again."""
    try:
        with ZipFile(source) as z:
            found = plates(z.read(MODEL).decode())
    except Exception:  # find() and read() say what is wrong with it once it is printed
        return 1, 1
    return len(found), sum(len(plate['objects']) for plate in found)


@lru_cache(8)
def outline(source, stamp):
    """Return the plates of a file. Each object also has the filaments it uses, and whether it is painted in several."""
    files = read(source)
    hexes = json.loads(files[PROJECT])['filament_colour']
    own = {number: {'slots': slots, 'hexes': [hexes[slot - 1] for slot in slots or [1] if slot <= len(hexes)], 'painted': painted}
           for number, (slots, painted) in filaments(files).items()}
    return [plate | {'objects': [one | own[one['id'].split(':')[0]] for one in plate['objects']]} for plate in plates(files[MODEL])]


def filaments(files):
    """Return for each object the filaments it uses, and whether it is painted finer than whole triangles."""
    root, found = files[ROOT].decode(), {}
    bodies = {picture.attribute(tag, 'id'): body for tag, body in re.findall(r'<object ([^>]*)>(.*?)</object>', root, re.S)}
    for text in re.findall(OBJECT, files[MODEL], re.S):
        number = re.search(r'id="(\d+)"', text)[1]
        own = {int(slot) for slot in re.findall(r'key="extruder" value="([1-9]\d*)"', text)}
        inside, paths = used(root, {number})
        slots, painted = set(), False
        for mesh in [bodies.get(one, '').encode() for one in inside] + [files.get(path, b'') for path in paths]:
            codes = re.findall(rb'paint_color="([^"]*)"', mesh)
            # A triangle in one filament has the code 4, 8, 0C, 1C, 2C and so on. Longer codes divide it
            whole = {code: 1 if code == b'4' else 2 if code == b'8' else int(code[:1], 16) + 3 if re.fullmatch(rb'[0-9A-D]C', code) else 0 for code in set(codes)}
            painted |= 0 in whole.values()
            slots |= set(whole.values()) - {0}
            if len(codes) < mesh.count(b'<triangle '):  # the rest has the filament of its object
                slots |= own
        found[number] = sorted(slots or own), painted
    return found


def used(root, numbers):
    """Return the numbers of these objects and all that they are made of, and the files that hold their shapes."""
    objects = {picture.attribute(tag, 'id'): body for tag, body in re.findall(r'<object ([^>]*)>(.*?)</object>', root, re.S)}
    found, paths = list(numbers), set()
    for number in found:  # it grows on the way
        for tag in re.findall(r'<component ([^>]*)/>', objects.get(number, '')):
            path, inner = picture.attribute(tag, 'p:path'), picture.attribute(tag, 'objectid')
            if path:
                paths.add(path.lstrip('/'))
            elif inner not in found:
                found.append(inner)
    return set(found), paths


def keep(files, plate, objects, **_):
    """Return a project with nothing but these objects of one plate, at the same place on what is now its only plate."""
    model, chosen = files[MODEL], set(objects)
    known = next((one['objects'] for one in plates(model) if one['number'] == plate), [])
    if not chosen or not chosen <= {one['id'] for one in known}:
        raise ValueError('The 3MF file has changed since its parts were chosen. Remove this print and choose the parts again.')
    numbers, all_plates, settings = {one.split(':')[0] for one in chosen}, re.findall(PLATE, model, re.S), json.loads(files[PROJECT])
    # Bambu Studio lays the plates out in a square, with a fifth of a plate between them
    across, down = (max(float(corner.split('x')[axis]) for corner in settings['printable_area']) * 1.2 for axis in (0, 1))
    row, column = divmod(plate - 1, math.ceil(len(all_plates) ** .5))
    root, copies = files[ROOT].decode(), {}
    needed, paths = used(root, numbers)

    def place(m):
        number = picture.attribute(m[0], 'objectid')
        copies[number] = copies.get(number, -1) + 1
        if f'{number}:{copies[number]}' not in chosen:
            return ''
        where = picture.matrix(picture.attribute(m[0], 'transform'))
        where[9], where[10] = where[9] - column * across, where[10] + row * down
        return re.sub(r' transform="[^"]*"', '', m[0]).replace('<item ', f'<item transform="{" ".join(f"{x:.9g}" for x in where)}" ', 1)

    root = re.sub(r'<item [^>]*/>', place, root)
    root = re.sub(r'\s*<object ([^>]*)>.*?</object>', lambda m: m[0] if picture.attribute(m[1], 'id') in needed else '', root, flags=re.S)
    left = {name: data for name, data in files.items() if not re.match(r'Metadata/((plate|top|pick)_|slice_info|cut_information)', name)
            and (not name.startswith('3D/Objects/') or name in paths)}
    if LINKS in left:
        left[LINKS] = re.sub(r'\s*<Relationship [^>]*/>', lambda m: m[0] if picture.attribute(m[0], 'Target').lstrip('/') in left else '', files[LINKS].decode())
    own = [(re.search(r'id="(\d+)"', text)[1], text) for text in re.findall(OBJECT, model, re.S)]
    turn, seen = {str(n): str(k) for k, n in enumerate((n for n, (number, _) in enumerate(own, 1) if number in numbers), 1)}, {}
    for name in PER_OBJECT:  # these count the objects from 1
        if name in left:
            left[name] = re.sub(r'^object_id=(\d+)(.*\n?)', lambda m: f'object_id={turn[m[1]]}{m[2]}' if m[1] in turn else '', left[name].decode(), flags=re.M)

    def instance(m):
        number = value(m[0], 'object_id')
        if f"{number}:{value(m[0], 'instance_id')}" not in chosen:
            return ''
        seen[number] = seen.get(number, -1) + 1
        return re.sub(r'(key="instance_id" value=")\d+', rf'\g<1>{seen[number]}', m[0])

    text = re.sub(r'\s*<model_instance>.*?</model_instance>', instance, all_plates[plate - 1], flags=re.S)
    text = re.sub(r'\s*<metadata key="\w*_file" [^>]*/>', '', text)  # pictures that show the whole plate
    text = re.sub(r'(key="plater_id" value=")\d+', r'\g<1>1', text)
    settings |= {key: settings[key][plate - 1:plate] or settings[key][:1] for key in ('wipe_tower_x', 'wipe_tower_y') if isinstance(settings.get(key), list)}
    if SEQUENCE in left:
        left[SEQUENCE] = json.dumps({'plate_1': json.loads(left[SEQUENCE]).get(f'plate_{plate}', {'sequence': []})})
    if LAYERS in left:  # pauses and changes of colour at a height
        left[LAYERS] = re.sub(PLATE, lambda m: re.sub(r'(<plate_info id=")\d+', r'\g<1>1', m[0]) if f'<plate_info id="{plate}"' in m[0] else '',
                              left[LAYERS].decode(), flags=re.S)
    objects = '\n'.join(text for number, text in own if number in numbers)
    left = {name: data.encode() if isinstance(data, str) else data for name, data in left.items()}
    return left | {ROOT: root.encode(), PROJECT: json.dumps(settings, indent=4),
                   MODEL: f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n{objects}\n{text}\n</config>\n'}


def object_names(model):
    return [html.unescape(name) for name in re.findall(r'<object id=[^>]*>.*?key="name" value="([^"]*)"', model, re.S)]


def name_objects(files, title):
    """Name every object after its print. Bambu Studio and the printer show these names when one print is cancelled."""
    total, numbers = len(re.findall(OBJECT, files[MODEL], re.S)), itertools.count(1)

    def rename(m):
        name = html.escape(f'{title} part {next(numbers)}' if total > 1 else title)
        single = m[0].count('<part ') == 1  # then the only part gets the name too
        return re.sub(r'(key="name" value=")[^"]*', lambda n: n[1] + name, m[0], count=1 + single)

    return files | {MODEL: re.sub(OBJECT, rename, files[MODEL], flags=re.S)}


def shop(files, colours):
    """Return a project with base.3mf's printer, preset and filaments, and these colours in their slots. It keeps its supports and brim ears."""
    with ZipFile(HERE / 'base.3mf') as base:
        settings = json.loads(base.read(PROJECT))
        plate = dict(re.findall(r'key="(filament_\w*map\w*)" value="([^"]*)"', base.read(MODEL).decode()))
    for slot, colour in colours.items():
        settings['filament_colour'][slot - 1] = settings['filament_multi_colour'][slot - 1] = colour
    saved, kept, objects = json.loads(files[PROJECT]), {}, files[MODEL]
    if saved.get('enable_support') == '1':  # the model needs supports, whatever the preset says
        kept |= {'enable_support': '1', 'support_type': saved['support_type']}
    if BRIM_EARS in files and saved.get('brim_type') in ('brim_ears', 'painted'):  # ears were placed by hand
        kept['brim_type'] = 'brim_ears'
    settings |= kept
    changed = settings['different_settings_to_system']
    changed[0] = ';'.join(sorted({*changed[0].split(';'), *kept} - {''}))
    # OrcaSlicer calls hand-placed ears "painted". Bambu Studio does not know that word and would ignore the ears.
    objects = objects.replace('key="brim_type" value="painted"', 'key="brim_type" value="brim_ears"')
    for key, value in plate.items():
        objects = re.sub(rf'(key="{key}" value=")[^"]*', rf'\g<1>{value}', objects)
    return {name: data for name, data in files.items() if name != 'Metadata/slice_info.config'} | {PROJECT: json.dumps(settings, indent=4), MODEL: objects}


def recolour(source, colour, pick=None):
    """Return the files of a single-colour project with base.3mf's printer, preset and filaments, in the given colour."""
    slot, hex_colour = COLOURS[colour]
    files = read(source, pick)
    found = filaments(files).values()
    if len({one for slots, _ in found for one in slots}) > 1 or any(painted for _, painted in found):
        raise ValueError(f'{source.name} has more than one colour, so it cannot be recoloured.')
    files = shop(files, {slot: hex_colour})
    # What is left of paint is all in one filament, and would win over the chosen one
    files |= {name: re.sub(rb' paint_color="[^"]*"', b'', data) for name, data in files.items() if name.endswith('.model') and b'paint_color="' in data}
    return files | {MODEL: re.sub(r'(key="extruder" value=")\d+', rf'\g<1>{slot}', files[MODEL])}


def base_settings():
    with ZipFile(HERE / 'base.3mf') as base:
        return json.loads(base.read(PROJECT))


def converts(saved):
    """Whether a project with these settings can get the shop's printer and preset and still keep its own colours."""
    kinds, ours = saved.get('filament_type', []), base_settings()['filament_type']
    return 0 < len(kinds) <= len(ours) and kinds == ours[:len(kinds)]


def free_spot(files):
    """Return where to put the wipe tower so that it stays as far from the parts and the edges of the bed as it can."""
    size, brim, bed, boxes = 42, 3, [max(float(corner.split('x')[axis]) for corner in json.loads(files[PROJECT])['printable_area']) for axis in (0, 1)], []
    # shortcut: towers came out up to 40 mm wide with their brim. Raise the size if one with more colours is wider
    for points, _ in picture.meshes(files, ROOT, files[MODEL]):
        across, back, _ = zip(*points)
        boxes.append((min(across), min(back), max(across), max(back)))

    def gap(spot):
        x, y = spot
        edges = min(x, y, bed[0] - x - size, bed[1] - y - size)
        return min([edges, *(max(left - x - size, x - right, front - y - size, y - back) for left, front, right, back in boxes)])

    x, y = max(itertools.product(*(range(1, int(side) - size, 3) for side in bed)), key=gap)
    return {'wipe_tower_x': [str(x + brim)], 'wipe_tower_y': [str(y + brim)]}


def as_saved(source, pick=None):
    """Return a project in its own colours. If it was saved for another printer, it gets the shop's printer and preset where that is possible."""
    files = read(source, pick)
    saved, base = json.loads(files[PROJECT]), base_settings()
    if saved['printer_settings_id'] == base['printer_settings_id'] or not converts(saved) or files[MODEL].count('<plate>') != 1:
        return files
    files, colours = shop(files, dict(enumerate(saved['filament_colour'], 1))), saved['filament_colour']
    settings, own, all_slots = json.loads(files[PROJECT]), saved.get('flush_volumes_matrix', []), len(base['filament_type'])
    if len(own) >= len(colours) ** 2:  # how much to flush between two colours depends on the colours. A second nozzle comes after the first
        for old, new in itertools.product(range(len(colours)), repeat=2):
            settings['flush_volumes_matrix'][old * all_slots + new] = own[old * len(colours) + new]
    # Keep everything as far from the middle of the bed as it was
    x, y = (max(float(corner.split('x')[axis]) for corner in base['printable_area']) / 2
            - max(float(corner.split('x')[axis]) for corner in saved['printable_area']) / 2 for axis in (0, 1))

    def shift(m):
        where = picture.matrix(picture.attribute(m[0], 'transform'))
        where[9], where[10] = where[9] + x, where[10] + y
        return re.sub(r' transform="[^"]*"', '', m[0]).replace('<item ', f'<item transform="{" ".join(f"{n:.9g}" for n in where)}" ', 1)

    # Printing one object after the other needs space around each, and how much depends on the printer
    model = re.sub(r'\s*<metadata key="print_sequence" [^>]*/>', '', files[MODEL])
    files |= {MODEL: model, PROJECT: json.dumps(settings), ROOT: re.sub(r'<item [^>]*/>', shift, files[ROOT].decode()).encode()}
    # The saved spot of the wipe tower can be on top of a part: a file that prints one object after the other does not use it
    return files | {PROJECT: json.dumps(settings | free_spot(files), indent=4)}


def profile(settings):
    """Describe the settings that a project is sliced with."""
    first = lambda key: str(settings[key][0] if isinstance(settings.get(key), list) else settings.get(key, '?'))
    supports = f"supports: {first('support_type')}" if first('enable_support') == '1' else 'no supports'
    return (f"{first('print_settings_id')}, {first('printer_settings_id')}, {first('layer_height')} mm layers, "
            f"{first('wall_loops')} walls, {first('sparse_infill_density')} {first('sparse_infill_pattern')} infill, {supports}")


def profiles(saved):
    """Return the profile for one colour, and for a file that prints in its own colours."""
    base = base_settings()
    kept = {key: saved[key] for key in ('enable_support', 'support_type') if saved.get('enable_support') == '1'}
    ours = profile(base | kept)
    return ours, ours if saved['printer_settings_id'] != base['printer_settings_id'] and converts(saved) else profile(saved)


def combine(parts):
    """Merge recoloured projects onto one plate. They overlap until arrange() places them."""
    with ZipFile(HERE / 'base.3mf') as base:
        preset = json.loads(base.read(PROJECT))
    first = parts[0]
    merged = {name: data for name, data in first.items()
              if not name.startswith('3D/Objects/') and not name.endswith('.png') and name != 'Metadata/cut_information.xml'}
    resources = items = links = objects = ''
    per_object, count = {}, 0
    for n, files in enumerate(parts):
        def renumber(tag, text):
            return re.sub(rf'(<{tag}=")(\d+)', lambda m: f'{m[1]}{int(m[2]) + n * 1000}', text)

        root, rels = (files[name].decode().replace('/3D/Objects/', f'/3D/Objects/{n}_') for name in (ROOT, LINKS))
        root = re.sub(r' p:UUID="[^"]*"', '', root)
        # Every mesh needs its own number: Bambu Studio replaces meshes that share one with copies of the first.
        root = re.sub(r'(<component [^>]*objectid=")(\d+)', lambda m: f'{m[1]}{int(m[2]) + n * 1000}', root)
        resources += renumber('object id', re.search(r'<resources>(.*)</resources>', root, re.S)[1])
        items += renumber('item objectid', re.search(r'<build[^>]*>(.*)</build>', root, re.S)[1])
        links += ''.join(re.findall(r'<Relationship .*?/>', rels.replace('Id="', f'Id="part{n}-')))
        merged |= {name.replace('3D/Objects/', f'3D/Objects/{n}_'): renumber('object id', data.decode())
                   for name, data in files.items() if name.startswith('3D/Objects/')}
        settings = json.loads(files[PROJECT])
        found = re.findall(OBJECT, files[MODEL], re.S)
        for own in found:
            tag, rest = own.split('>', 1)
            kept = ''.join(f'\n    <metadata key="{key}" value="{settings[key]}"/>' for key in KEPT
                           if settings[key] != preset[key] and f'key="{key}"' not in rest)
            objects += renumber('part id', renumber('object id', f'{tag}>{kept}{rest}\n'))
        for name in PER_OBJECT:
            text = re.sub(r'(object_id=)(\d+)', lambda m: f'{m[1]}{int(m[2]) + count}', files.get(name, b'').decode())
            if 'brim_points_format_version=0' in text:  # version 1 adds a part number (-1 is any) after each 4 values
                text = re.sub(r'((?:[-\d.]+ ){3}[-\d.]+)(?= |$)', r'\1 -1', text, flags=re.M).replace('version=0', 'version=1')
            per_object[name] = per_object.get(name, '') + ''.join(
                f'{line}\n' for line in text.splitlines() if line.startswith('object_id=') or not per_object.get(name))
        count += len(found)
    instances = ''.join(f'''<model_instance>
      <metadata key="object_id" value="{item}"/>
      <metadata key="instance_id" value="0"/>
      <metadata key="identify_id" value="{i}"/>
    </model_instance>''' for i, item in enumerate(re.findall(r'<item objectid="(\d+)"', items), 1))
    plate = re.search(r'<plate>.*?</plate>', first[MODEL], re.S)[0]
    plate = re.sub(r'<model_instance>.*?</model_instance>', '', plate, flags=re.S).replace('</plate>', instances + '</plate>')
    root, rels = first[ROOT].decode(), first[LINKS].decode()
    merged[ROOT] = re.sub(r'(<resources>).*(</resources>.*<build[^>]*>).*(</build>)',
                          lambda m: m[1] + resources + m[2] + items + m[3], root, flags=re.S)
    merged[LINKS] = re.sub(r'<Relationship .*/>', lambda m: links, rels, flags=re.S)
    merged[MODEL] = f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n{objects}\n{plate}\n</config>\n'
    merged[PROJECT] = json.dumps(json.loads(first[PROJECT]) | {
        key: preset[key] for key in (*KEPT, 'different_settings_to_system')}, indent=4)
    return merged | {name: text for name, text in per_object.items() if text}


def save(files, target):
    with ZipFile(target, 'w', ZIP_DEFLATED) as out:
        for name, data in files.items():
            out.writestr(name, data)


def add_room(m):
    """Mark an object with brim ears as supported while it is placed. Otherwise prints get 2 mm between them, which cuts ears off."""
    if 'value="brim_ears"' not in m[0] or 'key="enable_support"' in m[0]:
        return m[0]
    supported = '<metadata key="enable_support" value="1"/><metadata key="support_type" value="normal(auto)"/>'
    return m[0].replace('>', '>' + supported, 1).replace('key="name" value="', 'key="name" value="[ears] ', 1)


def remove_mark(m):
    if 'value="[ears] ' not in m[0]:
        return m[0]
    text = re.sub(r'\s*<metadata key="(enable_support|support_type)" value="[^"]*"/>', '', m[0])
    return text.replace('value="[ears] ', 'value="', 1)


def studio(action, files, name=''):
    """Have Bambu Studio arrange, slice or open a project: on the server if config.json names one, else on this computer."""
    project = io.BytesIO()
    save(files, project)
    if not CONFIG.get('slicer'):
        return slicer.run(CONFIG['bambu_studio'], action, project.getvalue(), name)
    request = Request(f"{CONFIG['slicer']}{action}?{urlencode({'name': name})}", project.getvalue(), {'Content-Type': slicer.TYPE})
    try:
        with urlopen(request, timeout=330) as reply:
            return reply.read()
    except HTTPError as e:
        raise ValueError(e.read().decode())
    except OSError:
        raise Offline('Bambu Studio on the server does not answer. Is its container running, with the print queue helper?')


def online():
    try:
        return urlopen(CONFIG['slicer'], timeout=3).status == 200
    except OSError:
        return False


def arrange(files):
    """Let Bambu Studio place the objects, adding plates when one is full. Return the project and its number of plates."""
    try:
        placed = studio('/arrange', files | {MODEL: re.sub(OBJECT, add_room, files[MODEL], flags=re.S)})
    except Offline:
        raise
    except ValueError as e:
        raise ValueError(f'Bambu Studio could not arrange these together: {e}')
    with ZipFile(io.BytesIO(placed)) as z:
        files = {name: z.read(name) for name in z.namelist()}
    objects = re.sub(OBJECT, remove_mark, files[MODEL].decode(), flags=re.S)
    on_plates = set(re.findall(r'key="object_id" value="(\d+)"', objects))
    left_out = {html.unescape(name) for number, name in re.findall(
        r'<object id="(\d+)"[^>]*>.*?key="name" value="([^"]*)"', objects, re.S) if number not in on_plates}
    if left_out:  # Bambu Studio leaves these beside the plates without a warning
        raise TooBig(f"Too big to share a plate: {', '.join(sorted(left_out))}.")
    return files | {MODEL: objects}, objects.count('<plate>')


def estimate(source, pick=None):
    """Slice one copy in the background and return (minutes, grams, whether its colours are fixed). Of a file with several plates, add them up."""
    if not pick and len(found := plates(read(source)[MODEL])) > 1:
        each = [estimate(source, {'plate': plate['number'], 'objects': [one['id'] for one in plate['objects']]}) for plate in found]
        minutes, grams, fixed = zip(*each)
        return *((sum(minutes), round(sum(grams), 1)) if None not in minutes else (None, None)), any(fixed)
    try:
        files, fixed = recolour(source, 'black', pick), False
    except ValueError:  # a fixed-colour model keeps its colours
        files, fixed = as_saved(source, pick), True
    try:
        sliced = studio('/slice', files)
    except Offline:
        raise
    except ValueError:
        return None, None, fixed  # for example a project that does not fit on the bed
    return *details(sliced)[:2], fixed


def details(sliced):
    """Return the minutes and grams of a sliced project, and for each of its filaments (type, colour), or None if unused."""
    with ZipFile(io.BytesIO(sliced)) as z:
        info, settings = z.read('Metadata/slice_info.config').decode(), json.loads(z.read(PROJECT))
    seconds, grams = (sum(map(float, re.findall(rf'key="{key}" value="([\d.]+)"', info))) for key in ('prediction', 'weight'))
    used = {int(number): (kind, colour) for number, kind, colour in re.findall(
        r'<filament id="(\d+)"[^>]*? type="([^"]*)" color="([^"]*)"', info)}
    return round(seconds / 60), round(grams, 1), [used.get(n) for n in range(1, len(settings['filament_colour']) + 1)]


def objects(sliced):
    """Return the name, cancel number and place on the plate of each object in a sliced project."""
    with ZipFile(io.BytesIO(sliced)) as z:
        info, plate = z.read('Metadata/slice_info.config').decode(), json.loads(z.read('Metadata/plate_1.json'))
    places = {}
    for box in plate['bbox_objects']:
        x, y = ((box['bbox'][n] + box['bbox'][n + 2]) / 2 for n in (0, 1))
        words = 'front' * (y < 90) or 'back' * (y > 166), 'left' * (x < 90) or 'right' * (x > 166)
        places.setdefault(box['name'], []).append(' '.join(filter(None, words)) or 'middle')
    return [(name, int(number), places[name].pop(0) if places.get(name) else '') for number, name in (
        (number, html.unescape(name)) for number, name in re.findall(r'<object identify_id="(\d+)" name="([^"]*)"', info))]


def with_picture(sliced):
    """Return the sliced project with a picture of its plate for the printer's screen, and the picture itself."""
    with ZipFile(io.BytesIO(sliced)) as z:
        files = {name: z.read(name) for name in z.namelist()}
    if PICTURE in files:
        return sliced, files[PICTURE]
    colour = next(filter(None, details(sliced)[2]))[1]
    rows = picture.draw(picture.meshes(files, ROOT, files[MODEL].decode()), bytes.fromhex(colour[1:7]))
    files |= {PICTURE: picture.png(rows), SMALL_PICTURE: picture.png(picture.shrink(rows))}
    types, links, objects = (files[name].decode() for name in ('[Content_Types].xml', '_rels/.rels', MODEL))
    if 'Extension="png"' not in types:
        types = types.replace('</Types>', ' <Default Extension="png" ContentType="image/png"/>\n</Types>')
    for n, (target, kind) in enumerate((
            (PICTURE, 'http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail'),
            (PICTURE, 'http://schemas.bambulab.com/package/2021/cover-thumbnail-middle'),
            (SMALL_PICTURE, 'http://schemas.bambulab.com/package/2021/cover-thumbnail-small'))):
        if kind not in links:
            links = links.replace('</Relationships>', f' <Relationship Target="/{target}" Id="picture-{n}" Type="{kind}"/>\n</Relationships>')
    if 'key="thumbnail_file"' not in objects:
        objects = objects.replace('</plate>', f'  <metadata key="thumbnail_file" value="{PICTURE}"/>\n  </plate>', 1)
    result = io.BytesIO()
    save(files | {'[Content_Types].xml': types, '_rels/.rels': links, MODEL: objects}, result)
    return result.getvalue(), files[PICTURE]


def preview(source, plate=1):
    with ZipFile(source) as z:
        return z.read(f'Metadata/plate_{plate}.png')
