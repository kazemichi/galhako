#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 PNG / BMP 封回 ExHIBIT .gyu，保留原 GYU 的头部参数与差分尾巴。

用法示例：
    # 用原 gyu 作参考（保留 key、差分坐标/底图尾巴）
    python gyu_pack.py 123.bmp -r 123.gyu -o 123_patched.gyu

    # 批量：搭配 gyu_extract.py 生成的清单，自动找到对应的原 gyu
    python gyu_extract.py ./res/g/ev -o info.json
    python gyu_pack.py ./res/g/ev --manifest info.json -r

    # 没有原 gyu，直接生成（24bpp / LZSS / 不加密）
    python gyu_pack.py edited.png -o new.gyu

    # 使用未压缩模式（体积大，兼容性以目标游戏为准）
    python gyu_pack.py edited.png --method raw -o new.gyu
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gyu_common import (NO_KEY, read_gyu, read_image, pack_gyu_pixels,
                        unpack_gyu_pixels, rgb_to_palette_indices)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


def iter_images(paths, recursive):
    for p in paths:
        if os.path.isfile(p):
            if os.path.splitext(p)[1].lower() in (".png", ".bmp"):
                yield os.path.abspath(p)
            else:
                print("[跳过] 仅支持 png/bmp: %s" % p)
        elif os.path.isdir(p):
            for root, _, files in os.walk(p) if recursive else [(p, [], os.listdir(p))]:
                for name in sorted(files):
                    if os.path.splitext(name)[1].lower() in (".png", ".bmp"):
                        yield os.path.abspath(os.path.join(root, name))
        else:
            print("[跳过] 找不到路径: %s" % p)


def parse_key(text, ref):
    if text == "keep":
        if ref is None:
            return NO_KEY, "无参考文件，使用 0xFFFFFFFF"
        if ref.key == 0:
            return NO_KEY, "原 gyu key 为 0（可能被擦除），改用 0xFFFFFFFF"
        return ref.key, "沿用原 gyu"
    if text == "none":
        return NO_KEY, "不加密"
    try:
        return int(text, 16) & 0xFFFFFFFF, "命令行指定"
    except ValueError:
        raise SystemExit("--key 只接受 keep / none / 十六进制数，收到: %s" % text)


def main():
    ap = argparse.ArgumentParser(description="PNG/BMP → GYU（保留差分信息）")
    ap.add_argument("images", nargs="+", help="png/bmp 文件或目录")
    ap.add_argument("-r", "--ref", nargs="?", const="-r",
                    help="参考 gyu；批量模式可直接写 -r 表示按清单/同名自动查找")
    ap.add_argument("--manifest", help="gyu_extract.py 生成的 JSON 清单")
    ap.add_argument("-o", "--out", help="输出 gyu（仅单个输入时可用）")
    ap.add_argument("--outdir", help="批量输出目录")
    ap.add_argument("--suffix", default=None, help="批量输出后缀，默认 _new（有参考 gyu 时）")
    ap.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的文件")
    ap.add_argument("--key", default="keep", help="keep / none / 十六进制，默认 keep")
    ap.add_argument("--alpha", default="auto", choices=["auto", "8bit", "4bit", "drop"],
                    help="alpha 平面精度，默认 auto（跟随参考 gyu）")
    ap.add_argument("--alpha-location", default="auto", choices=["auto", "plane", "color"],
                    help="alpha 存放位置；auto 跟随参考 gyu，color=32bpp 第 4 字节")
    ap.add_argument("--bpp", default="auto", choices=["auto", "8", "24", "32"],
                    help="颜色位深，默认 auto（沿用参考 gyu）")
    ap.add_argument("--method", default="lzss", choices=["lzss", "raw"], help="压缩方式")
    ap.add_argument("--check", action="store_true", help="写完后自行解码校验")
    ap.add_argument("--recursive", action="store_true", help="递归扫描目录")
    args = ap.parse_args()

    manifest = []
    if args.manifest:
        with open(args.manifest, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    by_image = {}
    for rec in manifest:
        if rec.get("bmp_path"):
            by_image[os.path.abspath(rec["bmp_path"])] = rec
        if rec.get("gyu_path"):
            by_image[os.path.abspath(rec["gyu_path"])] = rec

    images = list(dict.fromkeys(iter_images(args.images, args.recursive)))
    if not images:
        sys.exit("没有找到可处理的 png/bmp")
    if args.out and len(images) != 1:
        sys.exit("-o 只能用于单个输入文件")

    for image in images:
        # 确定参考 gyu
        ref_path = None
        if args.ref and args.ref != "-r":
            ref_path = os.path.abspath(args.ref)
        elif args.ref == "-r" or args.manifest:
            rec = by_image.get(image)
            if rec:
                ref_path = rec.get("gyu_path")
            if not ref_path:
                sibling = os.path.splitext(image)[0] + ".gyu"
                if os.path.isfile(sibling):
                    ref_path = sibling
        else:
            sibling = os.path.splitext(image)[0] + ".gyu"
            if os.path.isfile(sibling):
                ref_path = sibling

        ref = None
        if ref_path and os.path.isfile(ref_path):
            ref = read_gyu(ref_path)
        elif ref_path:
            print("[警告] 参考 gyu 不存在: %s" % ref_path)

        width, height, rgb, alpha = read_image(image)
        if ref and (ref.width, ref.height) != (width, height):
            sys.exit("尺寸不一致: %s (%dx%d) vs %s (%dx%d)" %
                     (image, width, height, ref_path, ref.width, ref.height))

        # 位深与 alpha 位置：默认完全沿用参考 gyu，避免透明像素丢失
        bpp = ref.bpp if ref and args.bpp == "auto" else (24 if args.bpp == "auto" else int(args.bpp))
        alpha_in_color = (ref.alpha_in_color if ref else False)
        if args.alpha_location == "color":
            alpha_in_color = True
        elif args.alpha_location == "plane":
            alpha_in_color = False
        if alpha_in_color:
            bpp = 32

        need_alpha = alpha_in_color or (ref and ref.has_alpha) or args.alpha in ("8bit", "4bit")
        if args.alpha == "drop" and not alpha_in_color:
            alpha = None
        elif alpha is None and need_alpha:
            alpha = bytes([255]) * (width * height)
            print("[提示] 图片无 alpha，已填充为不透明: %s" % image)

        key, key_desc = parse_key(args.key, ref)
        flags = ref.flags if ref else None
        if args.alpha in ("8bit", "4bit"):
            use_8bit_alpha = args.alpha == "8bit"
        else:
            use_8bit_alpha = None  # 跟随 flags bit1

        palette = ref.palette if bpp == 8 else None
        payload, out_flags = pack_gyu_pixels(
            width, height, rgb, alpha, flags=flags,
            key=key, use_8bit_alpha=use_8bit_alpha, method=args.method,
            bpp=bpp, palette=palette, alpha_in_color=alpha_in_color)

        # 保留差分尾巴
        tail = ref.trailer if ref else b""
        payload += tail

        # 输出路径
        if args.out:
            out_path = os.path.abspath(args.out)
        else:
            outdir = os.path.abspath(args.outdir) if args.outdir else os.path.dirname(image)
            suffix = args.suffix if args.suffix is not None else ("_new" if ref else "")
            out_path = os.path.join(outdir, os.path.splitext(os.path.basename(image))[0] + suffix + ".gyu")
            if ref and out_path == os.path.abspath(ref.path) and not args.overwrite:
                out_path = os.path.splitext(out_path)[0] + "_new.gyu"
        if os.path.exists(out_path) and not args.overwrite:
            sys.exit("输出已存在（加 --overwrite 覆盖）: %s" % out_path)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(payload)

        # 结果汇报
        check_msg = ""
        if args.check:
            info = read_gyu(out_path)
            w2, h2, rgb2, a2 = unpack_gyu_pixels(info)
            expect_rgb = rgb
            if bpp == 8 and palette:
                idx = rgb_to_palette_indices(rgb, palette)
                expect_rgb = b"".join(bytes((palette[i * 4 + 2], palette[i * 4 + 1],
                                             palette[i * 4])) for i in idx)
            expect_alpha = alpha
            if (alpha is not None and not alpha_in_color and not (out_flags & 2)):
                expect_alpha = bytes((v >> 4) * 16 for v in alpha)
            ok = ((w2, h2) == (width, height) and rgb2 == expect_rgb and
                  (a2 == expect_alpha if alpha is not None else a2 is None))
            check_msg = "  校验=%s" % ("通过" if ok else "失败")
        print("-" * 68)
        print("输入图片 : %s" % image)
        print("参考 GYU : %s" % (ref_path or "无"))
        print("输出 GYU : %s (%d 字节)%s" % (out_path, len(payload), check_msg))
        print("尺寸     : %d x %d  bpp=%d  mode=%s  flags=0x%04X  key=0x%08X (%s)" %
              (width, height, bpp, "0x0100" if args.method == "raw" else "0x0400",
               out_flags, key, key_desc))
        if bpp == 8:
            print("调色板   : %d 色（沿用原 GYU）" % (palette and len(palette) // 4 or 0))
        print("alpha    : %s" % (
            "无" if alpha is None else
            ("颜色第4字节(8bit)" if alpha_in_color else ("平面 8bit" if out_flags & 2 else "平面 4bit"))))
        if tail:
            print("差分尾巴 : 已保留 %d 字节" % len(tail))
            if ref.is_differential:
                print("  底图   : %s" % ref.base_ref)
                print("  坐标   : (%s, %s)" % (ref.diff_x, ref.diff_y))
        else:
            print("差分尾巴 : 无（原文件非差分）")


if __name__ == "__main__":
    main()
