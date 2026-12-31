"""Draws a plate, for sliced files that Bambu Studio left without a picture: on the server it has no graphics while it slices."""
import html
import re
import struct
import zlib

BACKGROUND = 123, 130, 138  # both black and white prints show on it
SIZE, SMALL = 512, 128


def matrix(text):
    return [float(x) for x in text.split()] if text else [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]


def move(points, m):
    return [(x * m[0] + y * m[3] + z * m[6] + m[9], x * m[1] + y * m[4] + z * m[7] + m[10], x * m[2] + y * m[5] + z * m[8] + m[11])
            for x, y, z in points]


def attribute(tag, name):
    found = re.search(rf'\b{name}="([^"]*)"', tag)
    return html.unescape(found[1]) if found else ''


def meshes(files, root, settings):
    """Yield the points and triangles of everything on the plate that gets printed."""
    models = {name: files[name].decode() for name in files if name.endswith('.model')}
    objects = {(name, attribute(tag, 'id')): body for name, text in models.items()
               for tag, body in re.findall(r'<object ([^>]*)>(.*?)</object>', text, re.S)}
    # Modifiers and cut-outs are in the file too, but they are not solid.
    hidden = {number for number, kind in re.findall(r'<part id="(\d+)" subtype="([^"]*)"', settings) if kind != 'normal_part'}

    def solids(name, number, moves):
        body = objects[name, number]
        for tag in re.findall(r'<component ([^>]*)/>', body):
            if attribute(tag, 'objectid') not in hidden:
                yield from solids(attribute(tag, 'p:path').lstrip('/') or name, attribute(tag, 'objectid'), [matrix(attribute(tag, 'transform')), *moves])
        points = [tuple(map(float, point)) for point in re.findall(r'<vertex x="([^"]*)" y="([^"]*)" z="([^"]*)"', body)]
        for m in moves:
            points = move(points, m)
        if points:
            yield points, [tuple(map(int, corners)) for corners in re.findall(r'<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"', body)]

    for tag in re.findall(r'<item ([^>]*)/>', models[root]):
        if attribute(tag, 'printable') != '0':
            yield from solids(root, attribute(tag, 'objectid'), [matrix(attribute(tag, 'transform'))])


def draw(solids, colour):
    """Return the pixels, seen from above at an angle, as rows of (red, green, blue)."""
    shape = []
    for points, triangles in solids:
        # Turn a quarter of the way around, then look down at it: across, up, and towards the eye.
        shape.append(([((x + y) * .7071, (y - x) * .4056 + z * .8192, (x - y) * .5792 + z * .5736) for x, y, z in points], triangles))
    across, up = ([point[axis] for points, _ in shape for point in points] for axis in (0, 1))
    left, bottom = min(across), min(up)
    scale = SIZE * .88 / max(max(across) - left, max(up) - bottom)
    left -= (SIZE / scale - max(across) + left) / 2
    top = max(up) + (SIZE / scale - max(up) + bottom) / 2
    depth, pixels = [-1e9] * (SIZE * SIZE), [BACKGROUND] * (SIZE * SIZE)
    base = [60 + part * 195 / 255 for part in colour]  # black stays visible
    shades = [tuple(int(part * (.35 + .65 * n / 63)) for part in base) for n in range(64)]
    for points, triangles in shape:
        points = [((x - left) * scale, (top - y) * scale, z * scale) for x, y, z in points]
        for a, b, c in triangles:
            (ax, ay, az), (bx, by, bz), (cx, cy, cz) = points[a], points[b], points[c]
            ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
            nz = ux * vy - uy * vx
            if not nz:
                continue  # seen from the side
            low, high = min(ay, by, cy), max(ay, by, cy)
            first, last = int(low + .5), int(high + .5)
            if first == last:
                continue  # between two rows of pixels
            nx, ny = uy * vz - uz * vy, uz * vx - ux * vz
            light = (nx * -.35 + ny * -.55 + nz * .76) / (nx * nx + ny * ny + nz * nz) ** .5
            shade = shades[int(63 * min(1, abs(light)))]
            right, down = -nx / nz, -ny / nz  # how the depth changes per pixel
            for y in range(max(0, first), min(SIZE, last)):
                middle, ends = y + .5, []
                for px, py, qx, qy in ((ax, ay, bx, by), (bx, by, cx, cy), (cx, cy, ax, ay)):
                    if (py <= middle) != (qy <= middle):
                        ends.append(px + (middle - py) * (qx - px) / (qy - py))
                if len(ends) < 2:
                    continue
                start, end = int(min(ends) + .5), int(max(ends) + .5)
                near, place = az + (start + .5 - ax) * right + (middle - ay) * down, y * SIZE + start
                for place in range(place, place + end - start):
                    if near > depth[place]:
                        depth[place], pixels[place] = near, shade
                    near += right
    return [pixels[n:n + SIZE] for n in range(0, SIZE * SIZE, SIZE)]


def shrink(rows):
    step = SIZE // SMALL
    return [[tuple(sum(rows[y + i][x + j][part] for i in range(step) for j in range(step)) // step ** 2 for part in range(3))
             for x in range(0, SIZE, step)] for y in range(0, SIZE, step)]


def png(rows):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    data = b''.join(b'\0' + bytes(part for pixel in row for part in pixel) for row in rows)
    head = struct.pack('>IIBBBBB', len(rows[0]), len(rows), 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', head) + chunk(b'IDAT', zlib.compress(data)) + chunk(b'IEND', b'')
