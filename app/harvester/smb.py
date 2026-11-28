"""Native reader for Oddworld: Stranger's Wrath (PC / HD) .smb bundles.

No outside tool opens these, so the Harvester reads them itself. What comes out:

  textures   -> .dds (DXT1 / DXT3 / DXT5 / 32-bit), mipmaps kept - Blender opens them as-is
  geometry   -> .obj + .mtl per .geo, UVs and the diffuse texture wired up
  animation  -> raw .gr2 (Granny 3D; Blender needs a Granny importer for these)
  fonts      -> the original .abc plus a BMFont .fnt + .png pair
  UI / other -> raw files under _raw/ so nothing is silently dropped

Format notes (worked out from the game files; the Blender 2.49 importer in
zocker-160/SMBtool was the starting map, no code is taken from it):

  bundle    'm\\K:' magic, a 9-int header A, A[6] node headers, then two data
            regions: region 1 at A[0] (A[2] bytes) and region 2 straight after
            it (A[3] bytes). Each node owns the slice of each region from its
            own offset up to the next node's.
  node      7 ints (type, hash, ?, region-1 offset, region-2 offset, header
            size, ?), 3 ints, length-prefixed name, then type-specific header.
            Types: 0 geometry, 1 texture, 6 animation, 11 swf, 20 skeleton.
  texture   format 12 DXT1, 14 DXT3, 15 DXT5, 18 A8R8G8B8, 31 L8, 32 A8L8 (fonts,
            flares - widened to 32-bit on export so any DDS reader opens it);
            width, height, mip count follow the format id.
  geometry  one 82-byte record per mesh (+8 when it carries an NV2A push
            buffer). Vertices sit in the node's region-1 slice; indices are
            either a push buffer there or a plain list in region 2. Primitive
            type uses NV2A numbering: 5 triangles, 6 triangle strip.
            Packed vertex positions are int16 scaled into the model's
            bounding box.

Stdlib only, like the rest of the app.
"""
from __future__ import annotations

import os
import re
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

MAGIC = b"m\\K:"

NODE_GEO = 0
NODE_TEX = 1
NODE_ANIM = 6
NODE_SWF = 11
NODE_FONT = 13              # XDK bitmap font (.abc glyph table + a texture atlas)
NODE_SOUNDBANK = 18         # XACT sound bank ('SDBK')
NODE_WAVEBANK = 19          # XACT wave bank ('WBND')
NODE_SKEL = 20

MAT_MARK = 737893           # every material block starts with this int

# vertex format id -> (stride, position offset, position is float, uv offset or None)
VERTEX_FORMATS: dict[int, tuple[int, int, bool, int | None]] = {
    0:   (12, 0, True, None),
    89:  (20, 8, True, 4),
    91:  (20, 8, True, 0),
    104: (24, 12, True, 0),
    108: (20, 8, True, 4),
    112: (10, 4, False, 0),
    114: (14, 8, False, 4),
    116: (14, 8, False, 0),
    119: (18, 12, False, 4),
    120: (18, 12, False, 0),
    121: (14, 8, False, 0),
    122: (18, 12, False, 4),
}
UV_SCALE = 1.0 / 2048.0

NV_BEGIN_END = 0x17FC
NV_ARRAY_ELEMENT16 = 0x1800
NV_ARRAY_ELEMENT32 = 0x1808
NV_TRIANGLES = 5
NV_TRIANGLE_STRIP = 6

_TEX_EXT = re.compile(r"\.(bmp|tga|dds|png|jpg)$", re.I)
_NOT_DIFFUSE = re.compile(r"cube|refl|normal|_nrm|_nm\b|bump|spec|gloss|lightmap|_lm\b|env", re.I)


def is_smb(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == MAGIC
    except OSError:
        return False


# --------------------------------------------------------------------------
# Bundle
# --------------------------------------------------------------------------

@dataclass
class Node:
    kind: int
    name: str
    header: bytes
    r1: memoryview
    r2: memoryview
    r2_base: int            # this node's offset inside region 2


@dataclass
class Bundle:
    path: Path
    nodes: list[Node]
    region2: memoryview


def read_bundle(path: Path) -> Bundle:
    data = Path(path).read_bytes()
    if data[:4] != MAGIC:
        raise ValueError(f"{path.name} is not a Stranger's Wrath bundle")
    mv = memoryview(data)
    p = 8
    (name_len,) = struct.unpack_from("<i", data, p)
    p += 4 + name_len
    A = struct.unpack_from("<9i", data, p)
    p += 36
    r1_at, r1_len, r2_len, count = A[0], A[2], A[3], A[6]
    if not (0 <= count < 100000 and 0 < r1_at <= len(data)):
        raise ValueError(f"{path.name}: implausible bundle header {A}")
    raw = []
    for _ in range(count):
        start = p
        B = struct.unpack_from("<7i", data, p)
        end = p + 28 + B[5]
        if end > r1_at or B[5] < 0:
            raise ValueError(f"{path.name}: node header runs past the data")
        raw.append((B, data[start:end]))
        p = end
    region1 = mv[r1_at:r1_at + r1_len]
    region2 = mv[r1_at + r1_len:r1_at + r1_len + r2_len]
    nodes: list[Node] = []
    for k, (B, hdr) in enumerate(raw):
        name = ""
        if len(hdr) >= 44:          # a few bookkeeping nodes have no name at all
            (nlen,) = struct.unpack_from("<i", hdr, 40)
            if 0 <= nlen <= len(hdr) - 44:
                name = hdr[44:44 + nlen].split(b"\0", 1)[0].decode("latin-1")
        o1, o2 = B[3], B[4]
        e1 = next((b[3] for b, _ in raw[k + 1:] if b[3] > o1), r1_len)
        e2 = next((b[4] for b, _ in raw[k + 1:] if b[4] > o2), r2_len)
        nodes.append(Node(
            kind=B[1], name=name, header=hdr,
            r1=region1[o1:e1] if e1 > o1 else memoryview(b""),
            r2=region2[o2:e2] if e2 > o2 else memoryview(b""),
            r2_base=o2,
        ))
    return Bundle(Path(path), nodes, region2)


def internal_path(name: str, out_root: Path, new_ext: str | None = None) -> Path:
    """'\\data\\textures\\a.bmp' -> out_root/data/textures/a.<new_ext>"""
    parts = [re.sub(r'[<>:"|?*\x00-\x1f\x7f-\xff]', "_", s).strip(" .")[:120]
             for s in re.split(r"[\\/]+", name)]
    parts = [s for s in parts if s not in ("", ".", "..")]
    if not parts:
        parts = ["unnamed"]
    target = out_root.joinpath(*parts)
    if new_ext is not None:
        target = target.with_suffix(new_ext)
    return target


# --------------------------------------------------------------------------
# Textures
# --------------------------------------------------------------------------

@dataclass
class TexInfo:
    fmt: int
    width: int
    height: int
    mips: int


def texture_info(node: Node) -> TexInfo:
    h = node.header
    (nlen,) = struct.unpack_from("<i", h, 40)
    info = struct.unpack_from("<9i", h, 44 + nlen + 17)
    return TexInfo(info[1], info[2], info[3], max(1, info[4]))


def _dds_header(t: TexInfo) -> bytes:
    DDSD = 0x1 | 0x2 | 0x4 | 0x1000 | 0x20000      # caps|height|width|pixelformat|mipmapcount
    caps = 0x1000 | (0x400008 if t.mips > 1 else 0)
    if t.fmt in (12, 14, 15):
        fourcc = {12: b"DXT1", 14: b"DXT3", 15: b"DXT5"}[t.fmt]
        block = 8 if t.fmt == 12 else 16
        linear = max(1, (t.width + 3) // 4) * max(1, (t.height + 3) // 4) * block
        pf = struct.pack("<II4sIIIII", 32, 0x4, fourcc, 0, 0, 0, 0, 0)
        flags = DDSD | 0x80000
    else:
        linear = t.width * t.height * 4
        pf = struct.pack("<II4sIIIII", 32, 0x41, b"\0\0\0\0", 32,
                         0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
        flags = DDSD | 0x80000
    return (b"DDS " + struct.pack("<7I", 124, flags, t.height, t.width, linear, 0, t.mips)
            + b"\0" * 44 + pf + struct.pack("<5I", caps, 0, 0, 0, 0))


def _mip_bytes(t: TexInfo) -> int:
    total, w, h = 0, t.width, t.height
    for _ in range(t.mips):
        if t.fmt == 12:
            total += max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * 8
        elif t.fmt in (14, 15):
            total += max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * 16
        elif t.fmt == 32:
            total += w * h * 2
        elif t.fmt == 31:
            total += w * h
        else:
            total += w * h * 4
        w, h = max(1, w // 2), max(1, h // 2)
    return total


def _a8l8_to_bgra(src: bytes) -> bytes:
    lum, alpha = src[0::2], src[1::2]
    out = bytearray(len(lum) * 4)
    out[0::4] = lum
    out[1::4] = lum
    out[2::4] = lum
    out[3::4] = alpha
    return bytes(out)


def _l8_to_bgra(src: bytes) -> bytes:
    out = bytearray(b"\xff") * (len(src) * 4)
    out[0::4] = src
    out[1::4] = src
    out[2::4] = src
    return bytes(out)


SUPPORTED_TEXTURES = (12, 14, 15, 18, 31, 32)


def texture_target(name: str, out_root: Path) -> Path:
    """Where a texture lands. 'x.bmp' and 'x.tga' both exist in this game and are
    different images, so only .bmp drops its extension: x.dds and x_tga.dds."""
    target = internal_path(name, out_root)
    ext = target.suffix.lower()
    if ext and ext != ".bmp":
        return target.with_name(f"{target.stem}_{ext[1:]}.dds")
    return target.with_suffix(".dds")


def export_texture(node: Node, target: Path) -> bool:
    t = texture_info(node)
    if t.fmt not in SUPPORTED_TEXTURES or not (0 < t.width <= 8192 and 0 < t.height <= 8192):
        return False
    blob = node.r1 if len(node.r1) else node.r2
    need = _mip_bytes(t)
    if len(blob) < need:
        # keep what is there: drop mips until it fits
        while t.mips > 1 and len(blob) < _mip_bytes(t):
            t.mips -= 1
        need = _mip_bytes(t)
        if len(blob) < need:
            return False
    pixels = bytes(blob[:need])
    if t.fmt in (31, 32):
        pixels = _a8l8_to_bgra(pixels) if t.fmt == 32 else _l8_to_bgra(pixels)
        t = TexInfo(18, t.width, t.height, t.mips)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(_dds_header(t))
        fh.write(pixels)
    return True


# --------------------------------------------------------------------------
# Decoding to pixels (only where a PNG is worth the time: fonts)
# --------------------------------------------------------------------------

def _565(c: int) -> tuple[int, int, int]:
    return ((c >> 11) * 255 // 31, ((c >> 5) & 63) * 255 // 63, (c & 31) * 255 // 31)


def decode_rgba(t: TexInfo, blob: bytes) -> bytes:
    """Top mip level as RGBA8. Pure Python, so fine for one atlas, slow for thousands."""
    w, h = t.width, t.height
    if t.fmt == 18:
        src = blob[:w * h * 4]
        out = bytearray(src)
        out[0::4], out[2::4] = src[2::4], src[0::4]
        return bytes(out)
    if t.fmt == 32:
        return _a8l8_to_bgra(blob[:w * h * 2])
    if t.fmt == 31:
        return _l8_to_bgra(blob[:w * h])
    out = bytearray(w * h * 4)
    block = 8 if t.fmt == 12 else 16
    p = 0
    for by in range(0, h, 4):
        for bx in range(0, w, 4):
            alpha = None
            if t.fmt == 14:
                bits = int.from_bytes(blob[p:p + 8], "little")
                alpha = [((bits >> (4 * i)) & 15) * 17 for i in range(16)]
            elif t.fmt == 15:
                a0, a1 = blob[p], blob[p + 1]
                if a0 > a1:
                    pal = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                else:
                    pal = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
                bits = int.from_bytes(blob[p + 2:p + 8], "little")
                alpha = [pal[(bits >> (3 * i)) & 7] for i in range(16)]
            q = p + (0 if t.fmt == 12 else 8)
            c0, c1, idx = struct.unpack_from("<HHI", blob, q)
            r0, g0, b0 = _565(c0)
            r1, g1, b1 = _565(c1)
            if c0 > c1 or t.fmt != 12:
                cols = [(r0, g0, b0, 255), (r1, g1, b1, 255),
                        ((2 * r0 + r1) // 3, (2 * g0 + g1) // 3, (2 * b0 + b1) // 3, 255),
                        ((r0 + 2 * r1) // 3, (g0 + 2 * g1) // 3, (b0 + 2 * b1) // 3, 255)]
            else:
                cols = [(r0, g0, b0, 255), (r1, g1, b1, 255),
                        ((r0 + r1) // 2, (g0 + g1) // 2, (b0 + b1) // 2, 255), (0, 0, 0, 0)]
            for i in range(16):
                x, y = bx + (i & 3), by + (i >> 2)
                if x < w and y < h:
                    r, g, b, a = cols[(idx >> (2 * i)) & 3]
                    o = (y * w + x) * 4
                    out[o:o + 4] = bytes((r, g, b, alpha[i] if alpha else a))
            p += block
    return bytes(out)


def write_png(path: Path, w: int, h: int, rgba: bytes) -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))
    rows = b"".join(b"\0" + rgba[y * w * 4:(y + 1) * w * 4] for y in range(h))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n"
                     + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


# --------------------------------------------------------------------------
# Fonts
# --------------------------------------------------------------------------

def export_font(node: Node, bundle: "Bundle", out_root: Path) -> bool:
    """XDK bitmap font: keep the original .abc, and write the same font as a
    BMFont .fnt + .png pair, which is what font tools and engines actually read.

    .abc layout: version, 4 floats (height, top pad, bottom pad, line advance),
    WORD max code, WORD[max+1] code -> glyph index, DWORD glyph count, then per
    glyph 4 float UVs and int16 offset, width, advance (+2 pad).
    """
    blob = bytes(node.r2 if len(node.r2) else node.r1)
    target = internal_path(node.name or "font.abc", out_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(blob)

    _version, height, _top, _bottom, advance = struct.unpack_from("<I4f", blob, 0)
    (max_code,) = struct.unpack_from("<H", blob, 20)
    table = struct.unpack_from(f"<{max_code + 1}H", blob, 22)
    p = 22 + 2 * (max_code + 1)
    (count,) = struct.unpack_from("<I", blob, p)
    p += 4
    if not 0 < count < 65536 or p + 24 * count > len(blob):
        return True                 # the raw .abc is still out

    # the atlas is named in the node header and packed in the same bundle
    names = [m.group(0).decode("latin-1").lower()
             for m in re.finditer(rb"\\data\\[\x20-\x7e]+?\.(?:tga|bmp)", node.header, re.I)]
    atlas = next((n for n in bundle.nodes if n.kind == NODE_TEX and n.name.lower() in names), None)
    if atlas is None:
        return True
    t = texture_info(atlas)
    if t.fmt not in SUPPORTED_TEXTURES:
        return True
    pixels = bytes(atlas.r1 if len(atlas.r1) else atlas.r2)
    png = target.with_suffix(".png")
    write_png(png, t.width, t.height, decode_rgba(t, pixels))

    line = int(round(advance or height))
    out = [f'info face="{target.stem}" size={int(round(height))} bold=0 italic=0 charset="" '
           f'unicode=1 stretchH=100 smooth=1 aa=1 padding=0,0,0,0 spacing=0,0',
           f"common lineHeight={line} base={int(round(height))} scaleW={t.width} "
           f"scaleH={t.height} pages=1 packed=0",
           f'page id=0 file="{png.name}"']
    chars = []
    for code, glyph in enumerate(table):
        if glyph >= count or (glyph == 0 and code != 0):
            continue
        u1, v1, u2, v2, off, _width, adv = struct.unpack_from("<4f3h", blob, p + 24 * glyph)
        x, y = int(round(u1 * t.width)), int(round(v1 * t.height))
        w, h = int(round((u2 - u1) * t.width)), int(round((v2 - v1) * t.height))
        chars.append(f"char id={code} x={x} y={y} width={w} height={h} xoffset={off} "
                     f"yoffset=0 xadvance={off + adv} page=0 chnl=15")
    out.append(f"chars count={len(chars)}")
    target.with_suffix(".fnt").write_text("\n".join(out + chars) + "\n", "utf-8")
    return True


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------

@dataclass
class Mesh:
    fmt: int
    positions: list[tuple[float, float, float]] = field(default_factory=list)
    uvs: list[tuple[float, float]] = field(default_factory=list)
    faces: list[tuple[int, int, int]] = field(default_factory=list)
    texture: str | None = None


def _strings(blob: bytes) -> list[str]:
    """Length-prefixed texture paths inside a material block, in order."""
    found = []
    for m in re.finditer(rb"\\data\\[\x20-\x7e]+?\.(?:bmp|tga|dds)", blob, re.I):
        found.append(m.group(0).decode("latin-1"))
    return found


def _pick_diffuse(paths: list[str]) -> str | None:
    for p in paths:
        if not _NOT_DIFFUSE.search(p.rsplit("\\", 1)[-1]):
            return p
    return paths[0] if paths else None


def _mesh_records(h: bytes, start: int, r1_len: int) -> list[tuple[int, tuple, tuple | None]]:
    """Find the 82-byte mesh records by their fixed fields rather than by
    walking the material blocks, whose layout varies by shader type."""
    recs = []
    k = start
    end = len(h) - 40
    while k <= end:
        b = struct.unpack_from("<10i", h, k)
        if (b[1] in (NV_TRIANGLES, NV_TRIANGLE_STRIP) and b[2] == 0 and b[4] == 0
                and 0 < b[3] == b[6] < 65536 and b[5] in VERTEX_FORMATS
                and 0 <= b[7] < r1_len and k >= start + 42):
            c = None
            nxt = k + 40
            if b[8] == 0:
                if nxt + 8 > len(h):
                    k += 1
                    continue
                c = struct.unpack_from("<2i", h, nxt)
                nxt += 8
            recs.append((k - 42, b, c))
            k = nxt
            continue
        k += 1
    return recs


def _pushbuffer(r1: memoryview, at: int, size: int) -> list[tuple[int, list[int]]]:
    """Decode an NV2A push buffer into (primitive, indices) runs."""
    runs: list[tuple[int, list[int]]] = []
    prim, cur = 0, []
    p, end = at, min(len(r1), at + max(size, 0) if size > 0 else len(r1))
    while p + 4 <= end:
        (dw,) = struct.unpack_from("<I", r1, p)
        p += 4
        if dw == 0:
            break
        method, count = dw & 0x1FFC, (dw >> 18) & 0x7FF
        if p + 4 * count > len(r1):
            break
        if method == NV_BEGIN_END and count >= 1:
            (val,) = struct.unpack_from("<I", r1, p)
            if val == 0:
                if cur:
                    runs.append((prim, cur))
                cur = []
            else:
                prim, cur = val, []
        elif method == NV_ARRAY_ELEMENT16:
            for v in struct.unpack_from(f"<{count * 2}H", r1, p):
                cur.append(v)
        elif method == NV_ARRAY_ELEMENT32:
            for v in struct.unpack_from(f"<{count}I", r1, p):
                cur.append(v & 0xFFFF)
        p += 4 * count
    if cur:
        runs.append((prim, cur))
    return runs


def _triangles(prim: int, idx: list[int], vcount: int) -> list[tuple[int, int, int]]:
    tris = []
    if prim == NV_TRIANGLES:
        for i in range(0, len(idx) - 2, 3):
            a, b, c = idx[i], idx[i + 1], idx[i + 2]
            if a != b and b != c and a != c and max(a, b, c) < vcount:
                tris.append((a, b, c))
    else:                                   # strip
        for i in range(len(idx) - 2):
            a, b, c = idx[i], idx[i + 1], idx[i + 2]
            if a == b or b == c or a == c or max(a, b, c) >= vcount:
                continue
            tris.append((a, b, c) if i % 2 == 0 else (b, a, c))
    return tris


def parse_geometry(node: Node, region2: memoryview) -> tuple[list[Mesh], tuple[float, ...]]:
    h = node.header
    p = 40
    (nlen,) = struct.unpack_from("<i", h, p)
    p += 4 + nlen
    p += 8
    (k,) = struct.unpack_from("<i", h, p)
    if not 0 <= k < 4096:
        raise ValueError("bad geometry header")
    p += 4 + 8 * k + 12 + 4
    bbox = struct.unpack_from("<6f", h, p)
    p += 24 + 12

    recs = _mesh_records(h, p, len(node.r1))
    if not recs:
        return [], bbox

    # material blocks sit between here and the first mesh record
    mat_area = h[p:recs[0][0]]
    marks = [m.start() for m in re.finditer(re.escape(struct.pack("<i", MAT_MARK)), mat_area)]
    blocks = [mat_area[s:e] for s, e in zip(marks, marks[1:] + [len(mat_area)])]
    diffuse = [_pick_diffuse(_strings(b)) for b in blocks]

    lo = [min(bbox[0], bbox[3]), min(bbox[1], bbox[4]), min(bbox[2], bbox[5])]
    hi = [max(bbox[0], bbox[3]), max(bbox[1], bbox[4]), max(bbox[2], bbox[5])]
    centre = [(lo[i] + hi[i]) / 2 for i in range(3)]
    half = [(hi[i] - lo[i]) / 2 for i in range(3)]

    r1 = node.r1
    meshes: list[Mesh] = []
    for i, (_, b, c) in enumerate(recs):
        stride, poff, is_float, uvoff = VERTEX_FORMATS[b[5]]
        vcount, vat = b[3], b[7]
        if vat + vcount * stride > len(r1):
            continue
        mesh = Mesh(b[5], texture=diffuse[i] if i < len(diffuse) else None)
        for v in range(vcount):
            base = vat + v * stride
            if is_float:
                mesh.positions.append(struct.unpack_from("<3f", r1, base + poff))
            else:
                q = struct.unpack_from("<3h", r1, base + poff)
                mesh.positions.append(tuple(centre[j] + q[j] / 32767.0 * half[j] for j in range(3)))
            if uvoff is not None:
                u, w = struct.unpack_from("<2h", r1, base + uvoff)
                mesh.uvs.append((u * UV_SCALE, 1.0 - w * UV_SCALE))
        if c is not None:
            runs = _pushbuffer(r1, b[9], c[0])
        else:
            at = node.r2_base + b[9]
            if at + 2 * b[8] > len(region2):
                continue
            runs = [(b[1], list(struct.unpack_from(f"<{b[8]}H", region2, at)))]
        for prim, idx in runs:
            mesh.faces.extend(_triangles(prim, idx, vcount))
        if mesh.faces:
            meshes.append(mesh)
    return meshes, bbox


def _rel(target: Path, frm: Path) -> str:
    try:
        return os.path.relpath(target, frm).replace("\\", "/")
    except ValueError:                       # different drive on Windows
        return str(target).replace("\\", "/")


def write_obj(meshes: list[Mesh], obj_path: Path, tex_root: Path) -> None:
    obj_path.parent.mkdir(parents=True, exist_ok=True)
    mtl_path = obj_path.with_suffix(".mtl")
    stem = obj_path.stem
    mats: dict[str, str | None] = {}
    lines = [f"# {stem} - exported by Game Asset Harvester from Oddworld: Stranger's Wrath",
             f"mtllib {mtl_path.name}"]
    vbase = 1
    tbase = 1
    for i, m in enumerate(meshes):
        mat = f"{stem}_{i:02d}"
        mats[mat] = m.texture
        lines.append(f"o {stem}_{i:02d}")
        lines.extend(f"v {x:.6f} {y:.6f} {z:.6f}" for x, y, z in m.positions)
        has_uv = len(m.uvs) == len(m.positions)
        if has_uv:
            lines.extend(f"vt {u:.6f} {v:.6f}" for u, v in m.uvs)
        lines.append(f"usemtl {mat}")
        for a, b, c in m.faces:
            if has_uv:
                lines.append(f"f {a + vbase}/{a + tbase} {b + vbase}/{b + tbase} {c + vbase}/{c + tbase}")
            else:
                lines.append(f"f {a + vbase} {b + vbase} {c + vbase}")
        vbase += len(m.positions)
        if has_uv:
            tbase += len(m.uvs)
    obj_path.write_text("\n".join(lines) + "\n", "utf-8")

    mtl = []
    for mat, tex in mats.items():
        mtl += [f"newmtl {mat}", "Kd 1.0 1.0 1.0", "Ka 0 0 0", "Ks 0 0 0", "d 1.0", "illum 1"]
        if tex:
            dds = texture_target(tex, tex_root)
            mtl.append(f"map_Kd {_rel(dds, obj_path.parent)}")
        mtl.append("")
    mtl_path.write_text("\n".join(mtl), "utf-8")


# --------------------------------------------------------------------------
# Whole-bundle export
# --------------------------------------------------------------------------

def export_bundle(path: Path, out_root: Path, seen: set[str] | None = None,
                  log: Callable[[str], None] = print) -> dict[str, int]:
    """Export everything in one .smb. `seen` de-duplicates assets shared
    between bundles (the same texture is packed into dozens of them)."""
    seen = seen if seen is not None else set()
    stats = {"textures": 0, "meshes": 0, "animations": 0, "fonts": 0, "raw": 0, "skipped": 0}
    bundle = read_bundle(path)
    for node in bundle.nodes:
        key = f"{node.kind}:{node.name.lower()}"
        if key in seen:
            continue
        seen.add(key)
        try:
            if node.kind == NODE_TEX:
                if export_texture(node, texture_target(node.name, out_root)):
                    stats["textures"] += 1
                else:
                    stats["skipped"] += 1
            elif node.kind == NODE_GEO:
                meshes, _ = parse_geometry(node, bundle.region2)
                if meshes:
                    write_obj(meshes, internal_path(node.name, out_root, ".obj"), out_root)
                    stats["meshes"] += 1
                else:
                    stats["skipped"] += 1
            elif node.kind == NODE_ANIM:
                blob = node.r2 if len(node.r2) else node.r1
                if len(blob):
                    target = internal_path(node.name, out_root)
                    if not target.suffix:
                        target = target.with_suffix(".gr2")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(bytes(blob))
                    stats["animations"] += 1
            elif node.kind == NODE_FONT:
                if export_font(node, bundle, out_root):
                    stats["fonts"] += 1
            elif node.kind == NODE_SKEL:
                continue            # bone list for a mesh; nothing standalone to give Blender
            else:
                blob = node.r1 if len(node.r1) else node.r2
                if len(blob):
                    target = internal_path(node.name or path.stem,
                                           out_root / "_raw" / f"type{node.kind:02d}")
                    if node.kind == NODE_WAVEBANK:
                        target = target.with_suffix(".xwb")     # vgmstream opens these
                        blob = node.r2 if len(node.r2) else node.r1
                    elif node.kind == NODE_SOUNDBANK:
                        target = target.with_suffix(".xsb")
                        blob = node.r2 if len(node.r2) else node.r1
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(bytes(blob))
                    stats["raw"] += 1
        except Exception as exc:  # noqa: BLE001 - one bad node must not cost the bundle
            stats["skipped"] += 1
            log(f"    {node.name}: {exc}")
    return stats


def export_folder(paths: list[Path], out_root: Path, log: Callable[[str], None] = print,
                  cancelled: Callable[[], bool] = lambda: False) -> dict[str, int]:
    totals = {"bundles": 0, "textures": 0, "meshes": 0, "animations": 0, "fonts": 0,
              "raw": 0, "skipped": 0, "failed": 0}
    seen: set[str] = set()
    for i, p in enumerate(paths, 1):
        if cancelled():
            log("  cancelled")
            break
        try:
            s = export_bundle(p, out_root, seen, log)
            totals["bundles"] += 1
            for k, v in s.items():
                totals[k] += v
        except Exception as exc:  # noqa: BLE001
            totals["failed"] += 1
            log(f"  {p.name}: {exc}")
        if i % 50 == 0 or i == len(paths):
            log(f"  {i}/{len(paths)} bundles - {totals['textures']} textures, "
                f"{totals['meshes']} meshes so far")
    return totals
