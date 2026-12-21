'''
PNG 坐标信息提取与回封工具

针对带有 `tEXt: comment = pos,x,y,w,h` 图集坐标信息的 PNG (如 アマカノ３)：
    -info   解析 PNG 全部块结构、IHDR、pHYs、坐标文本、CRC、IDAT 检查
    -xy x,y 修改坐标并原地回封（w/h 自动从 IHDR 读取）

库分工：
    pypng   —— 解析块、IHDR/pHYs 字段、CRC 校验、像素解码
    pngmeta —— 回封 tEXt（set + save，自动重算 CRC，原样保留 IDAT/pHYs）

示例：
    python png_pos_tool_lib.py test.png -info
    python png_pos_tool_lib.py test.png -xy 0,0
'''


import argparse
import zlib

import sys
sys.path.append(r'./libs')
import png
from pngmeta import PngMeta


def parse_info(path: str) -> dict:
    '''
    使用 pypng 完整解析 PNG 文件

    :param path: PNG 文件路径
    :return: 结构化信息字典
    '''
    info = {
        'chunks': [], 'ihdr': None, 'phys': None,
        'texts': {}, 'pos': None, 'idat': b'',
        'crc_ok': True, 'pixels_ok': None,
    }

    # preamble() 读 IHDR 及之前的 ancillary 块，字段直接挂在 reader 上
    r = png.Reader(path)
    r.preamble()
    info['ihdr'] = {
        'width': r.width, 'height': r.height,
        'bit_depth': r.bitdepth, 'color_type': r.color_type,
        'compression': r.compression, 'filter': r.filter,
        'interlace': r.interlace,
    }
    # 没有 pHYs 块时 pypng 不会创建 phys 属性，需 getattr 兜底
    if getattr(r, 'phys', None) is not None:
        ppu_x = getattr(r, 'x_pixels_per_unit', 0)
        unit_is_meter = getattr(r, 'unit_is_meter', False)
        info['phys'] = {
            'ppu_x': ppu_x, 'ppu_y': getattr(r, 'y_pixels_per_unit', 0),
            'unit': 1 if unit_is_meter else 0,
            'dpi': round(ppu_x * 0.0254, 1) if unit_is_meter else None,
        }

    # chunk(lenient=True) 遍历全部块；CRC 错误只告警不抛异常，便于逐块标记
    import warnings
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        r2 = png.Reader(path)
        while True:
            before = len(caught)
            typ, content = r2.chunk(lenient=True)
            bad = any('Checksum error' in str(w.message) for w in caught[before:])
            info['chunks'].append({
                'type': typ.decode('latin-1'), 'length': len(content), 'crc_ok': not bad,
            })
            info['crc_ok'] &= not bad
            if typ == b'tEXt':
                key, _, value = content.partition(b'\x00')
                info['texts'][key.decode('latin-1')] = value.decode('latin-1', 'replace')
                if key == b'comment':
                    parts = value.decode('ascii', 'replace').split(',')
                    if len(parts) == 5 and parts[0] == 'pos':
                        try:
                            info['pos'] = dict(zip(
                                ('x', 'y', 'w', 'h'), (int(v) for v in parts[1:])))
                        except ValueError:
                            pass
            elif typ == b'IDAT':
                info['idat'] += content
            if typ == b'IEND':
                break

    if info['idat']:
        try:
            raw = zlib.decompress(info['idat'])
            w, h = info['ihdr']['width'], info['ihdr']['height']
            planes = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[info['ihdr']['color_type']]
            expected = h * (1 + w * planes)
            info['pixels_ok'] = (len(raw), expected, len(raw) == expected)
        except zlib.error as e:
            info['pixels_ok'] = (0, 0, False)
    return info


def print_info(info, path):
    print(f'文件: {path}')
    print('-' * 56)
    for c in info['chunks']:
        print(f'  {c['type']:<6} len={c['length']:<8} CRC={'OK' if c['crc_ok'] else 'BAD'}')
    print('-' * 56)
    if info['ihdr']:
        i = info['ihdr']
        ct = {0: '灰度', 2: 'RGB', 3: '索引', 4: '灰度+Alpha', 6: 'RGBA'}.get(i['color_type'])
        print(f'IHDR : {i['width']}x{i['height']}  位深={i['bit_depth']}  颜色类型={i['color_type']}({ct})  隔行={i['interlace']}')
    for k, v in info['texts'].items():
        print(f'tEXt : {k} = {v}')
    if info['phys']:
        p = info['phys']
        print(f'pHYs : {p['ppu_x']}x{p['ppu_y']} px/m  unit={p['unit']}  ≈ {p['dpi']} DPI')
    if info['pos']:
        p = info['pos']
        print(f'坐标 : x={p['x']} y={p['y']} w={p['w']} h={p['h']}')
    if info['pixels_ok']:
        got, exp, ok = info['pixels_ok']
        print(f'IDAT : 解压 {got} / 预期 {exp} 字节 ({'OK' if ok else '不匹配'})')
    print(f'CRC  : {'全部正确' if info['crc_ok'] else '存在错误'}')


def pixel_rows(path):
    '''用 pypng 解码像素，返回 (width, height, planes, rows)。'''
    r = png.Reader(path)
    w, h, rows, meta = r.read()
    return w, h, meta['planes'], [bytes(row) for row in rows]


def repack(path, xy):
    '''用 pngmeta 修改 comment 坐标并原地回封。w/h 自动取 IHDR。'''
    meta = PngMeta(path)
    r = png.Reader(path)
    r.preamble()
    w, h = r.width, r.height

    base = [0, 0, w, h]
    old = meta.get('comment', '')
    parts = old.split(',')
    if len(parts) == 5 and parts[0] == 'pos':
        try:
            base = [int(v) for v in parts[1:]]
        except ValueError:
            pass
    base[0], base[1] = int(xy[0]), int(xy[1])
    base[2], base[3] = w, h  # w/h 始终以图片自身为准
    meta.set('comment', 'pos,' + ','.join(str(v) for v in base))
    meta.save()  # filename=None → 原地覆盖，自动重算 tEXt 的 CRC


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
    parser = argparse.ArgumentParser(description='PNG 坐标信息提取与回封（pypng + pngmeta）')
    parser.add_argument('png', help='PNG 文件路径')

    # -info 和 -xy 只能选其一
    mutex = parser.add_mutually_exclusive_group(required=True)
    mutex.add_argument('-info', action='store_true', help='解析并打印 PNG 结构与坐标')
    mutex.add_argument('-xy', type=_xy, help='只给 x,y，w/h 自动从 IHDR 读取，例如 0,0')

    args = parser.parse_args()

    if args.info:
        print_info(parse_info(args.png), args.png) # 打印信息
        return

    repack(args.png, args.xy)
    print(f'已回封: {args.png}')
    print_info(parse_info(args.png), args.png) # 打印信息


if __name__ == '__main__':
    main()
