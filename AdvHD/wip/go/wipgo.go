// wipgo — WIP (WillPlus Image Pack) 高速解包/封包器，纯 Go 标准库实现。
//
// 用法:
//   wipgo info <file.wip>
//   wipgo unpack <file.wip> [-o pattern] [--mask <file.msk>]
//   wipgo pack <png...> -o <out.wip> [--depth 8|24] [--level 1..9] [--mask ...]
//   wipgo bench <file.wip> [-n 20]
//
// pattern 可用 {index} (两位序号) 与 {offset} (XxY)。默认 `<基名>_{index}.png`。
package main

import (
	"encoding/binary"
	"fmt"
	"image"
	"image/color"
	"image/png"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	headerSize    = 8
	objHeaderSize = 24
	paletteSize   = 1024
	windowSize    = 4096
	windowMask    = windowSize - 1
)

// lzssDecompress 解压 WIP 的 LZSS 流（大端指令、低位在先的标志字节、0x0000 为 EOS）。
func lzssDecompress(data []byte) ([]byte, error) {
	out := make([]byte, 0, len(data)*3/2)
	var w [windowSize]byte
	wptr := 1
	p := 0
	n := len(data)
	for p < n {
		flags := data[p]
		p++
		for i := 0; i < 8; i++ {
			if flags&1 != 0 {
				if p >= n {
					return nil, fmt.Errorf("lzss: 字面量处意外结束")
				}
				b := data[p]
				p++
				out = append(out, b)
				w[wptr] = b
				wptr = (wptr + 1) & windowMask
			} else {
				if p+1 >= n {
					return nil, fmt.Errorf("lzss: 回看指令处意外结束")
				}
				inst := int(data[p])<<8 | int(data[p+1])
				p += 2
				if inst == 0 {
					return out, nil
				}
				src := (inst >> 4) & 0x0fff
				length := (inst & 0x0f) + 2
				// 逐字节推进：src 与 wptr 同模 4096，重叠时自然读到刚写入的新字节。
				for j := 0; j < length; j++ {
					b := w[src]
					out = append(out, b)
					w[wptr] = b
					wptr = (wptr + 1) & windowMask
					src = (src + 1) & windowMask
				}
			}
			flags >>= 1
		}
	}
	return nil, fmt.Errorf("lzss: 缺少 EOS 结束标记")
}

type wipObject struct {
	width, height uint32
	posX, posY    uint32
	unk, size     uint32
	palette       []byte
	pixels        []byte
}

type wipFile struct {
	count   int
	depth   uint16
	objects []wipObject
}

func readWip(path string) (*wipFile, error) {
	blob, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(blob) < headerSize || string(blob[:4]) != "WIPF" {
		return nil, fmt.Errorf("%s: 不是 WIPF 文件", path)
	}
	count := int(binary.LittleEndian.Uint16(blob[4:6]))
	depth := binary.LittleEndian.Uint16(blob[6:8])
	if len(blob) < headerSize+objHeaderSize*count {
		return nil, fmt.Errorf("%s: 头部被截断", path)
	}
	wf := &wipFile{count: count, depth: depth}
	for i := 0; i < count; i++ {
		off := headerSize + i*objHeaderSize
		wf.objects = append(wf.objects, wipObject{
			width:  binary.LittleEndian.Uint32(blob[off : off+4]),
			height: binary.LittleEndian.Uint32(blob[off+4 : off+8]),
			posX:   binary.LittleEndian.Uint32(blob[off+8 : off+12]),
			posY:   binary.LittleEndian.Uint32(blob[off+12 : off+16]),
			unk:    binary.LittleEndian.Uint32(blob[off+16 : off+20]),
			size:   binary.LittleEndian.Uint32(blob[off+20 : off+24]),
		})
	}
	pos := headerSize + objHeaderSize*count
	for i := range wf.objects {
		o := &wf.objects[i]
		if depth == 8 {
			if pos+paletteSize > len(blob) {
				return nil, fmt.Errorf("对象 %d: 调色板被截断", i)
			}
			o.palette = append([]byte(nil), blob[pos:pos+paletteSize]...)
			pos += paletteSize
		}
		if pos+int(o.size) > len(blob) {
			return nil, fmt.Errorf("对象 %d: 压缩数据被截断", i)
		}
		pixels, err := lzssDecompress(blob[pos : pos+int(o.size)])
		if err != nil {
			return nil, fmt.Errorf("对象 %d: %w", i, err)
		}
		pos += int(o.size)
		want := int(o.width) * int(o.height) * int(depth / 8)
		if len(pixels) != want {
			return nil, fmt.Errorf("对象 %d: 解压后 %d 字节，期望 %d", i, len(pixels), want)
		}
		o.pixels = pixels
	}
	return wf, nil
}

func planesToRGB(pixels []byte, count int) []byte {
	rgb := make([]byte, count*3)
	b, g, r := pixels[:count], pixels[count:2*count], pixels[2*count:]
	for i := 0; i < count; i++ {
		rgb[i*3] = r[i]
		rgb[i*3+1] = g[i]
		rgb[i*3+2] = b[i]
	}
	return rgb
}

func indexToRGB(indices []byte, palette []byte) []byte {
	rgb := make([]byte, len(indices)*3)
	for i, idx := range indices {
		off := int(idx) * 4
		rgb[i*3] = palette[off]
		rgb[i*3+1] = palette[off+1]
		rgb[i*3+2] = palette[off+2]
	}
	return rgb
}

func maskAlpha(maskFile string, idx, w, h int) ([]byte, error) {
	mf, err := readWip(maskFile)
	if err != nil {
		return nil, err
	}
	if idx >= len(mf.objects) {
		return nil, fmt.Errorf("掩码对象数不足")
	}
	o := mf.objects[idx]
	pixels := o.pixels
	if mf.depth == 8 {
		pixels = indexToRGB(o.pixels, o.palette)
		count := len(o.pixels)
		b, g, r := pixels[:count*3:3], pixels[1:count*3:3], pixels[2:count*3:3]
		alpha := make([]byte, count)
		for i := 0; i < count; i++ {
			alpha[i] = byte((int(r[i])*299 + int(g[i])*587 + int(b[i])*114) / 1000)
		}
		return alpha, nil
	}
	count := w * h
	b, g, r := pixels[:count], pixels[count:2*count], pixels[2*count:]
	alpha := make([]byte, count)
	for i := 0; i < count; i++ {
		alpha[i] = byte((int(r[i])*299 + int(g[i])*587 + int(b[i])*114) / 1000)
	}
	return alpha, nil
}

func writePNG(path string, img image.Image) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	enc := png.Encoder{CompressionLevel: png.BestSpeed}
	return enc.Encode(f, img)
}

func rgbToImage(w, h int, rgb []byte, alpha []byte) image.Image {
	// 用 NRGBA（非预乘 alpha）：image.RGBA 会在 alpha 较小时丢失 RGB 精度，
	// 与 Python 版逐字节一致的语义是非预乘。
	img := image.NewNRGBA(image.Rect(0, 0, w, h))
	if alpha == nil {
		for i := 0; i < w*h; i++ {
			img.SetNRGBA(i%w, i/w, color.NRGBA{rgb[i*3], rgb[i*3+1], rgb[i*3+2], 255})
		}
	} else {
		for i := 0; i < w*h; i++ {
			img.SetNRGBA(i%w, i/w, color.NRGBA{rgb[i*3], rgb[i*3+1], rgb[i*3+2], alpha[i]})
		}
	}
	return img
}

func outputPath(pattern string, idx int, posX, posY uint32) string {
	// 兼容 Python 版：`{index}` 是纯数字，`{index:02d}` 是两位补零。
	s := strings.ReplaceAll(pattern, "{index:02d}", fmt.Sprintf("%02d", idx))
	s = strings.ReplaceAll(s, "{index}", fmt.Sprintf("%d", idx))
	s = strings.ReplaceAll(s, "{offset}", fmt.Sprintf("%dx%d", posX, posY))
	return s
}

func usage() {
	fmt.Println(`wipgo — WIP 高速解包/封包器
用法:
  wipgo info <file.wip>
  wipgo unpack <file.wip> [-o pattern] [--mask <file.msk>]
  wipgo pack <png...> -o <out.wip> [--depth 8|24] [--level 1..9] [--jobs N]
  wipgo bench <file.wip> [-n 20]
  wipgo benchpack <file.wip> [-n 5] [-cands 32]`)
}

func cmdInfo(path string) {
	blob, err := os.ReadFile(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	count := binary.LittleEndian.Uint16(blob[4:6])
	depth := binary.LittleEndian.Uint16(blob[6:8])
	fmt.Printf("文件: %s\n对象数: %d\n位深: %d\n", path, count, depth)
	for i := 0; i < int(count); i++ {
		off := headerSize + i*objHeaderSize
		w := binary.LittleEndian.Uint32(blob[off : off+4])
		h := binary.LittleEndian.Uint32(blob[off+4 : off+8])
		x := binary.LittleEndian.Uint32(blob[off+8 : off+12])
		y := binary.LittleEndian.Uint32(blob[off+12 : off+16])
		u := binary.LittleEndian.Uint32(blob[off+16 : off+20])
		s := binary.LittleEndian.Uint32(blob[off+20 : off+24])
		fmt.Printf("  #%d: %dx%d pos=(%d,%d) unk=%d size=%d\n", i, w, h, x, y, u, s)
	}
}

func cmdUnpack(path, pattern, maskFile string) {
	wf, err := readWip(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	if pattern == "" {
		base := strings.TrimSuffix(path, filepath.Ext(path))
		pattern = base + "_{index}.png"
	}
	for i, o := range wf.objects {
		w, h := int(o.width), int(o.height)
		count := w * h
		var rgb []byte
		var pal color.Palette
		if wf.depth == 8 {
			rgb = indexToRGB(o.pixels, o.palette)
			pal = make(color.Palette, 256)
			for k := 0; k < 256; k++ {
				off := k * 4
				pal[k] = color.RGBA{o.palette[off], o.palette[off+1], o.palette[off+2], o.palette[off+3]}
			}
		} else {
			rgb = planesToRGB(o.pixels, count)
		}
		out := outputPath(pattern, i, o.posX, o.posY)
		if maskFile != "" {
			alpha, err := maskAlpha(maskFile, i, w, h)
			if err != nil {
				fmt.Fprintln(os.Stderr, "错误:", err)
				os.Exit(1)
			}
			if err := writePNG(out, rgbToImage(w, h, rgb, alpha)); err != nil {
				fmt.Fprintln(os.Stderr, "错误:", err)
				os.Exit(1)
			}
		} else if wf.depth == 8 {
			img := image.NewPaletted(image.Rect(0, 0, w, h), pal)
			copy(img.Pix, o.pixels)
			if err := writePNG(out, img); err != nil {
				fmt.Fprintln(os.Stderr, "错误:", err)
				os.Exit(1)
			}
		} else {
			if err := writePNG(out, rgbToImage(w, h, rgb, nil)); err != nil {
				fmt.Fprintln(os.Stderr, "错误:", err)
				os.Exit(1)
			}
		}
		fmt.Printf("写出 %s (%dx%d, pos=(%d,%d))\n", out, w, h, o.posX, o.posY)
	}
}

func cmdBench(path string, n int) {
	blob, err := os.ReadFile(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	count := int(binary.LittleEndian.Uint16(blob[4:6]))
	depth := binary.LittleEndian.Uint16(blob[6:8])
	pos := headerSize + objHeaderSize*count
	total := 0
	for i := 0; i < count; i++ {
		off := headerSize + i*objHeaderSize
		size := int(binary.LittleEndian.Uint32(blob[off+20 : off+24]))
		if depth == 8 {
			pos += paletteSize
		}
		total += size
		pos += size
	}
	// 取第一个对象的压缩流做反复解压
	size := int(binary.LittleEndian.Uint32(blob[headerSize+20 : headerSize+24]))
	start := headerSize + objHeaderSize*count
	if depth == 8 {
		start += paletteSize
	}
	comp := blob[start : start+size]
	if _, err := lzssDecompress(comp); err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	t0 := time.Now()
	for i := 0; i < n; i++ {
		lzssDecompress(comp)
	}
	elapsed := time.Since(t0)
	fmt.Printf("对象压缩流 %d 字节 × %d 次: 平均 %.2f ms/次 (总 %.1f ms)\n",
		size, n, float64(elapsed.Microseconds())/float64(n)/1000, float64(elapsed.Milliseconds()))
}

// parseArgs 手动解析选项，兼容「文件在前、选项在后」与「选项在前、文件在后」两种写法。
// flags 中每个键带一个值；返回位置参数与选项表。
func parseArgs(args []string, flags ...string) ([]string, map[string]string) {
	opts := make(map[string]string, len(flags))
	known := make(map[string]bool, len(flags)*2)
	for _, f := range flags {
		known["-"+f] = true
		known["--"+f] = true
	}
	positional := []string{}
	for i := 0; i < len(args); i++ {
		a := args[i]
		if known[a] && i+1 < len(args) {
			key := strings.TrimLeft(a, "-")
			opts[key] = args[i+1]
			i++
		} else {
			positional = append(positional, a)
		}
	}
	return positional, opts
}

func main() {
	if len(os.Args) < 2 {
		usage()
		return
	}
	switch os.Args[1] {
	case "info":
		if len(os.Args) < 3 {
			usage()
			return
		}
		cmdInfo(os.Args[2])
	case "unpack":
		pos, opts := parseArgs(os.Args[2:], "o", "mask")
		if len(pos) < 1 {
			usage()
			return
		}
		cmdUnpack(pos[0], opts["o"], opts["mask"])
	case "pack":
		cmdPack(os.Args[2:])
	case "benchpack":
		pos, opts := parseArgs(os.Args[2:], "n", "cands")
		if len(pos) < 1 {
			fmt.Println("用法: wipgo benchpack <file.wip> [-n 5] [-cands 32]")
			return
		}
		n, cands := 5, 32
		if s, ok := opts["n"]; ok {
			fmt.Sscanf(s, "%d", &n)
		}
		if s, ok := opts["cands"]; ok {
			fmt.Sscanf(s, "%d", &cands)
		}
		cmdBenchPack(pos[0], n, cands)
	case "bench":
		pos, opts := parseArgs(os.Args[2:], "n")
		if len(pos) < 1 {
			usage()
			return
		}
		n := 20
		if s, ok := opts["n"]; ok {
			if v, err := fmt.Sscanf(s, "%d", &n); err != nil || v != 1 {
				n = 20
			}
		}
		cmdBench(pos[0], n)
	default:
		usage()
	}
}
