"""
WIP (WillPlus Image Pack) 解包/封包工具，仅依赖 Python 标准库。

用法示例：
    python wip_tool.py info a_ev014c.wip
    python wip_tool.py unpack a_ev014c.wip -o out/{index:02d}.png --meta out/meta.json
    python wip_tool.py pack out/00.png -o rebuilt.wip --depth 24
    python wip_tool.py pack a.png b.png -o scene.wip --positions 0,0 120,40 --mask a_alpha.png b_alpha.png
    python wip_tool.py pack a.png b.png -o scene.wip --jobs 4      # 多对象并行压缩
    python wip_tool.py pack out/00.png -o fast.wip --level 1   # 快速模式（压缩率低）
    # --level 1..9 控制压缩率/速度权衡，默认 7（甜点：约 6.5s/1.44MB，66.2%）
    # level 9 最高压缩率（约 10s，66.07%）；level 1 最快（约 4s，67.0%）
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import zlib

MAGIC = b"WIPF"
WINDOW_SIZE = 4096
MAX_MATCH = 17          # 低 4 位 + 2 => 2..17
MIN_MATCH = 2           # 长度 2 回看(17bit) 比两个字面量(18bit) 更省
MATCH_CANDIDATES = 32   # 哈希链默认候选数；可在 pack --level 中覆盖
HEADER_SIZE = 8
OBJ_HEADER_SIZE = 24
PALETTE_SIZE = 1024     # 256 * RGBX


# --------------------------------------------------------------------------
# LZSS
# --------------------------------------------------------------------------
def lzss_decompress(data: bytes) -> bytes:
    """解压 WIP 的 LZSS 流。指令为大端，标志字节低位在先。"""
    out = bytearray()
    window = bytearray(WINDOW_SIZE)
    wptr = 1
    p = 0
    n = len(data)
    while p < n:
        flags = data[p]
        p += 1
        for _ in range(8):
            if flags & 1:
                if p >= n:
                    raise ValueError("LZSS: 字面量处意外结束")
                b = data[p]
                p += 1
                out.append(b)
                window[wptr] = b
                wptr = (wptr + 1) % WINDOW_SIZE
            else:
                if p + 1 >= n:
                    raise ValueError("LZSS: 回看指令处意外结束")
                inst = (data[p] << 8) | data[p + 1]
                p += 2
                if inst == 0:               # EOS: index=0, len=2
                    return bytes(out)
                src = (inst >> 4) & 0x0fff
                length = (inst & 0x0f) + 2
                for _ in range(length):
                    b = window[src]
                    out.append(b)
                    window[wptr] = b
                    wptr = (wptr + 1) % WINDOW_SIZE
                    src = (src + 1) % WINDOW_SIZE
            flags >>= 1
    raise ValueError("LZSS: 缺少 EOS 结束标记")


def lzss_compress(data: bytes, candidates: int = MATCH_CANDIDATES) -> bytes:
    """贪心 LZSS 压缩，输出能被 lzss_decompress 精确还原的合法流。

    使用哈希链（整数 3-gram 键 + 前驱数组）替代 dict[bytes, deque]，
    并用二分验证最长匹配；重叠拷贝由窗口距离直接推算，无需 written 字典。
    candidates 是每个 gram 的候选链长度，实测 32 已是甜点：
    约 6.5 秒 / 1.44MB，压缩率 66.2%（原版 65.69%）。
    """
    n = len(data)
    w = bytearray(WINDOW_SIZE * 2)              # 镜像缓冲，切片不会跨窗口边界断裂
    head: dict[int, int] = {}                   # 3-gram 整数键 -> 最近写入的窗口下标
    prev = [WINDOW_SIZE] * WINDOW_SIZE          # 同键前驱链；0 保留给 EOS
    wptr = 1
    pos = 0
    out = bytearray()
    flags = 0
    bit = 0
    body = bytearray()

    def flush() -> None:
        nonlocal flags, bit, body
        out.append(flags)
        out.extend(body)
        flags, bit = 0, 0
        body = bytearray()

    head_get = head.get
    prev_local = prev
    w_local = w
    data_local = data
    mask = WINDOW_SIZE - 1

    while pos < n:
        best_src, best_len = 0, 0
        if pos + 3 <= n:
            key = ((data_local[pos] << 16) | (data_local[pos + 1] << 8)
                   | data_local[pos + 2])
            src = head_get(key, WINDOW_SIZE)
            tried = 0
            while src != WINDOW_SIZE and tried < candidates:
                tried += 1
                nxt = prev_local[src]
                d = (wptr - src) & mask
                # src=0 是 EOS 保留索引，某些游戏解码器见到即终止，绝不能用作回看源
                if src and d and d <= pos:
                    if d >= 3:
                        good = w_local[src:src + 3] == data_local[pos:pos + 3]
                    else:
                        good = (w_local[src:src + d] == data_local[pos:pos + d]
                                and data_local[pos + d:pos + 3]
                                == data_local[pos:pos + 3 - d])
                    if good:
                        limit = MAX_MATCH if n - pos > MAX_MATCH else n - pos
                        lo, hi = 3, limit
                        while lo < hi:
                            mid = (lo + hi + 1) >> 1
                            h = mid if mid < d else d
                            if (w_local[src:src + h] == data_local[pos:pos + h]
                                    and (mid <= d
                                         or data_local[pos + d:pos + d + mid - d]
                                         == data_local[pos:pos + mid - d])):
                                lo = mid
                            else:
                                hi = mid - 1
                        if lo > best_len:
                            best_src, best_len = src, lo
                            if lo == MAX_MATCH:
                                break
                src = nxt

        if best_len >= MIN_MATCH and not (best_src == 0 and best_len == 2):
            inst = (best_src << 4) | (best_len - 2)
            body.append((inst >> 8) & 0xff)
            body.append(inst & 0xff)
            bit += 1
            if bit == 8:
                flush()
            for k in range(best_len):
                b = data_local[pos + k]
                i = wptr
                w_local[i] = b
                w_local[i + WINDOW_SIZE] = b
                s = (i - 2) & mask                      # 该字节补全了起始于 s 的 3-gram
                k2 = ((w_local[s] << 16) | (w_local[s + 1] << 8) | w_local[s + 2])
                prev_local[s] = head_get(k2, WINDOW_SIZE)
                head[k2] = s
                wptr = (i + 1) & mask
            pos += best_len
        else:
            b = data_local[pos]
            i = wptr
            w_local[i] = b
            w_local[i + WINDOW_SIZE] = b
            s = (i - 2) & mask
            k2 = ((w_local[s] << 16) | (w_local[s + 1] << 8) | w_local[s + 2])
            prev_local[s] = head_get(k2, WINDOW_SIZE)
            head[k2] = s
            wptr = (i + 1) & mask
            flags |= 1 << bit
            body.append(b)
            bit += 1
            if bit == 8:
                flush()
            pos += 1

    body.append(0)                              # EOS: 0x0000
    body.append(0)
    bit += 1
    if bit == 8:
        flush()
    if bit:
        out.append(flags)
        out.extend(body)
    return bytes(out)


def lzss_literal(data: bytes) -> bytes:
    """全字面量模式：与 RxAdvHD/WIPEditor 的 Fake_AdvHD_Encode 完全等价。

    每 8 字节前加一个 0xFF 标志字节，末尾补 00 00 00（EOS）。
    不做任何回看压缩，输出约为 raw * 9/8 + 3。用于与真压缩版做兼容性 A/B 对照。
    """
    out = bytearray()
    for i in range(0, len(data), 8):
        out.append(0xff)
        out.extend(data[i:i + 8])
    out.extend(b"\x00\x00\x00")
    return bytes(out)


# --------------------------------------------------------------------------
# WIP 读写
# --------------------------------------------------------------------------
def _read_exact(f, count: int) -> bytes:
    b = f.read(count)
    if len(b) != count:
        raise ValueError(f"文件意外结束：需要 {count} 字节，实际 {len(b)}")
    return b


def wip_info(path: str) -> tuple[int, int, list[dict]]:
    with open(path, "rb") as f:
        head = _read_exact(f, HEADER_SIZE)
        if head[:4] != MAGIC:
            raise ValueError(f"{path}: 不是 WIPF 文件")
        count, depth = struct.unpack("<HH", head[4:])
        objects = []
        for i in range(count):
            w, h, x, y, unk, size = struct.unpack("<IIIIII", _read_exact(f, OBJ_HEADER_SIZE))
            objects.append({"index": i, "width": w, "height": h,
                            "position": (x, y), "unk": unk, "size": size})
    return count, depth, objects


def _decode_object(data: bytes, depth: int, w: int, h: int) -> dict:
    expected = w * h * (depth // 8)
    if len(data) != expected:
        raise ValueError(f"解压后大小不符：期望 {expected}，实际 {len(data)}")
    pixels = w * h
    if depth == 24:
        plane_b = data[:pixels]
        plane_g = data[pixels:pixels * 2]
        plane_r = data[pixels * 2:]
        rgb = bytearray(pixels * 3)
        rgb[0::3] = plane_r
        rgb[1::3] = plane_g
        rgb[2::3] = plane_b
        return {"depth": 24, "rgb": bytes(rgb)}
    if depth == 8:
        return {"depth": 8, "indices": data}
    raise ValueError(f"不支持的位深 {depth}（仅 8 / 24）")


def wip_unpack_raw(path: str) -> dict:
    """读取 WIP，返回头部信息与解码后的对象（不做文件输出）。"""
    count, depth, headers = wip_info(path)
    objects = []
    with open(path, "rb") as f:
        f.seek(HEADER_SIZE + OBJ_HEADER_SIZE * count)
        for hdr in headers:
            palette = None
            if depth == 8:
                palette = [_read_exact(f, PALETTE_SIZE)]
            comp = _read_exact(f, hdr["size"])
            obj = _decode_object(lzss_decompress(comp), depth, hdr["width"], hdr["height"])
            obj.update(hdr)
            if palette is not None:
                p = palette[0]
                obj["palette"] = [tuple(p[i:i + 4]) for i in range(0, PALETTE_SIZE, 4)]
            objects.append(obj)
    return {"count": count, "depth": depth, "objects": objects}


def _index_to_rgb(obj: dict) -> bytes:
    pal = obj["palette"]
    return bytes(v for idx in obj["indices"] for v in pal[idx][:3])


def _luminance(rgb: bytes) -> bytes:
    return bytes((r * 299 + g * 587 + b * 114) // 1000
                 for r, g, b in zip(rgb[0::3], rgb[1::3], rgb[2::3]))


def unpack_wip(path: str, output_pattern: str | None, mask_path: str | None = None,
               meta_path: str | None = None) -> dict:
    """解包：WIP -> PNG（可附加掩码 alpha）并可选导出 JSON 元数据。"""
    image = wip_unpack_raw(path)
    mask_alpha = None
    if mask_path:
        mask = wip_unpack_raw(mask_path)
        if len(mask["objects"]) != len(image["objects"]):
            raise ValueError("掩码与主图对象数不同")
        mask_alpha = []
        for m in mask["objects"]:
            rgb = m["rgb"] if m["depth"] == 24 else _index_to_rgb(m)
            mask_alpha.append(_luminance(rgb))

    base, _ = os.path.splitext(path)
    if output_pattern is None:
        output_pattern = os.path.join(os.path.dirname(base) or ".",
                                      os.path.basename(base) + "_{index:02d}.png")
    meta = []
    for i, obj in enumerate(image["objects"]):
        meta.append({"index": i, "width": obj["width"], "height": obj["height"],
                     "position": list(obj["position"]), "unk": obj["unk"],
                     "compressed_size": obj["size"], "depth": image["depth"]})
        fields = {"index": i, "offset": f"{obj['position'][0]}x{obj['position'][1]}"}
        out_path = output_pattern.format(**fields)
        rgb = obj["rgb"] if image["depth"] == 24 else _index_to_rgb(obj)
        alpha = mask_alpha[i] if mask_alpha else None
        if alpha is not None:
            pixels = obj["width"] * obj["height"]
            rgba = bytearray(pixels * 4)
            rgba[0::4] = rgb[0::3]
            rgba[1::4] = rgb[1::3]
            rgba[2::4] = rgb[2::3]
            rgba[3::4] = alpha
            png_write(out_path, obj["width"], obj["height"], rgba=bytes(rgba))
        elif image["depth"] == 8:
            palette = obj["palette"]
            plte = bytes(v for c in palette for v in c[:3])
            trns = bytes(c[3] for c in palette) if any(c[3] != 255 for c in palette) else None
            png_write(out_path, obj["width"], obj["height"],
                      indices=obj["indices"], palette=plte, trns=trns)
        else:
            png_write(out_path, obj["width"], obj["height"], rgb=rgb)
        print(f"写出 {out_path}  ({obj['width']}x{obj['height']}, pos={obj['position']})")

    if meta_path:
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"source": path, "depth": image["depth"], "objects": meta},
                      f, ensure_ascii=False, indent=2)
        print(f"写出元数据 {meta_path}")
    return image


def pack_wip(inputs: list[str], output: str, depth: int = 24,
             positions: list[tuple[int, int]] | None = None, unk: int = 0,
             masks: list[str] | None = None,
             candidates: int = MATCH_CANDIDATES, jobs: int = 1,
             literal: bool = False) -> None:
    """封包：PNG -> WIP。masks 会额外生成同名 .msk 文件。"""
    if depth not in (8, 24):
        raise ValueError("depth 只能是 8 或 24")
    if positions is None:
        positions = [(0, 0)] * len(inputs)
    if len(positions) != len(inputs):
        raise ValueError("--positions 数量必须与图片数量一致")
    if masks and len(masks) != len(inputs):
        raise ValueError("--mask 数量必须与图片数量一致")

    objects = []
    mask_objects = []
    for i, path in enumerate(inputs):
        img = png_read(path)
        x, y = positions[i]
        if depth == 24:
            rgb = img["rgb"]
            pixels = img["width"] * img["height"]
            plane_data = (bytes(rgb[2::3]) + bytes(rgb[1::3]) + bytes(rgb[0::3]))
            assert len(plane_data) == pixels * 3
            objects.append({"width": img["width"], "height": img["height"],
                            "position": (x, y), "unk": unk, "plane": plane_data,
                            "palette": None})
        else:
            colors = img.get("indices")
            palette = img.get("palette")
            if colors is None:
                unique = []
                lookup = {}
                for j in range(0, len(img["rgb"]), 3):
                    c = tuple(img["rgb"][j:j + 3])
                    if c not in lookup:
                        lookup[c] = len(unique)
                        unique.append(c)
                if len(unique) > 256:
                    raise ValueError(f"{path}: 颜色数 {len(unique)} 超过 256，请用 --depth 24")
                palette = bytes(v for c in unique for v in c)
            # PNG PLTE 是 768 字节 RGB；WIP 用 RGBX，第 4 字节补 255（不透明）
            palette = palette.ljust(768, b"\x00")[:768]
            rgbx = bytearray()
            for i in range(256):
                rgbx.extend((palette[i * 3], palette[i * 3 + 1], palette[i * 3 + 2], 255))
            palette = bytes(rgbx)
            objects.append({"width": img["width"], "height": img["height"],
                            "position": (x, y), "unk": unk, "plane": colors,
                            "palette": palette})

        if masks:
            mimg = png_read(masks[i])
            if (mimg["width"], mimg["height"]) != (img["width"], img["height"]):
                raise ValueError(f"掩码 {masks[i]} 尺寸与主图不一致")
            gray = _luminance(mimg["rgb"])
            plane = gray + gray + gray
            mask_objects.append({"width": mimg["width"], "height": mimg["height"],
                                 "position": (x, y), "unk": unk, "plane": plane,
                                 "palette": None})

    _write_wip(output, depth, objects, candidates, jobs, literal)
    print(f"写出 {output}  ({len(objects)} 个对象, depth={depth}, "
          f"{'literal' if literal else 'lzss'})")
    if masks:
        msk_path = os.path.splitext(output)[0] + ".msk"
        _write_wip(msk_path, 24, mask_objects, candidates, jobs, literal)
        print(f"写出掩码 {msk_path}")


def _compress_one(args: tuple[bytes, int]) -> bytes:
    """供多进程调用；args = (plane_bytes, candidates)。"""
    return lzss_compress(args[0], args[1])


def _write_wip(path: str, depth: int, objects: list[dict],
               candidates: int = MATCH_CANDIDATES, jobs: int = 1,
               literal: bool = False) -> None:
    if literal:
        compressed = [lzss_literal(obj["plane"]) for obj in objects]
    else:
        payloads = [(obj["plane"], candidates) for obj in objects]
        if jobs > 1 and len(objects) > 1:
            from concurrent.futures import ProcessPoolExecutor
            with ProcessPoolExecutor(max_workers=jobs) as pool:
                compressed = list(pool.map(_compress_one, payloads))
        else:
            compressed = [lzss_compress(p, c) for p, c in payloads]
    with open(path, "wb") as f:
        f.write(MAGIC + struct.pack("<HH", len(objects), depth))
        for obj, comp in zip(objects, compressed):
            f.write(struct.pack("<IIIIII", obj["width"], obj["height"],
                                obj["position"][0], obj["position"][1],
                                obj["unk"], len(comp)))
        for obj, comp in zip(objects, compressed):
            if obj["palette"] is not None:
                f.write(obj["palette"])
            f.write(comp)


# --------------------------------------------------------------------------
# 极简 PNG 读写（8-bit，非隔行）
# --------------------------------------------------------------------------
def _chunk(typ: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + typ + data +
            struct.pack(">I", zlib.crc32(typ + data) & 0xffffffff))


def png_write(path: str, width: int, height: int, *, rgb: bytes | None = None,
              rgba: bytes | None = None, indices: bytes | None = None,
              palette: bytes | None = None, trns: bytes | None = None) -> None:
    if rgba is not None:
        color_type, bpp, payload = 6, 4, rgba
    elif rgb is not None:
        color_type, bpp, payload = 2, 3, rgb
    else:
        color_type, bpp, payload = 3, 1, indices
    stride = width * bpp
    raw = bytearray()
    for y in range(height):
        raw.append(0)                       # filter: None
        raw.extend(payload[y * stride:(y + 1) * stride])
    png = bytearray(b"\x89PNG\r\n\x1a\n")
    png += _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
    if palette is not None:
        png += _chunk(b"PLTE", palette[:768])
    if trns is not None:
        png += _chunk(b"tRNS", trns)
    png += _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += _chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def png_read(path: str) -> dict:
    with open(path, "rb") as f:
        blob = f.read()
    if blob[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path}: 不是 PNG")
    pos, idat = 8, bytearray()
    ihdr = plte = trns = None
    while pos + 12 <= len(blob):
        length = struct.unpack_from(">I", blob, pos)[0]
        typ = blob[pos + 4:pos + 8]
        dat = blob[pos + 8:pos + 8 + length]
        pos += 12 + length
        if typ == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", dat)
        elif typ == b"PLTE":
            plte = dat
        elif typ == b"tRNS":
            trns = dat
        elif typ == b"IDAT":
            idat += dat
        elif typ == b"IEND":
            break
    width, height, depth, ctype, comp, filt, interlace = ihdr
    if depth != 8 or interlace:
        raise ValueError("仅支持 8-bit、非隔行 PNG")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    raw = zlib.decompress(bytes(idat))
    stride, prev, rows, p = width * channels, bytearray(width * channels), [], 0
    for _ in range(height):
        ft = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        for x in range(stride):
            a = line[x - channels] if x >= channels else 0
            b = prev[x]
            c = prev[x - channels] if x >= channels else 0
            if ft == 1:
                line[x] = (line[x] + a) & 0xff
            elif ft == 2:
                line[x] = (line[x] + b) & 0xff
            elif ft == 3:
                line[x] = (line[x] + (a + b) // 2) & 0xff
            elif ft == 4:
                q = a + b - c
                pa, pb, pc = abs(q - a), abs(q - b), abs(q - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 0xff
            elif ft != 0:
                raise ValueError(f"不支持的 PNG 滤波器 {ft}")
        rows.append(bytes(line))
        prev = line

    if ctype == 3:
        indices = b"".join(rows)
        palette = bytes(v for i in range(len(plte) // 3) for v in plte[i * 3:i * 3 + 3])
        rgb = bytes(v for idx in indices for v in palette[idx * 3:idx * 3 + 3])
        alpha = bytes(trns[idx] if trns and idx < len(trns) else 255 for idx in indices)
        return {"width": width, "height": height, "rgb": rgb, "alpha": alpha,
                "indices": indices, "palette": palette}
    rgb = bytes(v for row in rows for i in range(width) for v in row[i * channels:i * channels + 3])
    alpha = (bytes(row[i * channels + 3] for row in rows for i in range(width))
             if ctype in (4, 6) else None)
    return {"width": width, "height": height, "rgb": rgb, "alpha": alpha}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="WIP (WillPlus Image Pack) 解包/封包工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_info = sub.add_parser("info", help="打印 WIP 头部信息")
    p_info.add_argument("file")

    p_un = sub.add_parser("unpack", help="WIP -> PNG")
    p_un.add_argument("file")
    p_un.add_argument("-o", "--output", help="输出模板，可用 {index} / {offset}")
    p_un.add_argument("--mask", help="配套的 .msk 文件，作为 alpha 叠加")
    p_un.add_argument("--meta", help="导出 JSON 元数据")

    p_pk = sub.add_parser("pack", help="PNG -> WIP")
    p_pk.add_argument("inputs", nargs="+", help="一个或多个 PNG")
    p_pk.add_argument("-o", "--output", required=True)
    p_pk.add_argument("--depth", type=int, choices=(8, 24), default=24)
    p_pk.add_argument("--positions", nargs="+", metavar="X,Y", help="每个对象的偏移")
    p_pk.add_argument("--unk", type=int, default=0, help="对象头 unk 字段（默认 0）")
    p_pk.add_argument("--mask", nargs="+", metavar="PNG", help="每个对象对应的掩码 PNG")
    p_pk.add_argument("--level", type=int, choices=[1, 2, 3, 4, 5, 6, 7, 8, 9], default=7,
                      help="压缩级别：1 最快，9 压缩率最高（默认 7，速度/压缩率甜点）")
    p_pk.add_argument("--jobs", type=int, default=1,
                      help="多对象并行压缩的进程数（默认 1；单对象无效）")
    p_pk.add_argument("--literal", action="store_true",
                      help="全字面量模式（与 RxAdvHD/WIPEditor 等价），用于兼容性对照；文件会大很多")

    args = ap.parse_args()
    if args.cmd == "info":
        count, depth, objects = wip_info(args.file)
        print(f"文件: {args.file}\n对象数: {count}\n位深: {depth}")
        for o in objects:
            print(f"  #{o['index']}: {o['width']}x{o['height']} "
                  f"pos=({o['position'][0]},{o['position'][1]}) "
                  f"unk={o['unk']} size={o['size']}")
    elif args.cmd == "unpack":
        unpack_wip(args.file, args.output, args.mask, args.meta)
    else:
        positions = None
        if args.positions:
            positions = [tuple(map(int, s.split(","))) for s in args.positions]
        # level 1..9 -> 候选数 4,8,12,16,20,24,32,48,64
        level_candidates = [4, 8, 12, 16, 20, 24, 32, 48, 64]
        candidates = level_candidates[args.level - 1]
        pack_wip(args.inputs, args.output, args.depth, positions, args.unk, args.mask,
                 candidates, args.jobs, args.literal)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)
