"""Gutted mode's visibility pass: which bodies can be seen from outside?

The bodies' meshes are drawn into a depth buffer from 26 directions (the faces,
edges and corners of a cube); every body that is nearest in at least one pixel
is visible. Pure Python, no numpy, so it runs in Fusion's own interpreter.

Run as a script (by Petrify, with Fusion's python.exe) it renders the
directions in parallel worker processes:
    python gutted_render.py meshes.bin result.json pixel_cm processes
It writes "<result>.progress" (directions done) as it goes and result.json
({"seen": [body indices]}) at the end. render_inprocess() does the same inside
Fusion, one direction after another.

Mesh file: b'GUT1', uint32 body count, then per body uint32 node count,
uint32 triangle count, float32 xyz per node (cm, root space), uint32 x3 per triangle.
"""
import array
import json
import math
import os
import struct
import sys
import time

DIRECTIONS = [(i, j, k) for i in (-1, 0, 1) for j in (-1, 0, 1) for k in (-1, 0, 1)
              if (i, j, k) != (0, 0, 0)]
MAX_PIXELS = 2000         # never more than this many pixels along a side

_DATA = None


class MeshWriter:
    """Streams body meshes to the mesh file, so they never sit in memory together."""

    def __init__(self, path, count):
        self.f = open(path, 'wb')
        self.f.write(b'GUT1' + struct.pack('<I', count))

    def add(self, coords=(), indices=()):
        c = array.array('f', coords)
        ix = array.array('I', indices)
        self.f.write(struct.pack('<II', len(c) // 3, len(ix) // 3))
        c.tofile(self.f)
        ix.tofile(self.f)

    def close(self):
        self.f.close()


def load(path):
    bodies = []
    with open(path, 'rb') as f:
        if f.read(4) != b'GUT1':
            raise ValueError('not a Gutted mesh file')
        n = struct.unpack('<I', f.read(4))[0]
        for _ in range(n):
            nn, nt = struct.unpack('<II', f.read(8))
            c = array.array('f')
            ix = array.array('I')
            if nn:
                c.fromfile(f, nn * 3)
            if nt:
                ix.fromfile(f, nt * 3)
            bodies.append((c, ix))
    return bodies


def _basis(d):
    L = math.sqrt(sum(x * x for x in d))
    d = [x / L for x in d]
    a = [1, 0, 0] if abs(d[0]) < 0.9 else [0, 1, 0]
    u = [d[1] * a[2] - d[2] * a[1], d[2] * a[0] - d[0] * a[2], d[0] * a[1] - d[1] * a[0]]
    L = math.sqrt(sum(x * x for x in u))
    u = [x / L for x in u]
    v = [d[1] * u[2] - d[2] * u[1], d[2] * u[0] - d[0] * u[2], d[0] * u[1] - d[1] * u[0]]
    return d, u, v


def render(bodies, direction, pix, tick=None):
    """Indices of the bodies seen looking along direction, at pix cm per pixel."""
    d, u, v = _basis(direction)
    ux, uy, uz = u
    vx, vy, vz = v
    dx, dy, dz = d
    umin = vmin = math.inf
    umax = vmax = -math.inf
    for c, _ix in bodies:
        for k in range(0, len(c), 3):
            x, y, z = c[k], c[k + 1], c[k + 2]
            pu = x * ux + y * uy + z * uz
            pv = x * vx + y * vy + z * vz
            if pu < umin: umin = pu
            if pu > umax: umax = pu
            if pv < vmin: vmin = pv
            if pv > vmax: vmax = pv
    if umin == math.inf:
        return []
    pix = max(pix, (umax - umin) / MAX_PIXELS, (vmax - vmin) / MAX_PIXELS)
    inv = 1.0 / pix
    W = int((umax - umin) * inv) + 2
    H = int((vmax - vmin) * inv) + 2
    depth = [math.inf] * (W * H)
    ids = [-1] * (W * H)
    floor = math.floor
    ceil = math.ceil
    for bid, (c, ix) in enumerate(bodies):
        if tick and bid % 200 == 0:
            tick()
        if not ix:
            continue
        # project the nodes once
        A = []; B = []; Z = []
        for k in range(0, len(c), 3):
            x, y, z = c[k], c[k + 1], c[k + 2]
            A.append((x * ux + y * uy + z * uz - umin) * inv)
            B.append((x * vx + y * vy + z * vz - vmin) * inv)
            Z.append(x * dx + y * dy + z * dz)
        for t in range(0, len(ix), 3):
            n0, n1, n2 = ix[t], ix[t + 1], ix[t + 2]
            a0, a1, a2 = A[n0], A[n1], A[n2]
            # pixel centres sit at (i + 0.5, j + 0.5)
            i0 = ceil(min(a0, a1, a2) - 0.5)
            i1 = floor(max(a0, a1, a2) - 0.5)
            if i1 < i0:
                continue
            b0, b1, b2 = B[n0], B[n1], B[n2]
            j0 = ceil(min(b0, b1, b2) - 0.5)
            j1 = floor(max(b0, b1, b2) - 0.5)
            if j1 < j0:
                continue
            area = (a1 - a0) * (b2 - b0) - (a2 - a0) * (b1 - b0)
            if area == 0:
                continue
            ia = 1.0 / area
            z0, z1, z2 = Z[n0], Z[n1], Z[n2]
            for j in range(j0, j1 + 1):
                py = j + 0.5
                row = j * W
                for i in range(i0, i1 + 1):
                    px = i + 0.5
                    w0 = ((a1 - px) * (b2 - py) - (a2 - px) * (b1 - py)) * ia
                    if w0 < -1e-9:
                        continue
                    w1 = ((a2 - px) * (b0 - py) - (a0 - px) * (b2 - py)) * ia
                    w2 = 1.0 - w0 - w1
                    if w1 < -1e-9 or w2 < -1e-9:
                        continue
                    zz = w0 * z0 + w1 * z1 + w2 * z2
                    p = row + i
                    if zz < depth[p]:
                        depth[p] = zz
                        ids[p] = bid
    return sorted(set(ids) - {-1})


def render_inprocess(bodies, pix, tick=None, done=None):
    """All directions here, one after another. done(n) after each; returns the seen set."""
    seen = set()
    for n, direction in enumerate(DIRECTIONS):
        seen.update(render(bodies, direction, pix, tick))
        if done:
            done(n + 1)
    return seen


def _init(path):
    global _DATA
    _DATA = load(path)


def _work(args):
    direction, pix = args
    return render(_DATA, direction, pix)


def main():
    from multiprocessing import Pool
    src, out, pix, procs = sys.argv[1], sys.argv[2], float(sys.argv[3]), int(sys.argv[4])
    progress = out + '.progress'
    seen = set()
    done = 0
    start = time.time()
    with Pool(max(1, procs), initializer=_init, initargs=(src,)) as pool:
        for vis in pool.imap_unordered(_work, [(d, pix) for d in DIRECTIONS]):
            seen.update(vis)
            done += 1
            with open(progress, 'w') as f:
                f.write(str(done))
    tmp = out + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'seen': sorted(seen), 'seconds': round(time.time() - start, 1)}, f)
    os.replace(tmp, out)


if __name__ == '__main__':
    main()
