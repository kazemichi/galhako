#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调用 gyu2bmp.exe 提取 GYU，并同时输出差分信息清单。

用法示例：
    python gyu_extract.py .                       # 提取当前目录下所有 .gyu
    python gyu_extract.py 123.gyu -o info.json   # 只处理一个文件
    python gyu_extract.py ./res/g/ev -r --csv info.csv
    python gyu_extract.py . --no-extract          # 只看信息，不调用 gyu2bmp

每条记录包含：gyu 路径、输出 bmp 路径、宽高、位深、flags/mode/key、
是否差分、底图文件名、差分左上角坐标、尾部原文等。
结果默认写到 gyu_manifest.json，供 gyu_pack.py 封回时复用。
"""

import argparse
import csv
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gyu_common import read_gyu

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


def iter_gyu(paths, recursive):
    for p in paths:
        if os.path.isfile(p):
            if p.lower().endswith(".gyu"):
                yield os.path.abspath(p)
        elif os.path.isdir(p):
            if recursive:
                for root, _, files in os.walk(p):
                    for name in files:
                        if name.lower().endswith(".gyu"):
                            yield os.path.abspath(os.path.join(root, name))
            else:
                for name in sorted(os.listdir(p)):
                    full = os.path.join(p, name)
                    if os.path.isfile(full) and name.lower().endswith(".gyu"):
                        yield os.path.abspath(full)
        else:
            print("[跳过] 找不到路径: %s" % p)


def unique(iterable):
    seen = set()
    for x in iterable:
        if x not in seen:
            seen.add(x)
            yield x


def main():
    ap = argparse.ArgumentParser(description="提取 GYU→BMP 并输出差分/坐标等元数据")
    ap.add_argument("paths", nargs="*", default=["."], help="gyu 文件或目录")
    ap.add_argument("-e", "--exe", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "gyu2bmp.exe"),
                    help="gyu2bmp.exe 路径")
    ap.add_argument("-o", "--manifest", default="gyu_manifest.json", help="JSON 清单输出路径")
    ap.add_argument("--csv", help="额外输出 CSV 清单")
    ap.add_argument("-r", "--recursive", action="store_true", help="递归扫描子目录")
    ap.add_argument("--no-extract", action="store_true", help="只解析信息，不调用 gyu2bmp.exe")
    args = ap.parse_args()

    records = []
    for gyu_path in unique(iter_gyu(args.paths, args.recursive)):
        try:
            info = read_gyu(gyu_path)
        except Exception as exc:
            print("[错误] %s: %s" % (gyu_path, exc))
            continue
        rec = info.summary()
        bmp_path = os.path.splitext(gyu_path)[0] + ".bmp"
        rec["bmp_path"] = bmp_path
        rec["extract_ok"] = False

        if not args.no_extract:
            exe = os.path.abspath(args.exe)
            if not os.path.isfile(exe):
                print("[错误] 找不到 gyu2bmp.exe: %s" % exe)
                sys.exit(2)
            try:
                proc = subprocess.run([exe, gyu_path], cwd=os.path.dirname(gyu_path),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                rec["extract_ok"] = (proc.returncode == 0 and os.path.isfile(bmp_path))
                if proc.returncode != 0:
                    print("[警告] gyu2bmp 返回 %d: %s" % (proc.returncode, gyu_path))
            except Exception as exc:
                print("[错误] 调用 gyu2bmp 失败 %s: %s" % (gyu_path, exc))

        print("-" * 68)
        print("GYU 路径 : %s" % gyu_path)
        print("输出 BMP : %s%s" % (bmp_path, "" if rec["extract_ok"] or args.no_extract else "  (未生成)"))
        print("尺寸     : %d x %d  (bpp=%d, 调色板=%d)" % (info.width, info.height, info.bpp, info.pal_num))
        print("格式     : flags=%s mode=%s key=%s data=%d alpha=%d" %
              (rec["flags"], rec["mode"], rec["key"], info.data_size, info.alpha_size))
        print("alpha    : %s" % rec["alpha_location"])
        print("是否差分 : %s" % ("是" if info.is_differential else "否"))
        if info.is_differential:
            print("  底图   : %s" % (os.path.join(info.base_dir, info.base_file + ".bmp")
                                     if info.base_dir and info.base_file else info.base_ref))
            print("  原引用 : %s" % info.base_ref)
            print("  覆盖坐标: (x=%s, y=%s)" % (info.diff_x, info.diff_y))
            print("  差分尺寸: %d x %d" % (info.width, info.height))
            print("  尾巴原文: %r" % info.trailer_text)
        records.append(rec)

    # 写清单
    if args.manifest:
        with open(args.manifest, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
        print("\n已写出 JSON 清单: %s (%d 条)" % (os.path.abspath(args.manifest), len(records)))
    if args.csv:
        keys = ["gyu_path", "bmp_path", "width", "height", "bpp", "flags", "mode",
                "key", "alpha_location", "is_differential", "base_ref", "base_file", "base_dir",
                "diff_x", "diff_y", "trailer_text", "trailing_zeros", "extract_ok"]
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            w.writerows(records)
        print("已写出 CSV 清单: %s" % os.path.abspath(args.csv))


if __name__ == "__main__":
    main()
