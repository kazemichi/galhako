'''
Name: ExHIBIT 引擎 gyu 处理工具
Reference: https://github.com/JamesYuuu/merge_gyu_ev
Dependencies: 运行 bat 安装
Usage: 将游戏 /rld 文件夹里的 def.rld 文件和 /res/g 里的 ev 文件夹放到当前路径下运行
'''

import sys
from pathlib import Path

# 以脚本所在目录为基准
BASE = Path(__file__).resolve().parent
sys.path.append(str(BASE / 'libs'))

import argparse
import subprocess

from PIL import Image
from tqdm import tqdm

# 路径
FIXIPGYU_PATH = BASE / 'tools' / 'fixipgyu.exe'
GYU2BMP_PATH = BASE / 'tools' / 'gyu2bmp.exe'
DEF_RLD_PATH = BASE / 'def.rld'

EV_DIR = BASE / 'ev'
DIFF_OUT_DIR = BASE / 'DIFF_OUT'

# 末尾连续 0 字节不超过该值时，不认为是差分数据
MIN_TRAILING_ZEROS = 3

def f_existence(path: Path) -> bool:
    '''
    检查路径是否存在，不存在则打印提示

    :param path: 路径
    :return: bool
    '''
    p = Path(path)
    if p.exists():
        return True

    print(f'❌ 文件 {p.relative_to(BASE)} 不存在')
    return False


def iter_gyu_files():
    '''遍历 ev 下所有子目录中的 .gyu 文件'''
    if not f_existence(EV_DIR):
        return
    folders = [p for p in EV_DIR.iterdir() if p.is_dir()]
    for folder in tqdm(folders):
        for file in sorted(folder.iterdir()):
            if file.is_file() and file.suffix == '.gyu':
                yield folder, file


def run_exe(exe: Path, args, cwd=None) -> bool:
    '''
    调用外部 exe，失败时打印原因并返回 False

    :param exe: 可执行文件路径
    :param args: 参数列表
    :param cwd: 工作目录
    :return: bool
    '''
    try:
        subprocess.run(
            [str(exe), *map(str, args)],
            cwd=cwd,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
            capture_output=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        detail = e.stderr.decode('utf-8', errors='replace').strip() if e.stderr else str(e)
        print(f'❌ {exe.name} 执行失败：{detail}')
    except FileNotFoundError:
        print(f'❌ 找不到可执行文件 {exe}')
    return False


def fix_gyu_key():
    '''修复 gyu 文件被擦除的 key'''
    if f_existence(FIXIPGYU_PATH) and f_existence(DEF_RLD_PATH) and f_existence(EV_DIR):
        run_exe(FIXIPGYU_PATH, [DEF_RLD_PATH])


def gyu_to_bmp():
    '''调用 gyu2bmp.exe 将 gyu 文件转换为 bmp 文件'''
    if not f_existence(GYU2BMP_PATH):
        return
    for _, file in iter_gyu_files():
        run_exe(GYU2BMP_PATH, [file], cwd=EV_DIR)


def merge_diff():
    '''合并 gyu 文件'''
    if not f_existence(EV_DIR):
        return
    DIFF_OUT_DIR.mkdir(parents=True, exist_ok=True)

    for _, gyu_file in iter_gyu_files():
        bmp_file = gyu_file.with_suffix('.bmp')
        gyu_data = gyu_file.read_bytes()

        # 反向找最后一个非 0 字节
        num = len(gyu_data) - 1
        while num >= 0 and gyu_data[num] == 0:
            num -= 1
        # 全部都是 0，或者末尾 0 太少，不是差分 → 跳过当前文件
        if num < 0 or (len(gyu_data) - num - 1) <= MIN_TRAILING_ZEROS:
            continue

        # 继续往前找分隔的 0 字节
        current_num = num
        while current_num >= 0 and gyu_data[current_num] != 0:
            current_num -= 1
        if current_num < 0:
            continue

        coord_bytes = gyu_data[current_num:num + 1]
        try:
            location = coord_bytes.decode('utf-8').split(',')
        except UnicodeDecodeError:
            continue

        # 至少需要 底图名 + x + y 三段，防止 location[1]/[2] 越界
        if len(location) < 3:
            continue
        try:
            coord = (int(location[1]), int(location[2]))
        except ValueError:
            continue

        name_part = location[0]  # 底图文件名，不包含 .gyu 的纯数字
        sub_dir = name_part[:-2]  # 按命名约定，数字文件名末两位之前为所属子目录
        base_bmp = EV_DIR / sub_dir / f'{name_part}.bmp'
        if not f_existence(base_bmp) or not f_existence(bmp_file):
            continue

        # 保留 ev/子目录 的相对结构，并逐层创建输出目录
        out_file = DIFF_OUT_DIR / bmp_file.relative_to(EV_DIR)
        out_file = out_file.with_suffix('.png')
        out_file.parent.mkdir(parents=True, exist_ok=True)

        with Image.open(base_bmp) as bg, Image.open(bmp_file) as diff:
            bg.paste(diff, coord, mask=diff)
            bg.save(out_file, format='PNG', optimize=True)
        print(f'✅ 已合并 {gyu_file.name} -> {out_file}')


def delete_gyu():
    '''删除 /ev 里的 gyu 文件'''
    for _, file in iter_gyu_files():
        file.unlink()


# CLI 输入参数
def arg_parser():
    parser = argparse.ArgumentParser(description='ExHIBIT 引擎 gyu 处理工具')
    parser.add_argument('-f', '--fix', action='store_true', help='调用 fixipgyu.exe 修复 gyu 被擦除的 key')
    parser.add_argument('-g', '--gyu2bmp', action='store_true', help='调用 gyu2bmp.exe 将 gyu 文件转换为 bmp 文件')
    parser.add_argument('-m', '--merge', action='store_true', help='合并 bmp 差分图片')
    parser.add_argument('-d', '--delete', action='store_true', help='删除 /ev 下的 gyu 文件')
    return parser


def main():
    parser = arg_parser()

    # 不带任何参数时输出帮助
    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(0)

    args = parser.parse_args()

    if args.fix:
        print('开始执行 fix...')
        fix_gyu_key()
    elif args.gyu2bmp:
        print('开始执行 gyu2bmp...')
        gyu_to_bmp()
    elif args.merge:
        print('开始执行 merge...')
        merge_diff()
    elif args.delete:
        print('开始执行 delete...')
        delete_gyu()


if __name__ == '__main__':
    main()