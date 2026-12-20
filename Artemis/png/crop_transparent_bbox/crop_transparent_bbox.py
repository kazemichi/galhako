'''按非透明像素的外接矩形裁剪 PNG，并输出左上角坐标和尺寸'''

import argparse
import sys
from pathlib import Path

sys.path.append(r'./libs')

from PIL import Image


def crop_to_content(image: Image.Image) -> tuple:
    '''
    裁剪掉透明边缘，只保留有内容的部分

    :param image: PIL.Image 对象
    :return: (cropped_rgba_image, bbox(left, top, right, bottom))
    '''
    # 没有透明通道，无需裁剪
    if image.mode not in ('RGBA', 'LA') and 'transparency' not in image.info:
        bbox = (0, 0, image.width, image.height)
        return image.copy(), bbox

    rgba = image.convert('RGBA')
    alpha = rgba.getchannel('A')
    bbox = alpha.getbbox()

    if bbox is None:
        return None, None

    cropped = rgba.crop(bbox)
    return cropped, bbox


def main() -> None:
    parser = argparse.ArgumentParser(description='按非透明像素的外接矩形裁剪 PNG，并输出左上角坐标和尺寸')
    parser.add_argument('png', type=Path, help='PNG 文件路径')
    args = parser.parse_args()
    png_path: Path = args.png

    # 格式校验
    if png_path.suffix.lower() != '.png':
        print('❌请输入正确的 PNG 文件路径！')
        return

    with Image.open(png_path) as img:
        cropped, bbox = crop_to_content(img)

    if cropped is None:
        print('❌图片完全透明（或所有像素 alpha 均未超过阈值），没有可裁剪的内容。')
        return

    # 从 bbox 获取左上角坐标和尺寸
    left, top, right, bottom = bbox
    width, height = right - left, bottom - top

    cropped.save(png_path, format='PNG')
    print(f'✅已覆盖保存裁剪结果: {png_path}')

    print(f'外接矩形 bbox (left, top, right, bottom): {bbox}')
    print(f'左上角坐标 (x, y): ({left}, {top})')
    print(f'裁剪尺寸 (w, h): ({width}, {height})')


if __name__ == '__main__':
    main()
