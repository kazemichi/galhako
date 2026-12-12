import os
import struct
import zlib

MAGIC = b"GYU\x1a"
HEADER_FMT = "<IHHIIIIIII"
HEADER = struct.Struct(HEADER_FMT)
HEADER_SIZE = HEADER.size  # 36 == 0x24

MODE_RAW = 0x0100
MODE_LZSS = 0x0400
MODE_GYU_NEW = 0x0800
NO_KEY = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# GYU 解析 / 打包
# ---------------------------------------------------------------------------

class GyuInfo:
    def __init__(self, path, data, header):
        self.path = path
        self.data = data
        (self.magic, self.flags, self.mode, self.key, self.bpp,
         self.width, self.height, self.data_size, self.alpha_size,
         self.pal_num) = header
        self.file_size = len(data)
        self.payload_end = (HEADER_SIZE + self.pal_num * 4 +
                            self.data_size + self.alpha_size)
        self.trailer = data[self.payload_end:] if self.payload_end < len(data) else b""

        # 尾巴形如: b'\x00' + b'5050,384,80' + b'\x00' * N
        last = len(self.trailer) - 1
        while last >= 0 and self.trailer[last] == 0:
            last -= 1
        self.trailing_zeros = len(self.trailer) - 1 - last
        core = self.trailer[:last + 1].lstrip(b"\x00") if last >= 0 else b""
        self.trailer_text = None
        self.base_ref = None
        self.diff_x = None
        self.diff_y = None
        try:
            text = core.decode("utf-8")
            self.trailer_text = text
            parts = text.split(",")
            if len(parts) >= 3:
                self.base_ref = parts[0]
                self.diff_x = parts[1]
                self.diff_y = parts[2]
        except UnicodeDecodeError:
            pass
        # 与 merge_gyu.py 的判定保持一致：尾部至少 4 个 0 才算差分
        self.is_differential = bool(self.base_ref and self.trailing_zeros >= 4)
        self.base_file = None
        self.base_dir = None
        if self.base_ref:
            # 与 merge_gyu.py 一致：末 4 位是底图文件名，其前 2 位是所在子目录
            self.base_file = self.base_ref[-4:]
            self.base_dir = self.base_ref[-4:-2]

    @property
    def alpha_in_color(self):
        """32bpp 且没有 alpha 平面时，alpha 存在颜色数据的第 4 字节（BGRA）。"""
        return self.bpp == 32 and self.alpha_size == 0

    @property
    def has_alpha(self):
        return bool(self.flags & 1) or self.alpha_size > 0 or self.alpha_in_color

    @property
    def palette(self):
        if self.pal_num:
            return self.data[HEADER_SIZE:HEADER_SIZE + self.pal_num * 4]
        return None

    def summary(self):
        return {
            "gyu_path": self.path,
            "file_size": self.file_size,
            "width": self.width,
            "height": self.height,
            "bpp": self.bpp,
            "flags": "0x%04X" % self.flags,
            "mode": "0x%04X" % self.mode,
            "key": "0x%08X" % self.key,
            "palette_colors": self.pal_num,
            "data_size": self.data_size,
            "alpha_size": self.alpha_size,
            "alpha_location": ("color-4th-byte" if self.alpha_in_color else
                               ("alpha-plane" if self.alpha_size else "none")),
            "is_differential": self.is_differential,
            "base_ref": self.base_ref,
            "base_file": self.base_file,
            "base_dir": self.base_dir,
            "diff_x": self.diff_x,
            "diff_y": self.diff_y,
            "trailer_text": self.trailer_text,
            "trailing_zeros": self.trailing_zeros,
        }


def read_gyu(path):
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < HEADER_SIZE or data[:4] != MAGIC:
        raise ValueError("不是 GYU 文件: %s" % path)
    return GyuInfo(path, data, HEADER.unpack_from(data, 0))


def build_header(width, height, *, flags=0, mode=MODE_LZSS, key=NO_KEY,
                 bpp=24, data_size=0, alpha_size=0, pal_num=0):
    return HEADER.pack(MAGIC and int.from_bytes(MAGIC, "little"), flags, mode,
                       key & 0xFFFFFFFF, bpp, width, height, data_size,
                       alpha_size, pal_num)


# ---------------------------------------------------------------------------
# MT19937（1999 版 sgenrand，GARBro / Niflheim 与游戏一致）
# ---------------------------------------------------------------------------

class MT19937Old:
    N = 624
    M = 397

    def __init__(self, seed):
        seed &= 0xFFFFFFFF
        self.mt = [0] * self.N
        for i in range(self.N):
            upper = seed & 0xFFFF0000
            seed = (69069 * seed + 1) & 0xFFFFFFFF
            self.mt[i] = (upper | ((seed & 0xFFFF0000) >> 16)) & 0xFFFFFFFF
            seed = (69069 * seed + 1) & 0xFFFFFFFF
        self.idx = self.N

    def _twist(self):
        mt = self.mt
        for kk in range(self.N - self.M):
            y = (mt[kk] & 0x80000000) | (mt[kk + 1] & 0x7FFFFFFF)
            mt[kk] = (mt[kk + self.M] ^ (y >> 1) ^ (0x9908B0DF if y & 1 else 0)) & 0xFFFFFFFF
        for kk in range(self.N - self.M, self.N - 1):
            y = (mt[kk] & 0x80000000) | (mt[kk + 1] & 0x7FFFFFFF)
            mt[kk] = (mt[kk + self.M - self.N] ^ (y >> 1) ^ (0x9908B0DF if y & 1 else 0)) & 0xFFFFFFFF
        y = (mt[self.N - 1] & 0x80000000) | (mt[0] & 0x7FFFFFFF)
        mt[self.N - 1] = (mt[self.M - 1] ^ (y >> 1) ^ (0x9908B0DF if y & 1 else 0)) & 0xFFFFFFFF
        self.idx = 0

    def rand(self):
        if self.idx >= self.N:
            self._twist()
        y = self.mt[self.idx]
        self.idx += 1
        y ^= y >> 11
        y ^= (y << 7) & 0x9D2C5680
        y ^= (y << 15) & 0xEFC60000
        y ^= y >> 18
        return y & 0xFFFFFFFF


def gyu_crypto(data, key):
    """10 次随机交换，自反：编码/解码调用同一个函数。"""
    if key == NO_KEY or not data:
        return bytes(data)
    mt = MT19937Old(key)
    buf = bytearray(data)
    n = len(buf)
    for _ in range(10):
        i = mt.rand() % n
        j = mt.rand() % n
        buf[i], buf[j] = buf[j], buf[i]
    return bytes(buf)


def gyu_deobfuscate(data, key):
    return gyu_crypto(data, key)


def gyu_obfuscate(data, key):
    return gyu_crypto(data, key)


# ---------------------------------------------------------------------------
# Okumura LZSS（N=4096, F=18, THRESHOLD=2）
# ---------------------------------------------------------------------------

LSS_N = 4096
LSS_F = 18
LSS_THRESHOLD = 2


def lzss_decompress(data, expected):
    out = bytearray()
    win = bytearray(LSS_N)
    r = LSS_N - LSS_F
    flags = 0
    pos = 0
    while pos < len(data) and len(out) < expected:
        flags >>= 1
        if not (flags & 0x0100):
            flags = data[pos] | 0xFF00
            pos += 1
            if pos >= len(data):
                break
        if flags & 1:
            if pos >= len(data):
                break
            c = data[pos]
            pos += 1
            out.append(c)
            win[r] = c
            r = (r + 1) & (LSS_N - 1)
        else:
            if pos + 1 >= len(data):
                break
            i = data[pos]
            j = data[pos + 1]
            pos += 2
            off = i | ((j & 0xF0) << 4)
            cnt = (j & 0x0F) + LSS_THRESHOLD + 1
            for k in range(cnt):
                if len(out) >= expected:
                    break
                c = win[(off + k) & (LSS_N - 1)]
                out.append(c)
                win[r] = c
                r = (r + 1) & (LSS_N - 1)
    return bytes(out[:expected])


def lzss_compress(data):
    """纯 Python 贪心 LZSS 编码。

    只引用已经输出过的字节，因此不依赖解压端 4096 字节窗口的初始值
    （Niflheim 用 0 填充，GARBro 用 0x20 填充，两者都能正确解压）。
    """
    n = len(data)
    out = bytearray()
    if n == 0:
        return bytes(out)
    index = {}
    code = bytearray()
    flags = 0
    bit = 0

    def emit_literal(c):
        nonlocal flags, bit
        flags |= 1 << bit
        code.append(c)
        bit += 1
        if bit == 8:
            flush()

    def emit_match(pos, length):
        nonlocal flags, bit
        code.append(pos & 0xFF)
        code.append(((pos >> 4) & 0xF0) | (length - (LSS_THRESHOLD + 1)))
        bit += 1
        if bit == 8:
            flush()

    def flush():
        nonlocal flags, bit, code
        out.append(flags)
        out.extend(code)
        flags = 0
        bit = 0
        code = bytearray()

    i = 0
    while i < n:
        key = bytes(data[i:i + 3])
        best_len = 0
        best_dist = 0
        candidates = index.get(key, ())
        limit_len = min(LSS_F, n - i)
        for p in candidates:
            dist = i - p
            if dist > LSS_N - 1:
                continue
            l = 0
            while l < limit_len and data[p + l] == data[i + l]:
                l += 1
            if l > best_len:
                best_len = l
                # 解码端 r 从 N-F 开始，输入位置 p 对应环形缓冲区下标 (N-F+p)&(N-1)
                best_dist = (LSS_N - LSS_F + p) & (LSS_N - 1)
                if l >= limit_len:
                    break
        if best_len > LSS_THRESHOLD:
            emit_match(best_dist, best_len)
            consumed = best_len
        else:
            emit_literal(data[i])
            consumed = 1
        # 解码端窗口包含这段区间内的所有字节，登记它们供后续匹配
        for p in range(i, min(i + consumed, n - 2)):
            k = bytes(data[p:p + 3])
            lst = index.setdefault(k, [])
            lst.append(p)
            if len(lst) > 128:
                del lst[:-128]
        i += consumed
    if bit:
        flush()
    return bytes(out)


# ---------------------------------------------------------------------------
# 图像读取（PNG / BMP，仅标准库）
# ---------------------------------------------------------------------------

def _paeth(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_pixels(width, height, depth, ctype, raw):
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    stride = width * ch
    rows = []
    prev = bytearray(stride)
    pos = 0
    for _ in range(height):
        ft = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        if ft == 1:
            for x in range(ch, stride):
                line[x] = (line[x] + line[x - ch]) & 0xFF
        elif ft == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 0xFF
        elif ft == 3:
            for x in range(stride):
                a = line[x - ch] if x >= ch else 0
                line[x] = (line[x] + ((a + prev[x]) >> 1)) & 0xFF
        elif ft == 4:
            for x in range(stride):
                a = line[x - ch] if x >= ch else 0
                line[x] = (line[x] + _paeth(a, prev[x], prev[x - ch] if x >= ch else 0)) & 0xFF
        elif ft != 0:
            raise ValueError("未知 PNG 滤波器: %d" % ft)
        rows.append(line)
        prev = line
    return rows, ch


def read_png(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是 PNG: %s" % path)
    pos = 8
    idat = []
    palette = None
    trns = None
    width = height = depth = ctype = interlace = None
    while pos + 8 <= len(data):
        size = struct.unpack_from(">I", data, pos)[0]
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + size]
        pos += 12 + size
        if typ == b"IHDR":
            width, height, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif typ == b"PLTE":
            palette = body
        elif typ == b"tRNS":
            trns = body
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
    if depth != 8 or interlace != 0:
        raise ValueError("仅支持 8bit、非隔行 PNG（%s）" % path)
    rows, ch = _png_pixels(width, height, depth, ctype, zlib.decompress(b"".join(idat)))
    rgb = bytearray(width * height * 3)
    alpha = bytearray(width * height) if ctype in (4, 6) or (ctype == 3 and trns) else None
    for y, line in enumerate(rows):
        for x in range(width):
            src = x * ch
            dst = (y * width + x) * 3
            if ctype == 2:
                rgb[dst:dst + 3] = line[src:src + 3]
            elif ctype == 6:
                rgb[dst:dst + 3] = line[src:src + 3]
                alpha[y * width + x] = line[src + 3]
            elif ctype == 0:
                g = line[src]
                rgb[dst:dst + 3] = bytes((g, g, g))
            elif ctype == 4:
                g = line[src]
                rgb[dst:dst + 3] = bytes((g, g, g))
                alpha[y * width + x] = line[src + 1]
            elif ctype == 3:
                idx = line[src]
                rgb[dst:dst + 3] = palette[idx * 3:idx * 3 + 3]
                if alpha is not None:
                    alpha[y * width + x] = trns[idx] if idx < len(trns) else 255
            else:
                raise ValueError("不支持的 PNG 颜色类型: %d" % ctype)
    return width, height, bytes(rgb), (bytes(alpha) if alpha is not None else None)


def read_bmp(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:2] != b"BM":
        raise ValueError("不是 BMP: %s" % path)
    off_bits = struct.unpack_from("<I", data, 10)[0]
    dib = struct.unpack_from("<I", data, 14)[0]
    width, height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    comp = struct.unpack_from("<I", data, 30)[0]
    if comp != 0:
        raise ValueError("仅支持未压缩 BMP（%s, compression=%d）" % (path, comp))
    top_down = height < 0
    height = abs(height)
    palette = None
    if bpp <= 8:
        pstart = 14 + dib
        palette = data[pstart:off_bits]
    stride = ((width * bpp + 31) // 32) * 4
    rgb = bytearray(width * height * 3)
    alpha = bytearray(width * height) if bpp == 32 else None
    for row in range(height):
        src_row = row if top_down else height - 1 - row
        line = data[off_bits + src_row * stride:off_bits + (src_row + 1) * stride]
        for x in range(width):
            dst = (row * width + x) * 3
            if bpp == 24:
                rgb[dst], rgb[dst + 1], rgb[dst + 2] = line[x * 3 + 2], line[x * 3 + 1], line[x * 3]
            elif bpp == 32:
                rgb[dst], rgb[dst + 1], rgb[dst + 2] = line[x * 4 + 2], line[x * 4 + 1], line[x * 4]
                alpha[row * width + x] = line[x * 4 + 3]
            elif bpp == 8:
                idx = line[x]
                rgb[dst], rgb[dst + 1], rgb[dst + 2] = (
                    palette[idx * 4 + 2], palette[idx * 4 + 1], palette[idx * 4])
            else:
                raise ValueError("不支持的 BMP 位深: %d" % bpp)
    return width, height, bytes(rgb), (bytes(alpha) if alpha is not None else None)


def read_image(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".png":
        return read_png(path)
    if ext == ".bmp":
        return read_bmp(path)
    raise ValueError("仅支持 .png / .bmp: %s" % path)


# ---------------------------------------------------------------------------
# GYU 像素数据整理
# ---------------------------------------------------------------------------

def unpack_gyu_pixels(info):
    """把 GYU 解成 top-down RGB(+A) 像素，便于验证。"""
    stride = (info.width * info.bpp // 8 + 3) & ~3
    start = HEADER_SIZE + info.pal_num * 4
    packed = info.data[start:start + info.data_size]
    packed = gyu_deobfuscate(packed, info.key)
    if info.mode == MODE_RAW:
        color = packed
    elif info.mode == MODE_GYU_NEW:
        raise ValueError("暂不支持 mode=0x0800 解压")
    else:
        color = lzss_decompress(packed, stride * info.height)

    pal = None
    if info.pal_num:
        pal = info.data[HEADER_SIZE:HEADER_SIZE + info.pal_num * 4]

    ast = (info.width + 3) & ~3
    alpha_plane = None
    if info.alpha_size:
        apos = start + info.data_size
        apacked = info.data[apos:apos + info.alpha_size]
        if info.alpha_size == ast * info.height:
            alpha_plane = apacked
        else:
            alpha_plane = lzss_decompress(apacked, ast * info.height)
        if not (info.flags & 2):
            alpha_plane = bytes(v * 16 if v < 0x10 else 255 for v in alpha_plane)

    rgb = bytearray(info.width * info.height * 3)
    al = bytearray(info.width * info.height) if (alpha_plane or info.alpha_in_color) else None
    for y in range(info.height):
        sy = info.height - 1 - y  # GYU/BMP 为 bottom-up
        for x in range(info.width):
            d = (y * info.width + x) * 3
            if info.bpp == 8:
                idx = color[sy * stride + x]
                rgb[d], rgb[d + 1], rgb[d + 2] = pal[idx * 4 + 2], pal[idx * 4 + 1], pal[idx * 4]
            else:
                s = sy * stride + x * (info.bpp // 8)
                rgb[d], rgb[d + 1], rgb[d + 2] = color[s + 2], color[s + 1], color[s]
                if info.alpha_in_color:
                    al[y * info.width + x] = color[s + 3]
            if alpha_plane is not None:
                al[y * info.width + x] = alpha_plane[sy * ast + x]
    return info.width, info.height, bytes(rgb), (bytes(al) if al is not None else None)


def rgb_to_palette_indices(rgb, palette):
    """把 RGB 量化到给定调色板（BGRA）的索引，保留原 8bit 索引图结构。"""
    n = len(palette) // 4
    if not n:
        raise ValueError("8bpp 缺少调色板")
    exact = {}
    for i in range(n):
        exact[(palette[i * 4 + 2], palette[i * 4 + 1], palette[i * 4])] = i
    out = bytearray(len(rgb) // 3)
    cache = {}
    for i in range(len(out)):
        c = (rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2])
        idx = exact.get(c)
        if idx is None:
            idx = cache.get(c)
            if idx is None:
                best, best_dist = 0, 1 << 60
                for j in range(n):
                    dr = c[0] - palette[j * 4 + 2]
                    dg = c[1] - palette[j * 4 + 1]
                    db = c[2] - palette[j * 4]
                    dist = dr * dr + dg * dg + db * db
                    if dist < best_dist:
                        best_dist, best = dist, j
                idx = best
                cache[c] = idx
        out[i] = idx
    return bytes(out)


def pack_gyu_pixels(width, height, rgb, alpha, *, flags=None, mode=MODE_LZSS,
                    key=NO_KEY, use_8bit_alpha=None, method="lzss",
                    bpp=24, palette=None, alpha_in_color=False):
    """把 top-down RGB(+A) 打成 GYU 载荷。

    bpp: 8 / 24 / 32，应尽量沿用参考 gyu 的位深。
    alpha_in_color: True 时 alpha 写入 32bpp 颜色数据第 4 字节（BGRA），
                    不写 alpha 平面 —— 差分 CG 的透明像素常用这种形式。
    """
    if bpp not in (8, 24, 32):
        raise ValueError("不支持的 bpp: %s" % bpp)
    if alpha_in_color:
        bpp = 32
    if len(rgb) != width * height * 3:
        raise ValueError("RGB 数据长度不符")
    if alpha is not None and len(alpha) != width * height:
        raise ValueError("alpha 数据长度不符")
    if bpp == 8 and not palette:
        raise ValueError("8bpp 必须提供原 GYU 的调色板")

    if flags is None:
        flags = 3 if alpha is not None else 0
    if alpha_in_color:
        # alpha 在颜色第 4 字节，固定 8bit；flags 沿用参考文件，不强行改写
        if alpha is None:
            alpha = bytes([255]) * (width * height)
    else:
        # bit1 决定 alpha 平面的取值范围
        if use_8bit_alpha is None:
            use_8bit_alpha = bool(flags & 2)
        if alpha is not None and not use_8bit_alpha:
            alpha = bytes(v >> 4 for v in alpha)
            flags &= ~2
        elif alpha is not None:
            flags |= 2
        if alpha is not None:
            flags |= 1
        else:
            flags &= ~1

    stride = (width * bpp // 8 + 3) & ~3
    color = bytearray(stride * height)
    if bpp == 8:
        indices = rgb_to_palette_indices(rgb, palette)
        for y in range(height):
            sy = height - 1 - y
            color[sy * stride:sy * stride + width] = indices[y * width:(y + 1) * width]
        pal_num = len(palette) // 4
        pal_bytes = bytes(palette[:pal_num * 4])
    else:
        pal_num = 0
        pal_bytes = b""
        for y in range(height):
            sy = height - 1 - y
            for x in range(width):
                s = (y * width + x) * 3
                d = sy * stride + x * (bpp // 8)
                color[d], color[d + 1], color[d + 2] = rgb[s + 2], rgb[s + 1], rgb[s]
                if bpp == 32 and alpha_in_color:
                    color[d + 3] = alpha[y * width + x]

    ast = (width + 3) & ~3
    alpha_plane = None
    if alpha is not None and not alpha_in_color:
        alpha_plane = bytearray(ast * height)
        for y in range(height):
            sy = height - 1 - y
            alpha_plane[sy * ast:sy * ast + width] = alpha[y * width:(y + 1) * width]

    if method == "raw":
        mode = MODE_RAW
        color_packed = bytes(color)
        alpha_packed = bytes(alpha_plane) if alpha_plane is not None else b""
    else:
        mode = MODE_LZSS
        color_packed = lzss_compress(color)
        alpha_packed = lzss_compress(alpha_plane) if alpha_plane is not None else b""

    color_packed = gyu_obfuscate(color_packed, key)
    header = build_header(width, height, flags=flags, mode=mode, key=key,
                          bpp=bpp, data_size=len(color_packed),
                          alpha_size=len(alpha_packed), pal_num=pal_num)
    return header + pal_bytes + color_packed + alpha_packed, flags
