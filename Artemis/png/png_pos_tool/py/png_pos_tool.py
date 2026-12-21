'''
PNG 坐标信息提取与回封工具

针对带有 `tEXt: comment = pos,x,y,w,h` 图集坐标信息的 PNG (如 アマカノ３)：
    -info   : 解析 PNG 全部块结构、IHDR、pHYs、坐标文本、CRC 校验、IDAT 解压检查
    -xy     : 修改坐标并重新计算 CRC 回封成合法 PNG

示例：
    读取 PNG 图片信息：python png_pos_tool.py test.png -info
    修改坐标并回封：python png_pos_tool.py test.png -xy 0,0
'''

import argparse
import struct
import zlib

PNG_SIG = b'\x89PNG\r\n\x1a\n' # PNG 文件签名
FORMAT = '>IIBBBBB'  # IHDR 块解包格式(大端序): width, height, bitdepth, colortype, compression, filter, interlace


# --------------------------------------------------------------------------- #
# 基础块读写
# --------------------------------------------------------------------------- #
def chunk(typ: bytes, content: bytes) -> bytes:
    '''
    构造完整 PNG 块：[4字节长度][4字节块类型][数据内容][4字节CRC校验]
    :param typ: 块类型，如 b'IHDR'
    :param content: 块原始数据字节
    :return: 完整块二进制字节
    '''
    length = struct.pack('>I', len(content))
    crc_val = zlib.crc32(typ + content) & 0xFFFFFFFF
    crc_bin = struct.pack('>I', crc_val)
    return length + typ + content + crc_bin


def iter_chunks(data: bytes):
    '''
    迭代遍历 PNG 所有数据块
    :param data: 完整 PNG 原始字节
    :yield: (块类型bytes, 块内容bytes, 当前偏移, CRC是否校验正确)
    '''
    if not data.startswith(PNG_SIG):
        raise ValueError('不是合法的 PNG 文件（签名不匹配）')

    pos = 8 # PNG 签名占 8 字节，第一个块从偏移 8 开始
    while pos < len(data):
        # 判断块头是否完整 (长度4字节 + 类型4字节 = 8字节)
        if pos + 8 > len(data):
            raise ValueError(f'偏移 {pos} 处块头不完整')

        length = struct.unpack('>I', data[pos:pos + 4])[0] # 块长度
        typ = data[pos + 4:pos + 8] # 块类型

        # 越界判断
        block_total_size = 12 + length
        if pos + block_total_size > len(data):
            raise ValueError(f'块 {typ!r} 声明长度 {length} 超出文件范围')

        content = data[pos + 8:pos + 8 + length]
        stored_crc = data[pos + 8 + length:pos + block_total_size]
        calc_crc = struct.pack('>I', zlib.crc32(typ + content) & 0xFFFFFFFF)

        yield typ, content, pos, stored_crc == calc_crc
        pos += block_total_size
        if typ == b'IEND':
            break


def read_png(path: str) -> bytes:
    '''
    读取 PNG 字节

    :param path: 文件路径
    :return: PNG 文件字节
    '''
    with open(path, 'rb') as f:
        return f.read()


def write_png(path: str, data: bytes) -> None:
    '''
    写入 PNG 文件

    :param path: 文件路径
    :param data: PNG 文件字节
    '''
    with open(path, 'wb') as f:
        f.write(data)


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def parse_info(data: bytes) -> dict:
    '''
    解析 PNG 全部块

    :param data: PNG 原始字节
    :return: 结构化信息字典
    '''
    info = {
        'signature': data[:8].hex(),
        'file_size': len(data),
        'chunks': [],
        'ihdr': None,
        'phys': None,
        'texts': {},
        'pos': None,
        'idat': b'',
        'crc_ok': True,
        'trailing_bytes': 0,
    }
    last_end = 8
    for typ, content, pos, ok in iter_chunks(data):
        name = typ.decode('latin-1')
        info['chunks'].append(
            {'type': name, 'length': len(content), 'offset': pos, 'crc_ok': ok}
        )
        info['crc_ok'] &= ok

        if typ == b'IHDR':
            w, h, bd, ct, cm, fl, il = struct.unpack(FORMAT, content)
            info['ihdr'] = {'width': w, 'height': h, 'bit_depth': bd, 'color_type': ct, 'compression': cm, 'filter': fl, 'interlace': il}
        elif typ == b'tEXt':
            key, _, value = content.partition(b'\x00')
            info['texts'][key.decode('latin-1')] = value.decode('latin-1', 'replace')
            if key == b'comment':
                parts = value.decode('ascii', 'replace').split(',')
                if parts and parts[0] == 'pos' and len(parts) == 5:
                    info['pos'] = dict(
                        zip(('x', 'y', 'w', 'h'), (int(v) for v in parts[1:]))
                    )
        elif typ == b'pHYs':
            px, py, unit = struct.unpack('>IIB', content)
            info['phys'] = {'ppu_x': px, 'ppu_y': py, 'unit': unit, 'dpi': round(px * 0.0254, 1) if unit == 1 else None}
        elif typ == b'IDAT':
            info['idat'] += content

        last_end = pos + 12 + len(content)

    info['trailing_bytes'] = len(data) - last_end
    if info['idat']:
        raw = zlib.decompress(info['idat'])
        w, h = info['ihdr']['width'], info['ihdr']['height']
        bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[info['ihdr']['color_type']]
        expected = h * (1 + w * bpp)
        info['idat_check'] = {
            'raw_bytes': len(raw), 'expected': expected,
            'match': len(raw) == expected,
        }
    return info


def print_info(info: dict, path: str) -> None:
    '''
    打印 PNG 信息

    :param info: parse_info 返回的字典
    :param path: 文件路径
    '''
    print(f'文件: {path}')
    print(f'大小: {info['file_size']} 字节   签名: {info['signature']}')
    print('-' * 64)
    for c in info['chunks']:
        print(f'  {c['type']:<6} len={c['length']:<8} offset={c['offset']:<8} CRC={'OK' if c['crc_ok'] else 'BAD'}')
    print('-' * 64)
    if info['ihdr']:
        i = info['ihdr']
        ct_name = {0: '灰度', 2: 'RGB', 3: '索引', 4: '灰度+Alpha', 6: 'RGBA'}.get(i['color_type'])
        print(f'IHDR : {i['width']}x{i['height']}  位深={i['bit_depth']}  颜色类型={i['color_type']}({ct_name})  隔行={i['interlace']}')
    for k, v in info['texts'].items():
        print(f'tEXt : {k} = {v}')
    if info['phys']:
        p = info['phys']
        print(f'pHYs : {p['ppu_x']}x{p['ppu_y']} px/m  unit={p['unit']}  ≈ {p['dpi']} DPI')
    if info['pos']:
        p = info['pos']
        print(f'坐标 : x={p['x']} y={p['y']} w={p['w']} h={p['h']}')
    ic = info.get('idat_check')
    if ic:
        print(f'IDAT : 解压 {ic['raw_bytes']} / 预期 {ic['expected']} 字节 ({'OK' if ic['match'] else '不匹配'})')
    print(f'CRC  : {'全部正确' if info['crc_ok'] else '存在错误'}   尾部多余字节: {info['trailing_bytes']}')


# --------------------------------------------------------------------------- #
# IDAT 像素解码（非隔行，8bit，颜色类型 0/2/4/6）
# --------------------------------------------------------------------------- #
def _paeth(a, b, c):
    '''
    PNG Paeth 预测器
    '''
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def decode_pixels(data: bytes):
    '''
    把 IDAT 解压 + 反滤波，还原为逐行像素字节。
    返回 (width, height, bpp, rows)，rows[y] 是该行去除了 filter 字节的像素数据。
    仅支持 8bit、非隔行；颜色类型 0/2/4/6（索引色 3 不适用）。
    '''
    info = parse_info(data)
    ihdr = info['ihdr']
    if ihdr['bit_depth'] != 8 or ihdr['interlace'] != 0:
        raise ValueError('仅支持 8bit 非隔行 PNG')
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(ihdr['color_type'])
    if channels is None:
        raise ValueError(f'不支持的颜色类型: {ihdr['color_type']}（索引色请用调色板解码）')
    w, h, bpp = ihdr['width'], ihdr['height'], channels
    stride = w * bpp
    raw = zlib.decompress(info['idat'])
    rows = []
    prev = bytearray(stride)
    idx = 0
    for _ in range(h):
        ft = raw[idx]
        idx += 1
        line = bytearray(raw[idx:idx + stride])
        idx += stride
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ft == 1:
                line[i] = (line[i] + a) & 0xFF
            elif ft == 2:
                line[i] = (line[i] + b) & 0xFF
            elif ft == 3:
                line[i] = (line[i] + (a + b) // 2) & 0xFF
            elif ft == 4:
                line[i] = (line[i] + _paeth(a, b, c)) & 0xFF
            elif ft != 0:
                raise ValueError(f'未知 filter 类型: {ft}')
        rows.append(bytes(line))
        prev = line
    return w, h, bpp, rows


# --------------------------------------------------------------------------- #
# 回封
# --------------------------------------------------------------------------- #
def repack(data: bytes, *, pos=None, xy=None, x=None, y=None, w=None, h=None,set_text=None, drop_chunks=(), keep_text=True) -> bytes:
    '''
    重建 PNG：遍历原块，替换/注入 tEXt，重算 CRC，原样保留其它块。

    xy       : (x, y) 二元组，w/h 自动从 IHDR 读取（适合只有图片和 xy 的场景）
    x/y/w/h  : 单独覆盖某一个坐标字段（优先级高于 pos / xy）
    set_text : {keyword: value} 写入/覆盖任意 tEXt
    drop_chunks: 要丢弃的块类型集合，如 {b'tEXt'}
    keep_text  : False 时丢弃原有 tEXt（可用 set_text 重新写入）
    '''
    if pos is not None and len(pos) != 4:
        raise ValueError('pos 必须是 (x, y, w, h) 四个整数')
    if xy is not None:
        if len(xy) != 2:
            raise ValueError('xy 必须是 (x, y) 两个整数')
        hdr = parse_info(data)['ihdr']
        iw, ih = hdr['width'], hdr['height']
        pos = (int(xy[0]), int(xy[1]),
                int(w) if w is not None else iw,
                int(h) if h is not None else ih)
    out = bytearray(PNG_SIG)

    for typ, content, _pos, _ok in iter_chunks(data):
        if typ in drop_chunks:
            continue
        if typ == b'tEXt':
            key, _, value = content.partition(b'\x00')
            k = key.decode('latin-1')
            if not keep_text:
                continue
            if k == 'comment' and (pos is not None or any(
                    v is not None for v in (x, y, w, h))):
                existing_pos = _find_pos(content)
                if pos is not None:
                    base = list(pos)                      # 显式 --pos 优先
                elif existing_pos is not None:
                    base = list(existing_pos)             # 其次保留原值
                else:
                    base = [0, 0, 0, 0]
                for idx, val in enumerate((x, y, w, h)):
                    if val is not None:
                        base[idx] = val
                value = ('pos,' + ','.join(str(v) for v in base)).encode('ascii')
                content = key + b'\x00' + value
            if set_text and k in set_text:
                content = key + b'\x00' + set_text.pop(k).encode('latin-1')
        out += chunk(typ, content)

    # 若原文件没有 comment 块但要求写入坐标，则插到 IEND 之前
    if (pos is not None or any(v is not None for v in (x, y, w, h))) and not injected_has_comment(data):
        base = list(pos) if pos is not None else [0, 0, 0, 0]
        for idx, val in enumerate((x, y, w, h)):
            if val is not None:
                base[idx] = val
        text_chunk = chunk(b'tEXt', b'comment\x00' + ('pos,' + ','.join(str(v) for v in base)).encode('ascii'))
        insert_at = len(out) - 12  # IEND 起始（长度0+类型+CRC=12）
        out[insert_at:insert_at] = text_chunk

    if set_text:
        for k, v in set_text.items():
            insert_at = len(out) - 12
            out[insert_at:insert_at] = chunk(
                b'tEXt', k.encode('latin-1') + b'\x00' + v.encode('latin-1'))

    return bytes(out)


def _find_pos(content: bytes):
    '''从 tEXt 内容里解析 pos,x,y,w,h，返回 (x,y,w,h) 或 None。'''
    key, _, value = content.partition(b'\x00')
    parts = value.decode('ascii', 'replace').split(',')
    if key == b'comment' and len(parts) == 5 and parts[0] == 'pos':
        try:
            return tuple(int(v) for v in parts[1:])
        except ValueError:
            pass
    return None


def injected_has_comment(data: bytes) -> bool:
    for typ, content, _pos, _ok in iter_chunks(data):
        if typ == b'tEXt' and content.partition(b'\x00')[0] == b'comment':
            return True
    return False


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _xy(text: str) -> tuple:
    '''
    argparse 类型转换器：把 x,y 解析成二元组

    :param text: 'x,y' 形式的字符串
    :return: (x, y) 二元组
    '''
    try:
        xy = tuple(int(v) for v in text.split(','))
    except ValueError:
        raise argparse.ArgumentTypeError('必须是两个整数，用逗号分隔')
    if len(xy) != 2:
        raise argparse.ArgumentTypeError('必须恰好两个值')
    return xy


def main():
    parser = argparse.ArgumentParser(description='PNG 坐标信息提取与回封')
    parser.add_argument('png', help='PNG 文件路径')

    # -info 和 -xy 只能选其一
    mutex = parser.add_mutually_exclusive_group(required=True)
    mutex.add_argument('-info', action='store_true', help='解析并打印 PNG 结构与坐标')
    mutex.add_argument('-xy', type=_xy, help='只给 x,y，w/h 自动从图片 IHDR 读取，例如 0,0')

    args = parser.parse_args()
    data = read_png(args.png)

    # 输入参数 -info，打印 PNG 信息
    if args.info:
        print_info(parse_info(data), args.png) # 打印信息
        return

    out = repack(data, xy=args.xy)
    write_png(args.png, out)
    print(f'已回封: {args.png} ({len(out)} 字节)')
    print_info(parse_info(out), args.png) # 打印信息


if __name__ == '__main__':
    main()
