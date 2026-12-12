// wippack.go — wipgo 的封包功能（PNG -> WIP），移植自 wip_tool.py。
package main

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"image"
	"image/png"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const maxMatch = 17
const minMatch = 2
const defaultCandidates = 32

var levelCandidates = []int{4, 8, 12, 16, 20, 24, 32, 48, 64}

// lzssCompress 与 Python 版 lzss_compress 等价：3-gram 整数键哈希链 + 二分最长匹配。
func lzssCompress(data []byte, candidates int) []byte {
	n := len(data)
	w := make([]byte, windowSize*2)       // 镜像缓冲，切片不跨窗口边界断裂
	head := make(map[uint32]int, n/4)     // 3-gram -> 最近写入的窗口下标
	prev := make([]int, windowSize)
	for i := range prev {
		prev[i] = windowSize              // 链尾哨兵（Go map 零值是 0，不能当哨兵）
	}
	wptr := 1
	pos := 0
	out := make([]byte, 0, n/2)
	var flags byte
	bit := 0
	body := make([]byte, 0, 64)

	flush := func() {
		out = append(out, flags)
		out = append(out, body...)
		flags = 0
		bit = 0
		body = body[:0]
	}

	for pos < n {
		bestSrc, bestLen := 0, 0
		if pos+3 <= n {
			key := uint32(data[pos])<<16 | uint32(data[pos+1])<<8 | uint32(data[pos+2])
			src, ok := head[key]
			tried := 0
			for ok && src != windowSize && tried < candidates {
				tried++
				nxt := prev[src]
				d := (wptr - src) & windowMask
				if src != 0 && d != 0 && d <= pos { // src=0 是 EOS 保留位
					var good bool
					if d >= 3 {
						good = bytes.Equal(w[src:src+3], data[pos:pos+3])
					} else {
						good = bytes.Equal(w[src:src+d], data[pos:pos+d]) &&
							bytes.Equal(data[pos+d:pos+3], data[pos:pos+3-d])
					}
					if good {
						limit := maxMatch
						if n-pos < limit {
							limit = n - pos
						}
						lo, hi := 3, limit
						for lo < hi {
							mid := (lo + hi + 1) >> 1
							h := mid
							if h > d {
								h = d
							}
							if bytes.Equal(w[src:src+h], data[pos:pos+h]) &&
								(mid <= d || bytes.Equal(data[pos+d:pos+mid], data[pos:pos+mid-d])) {
								lo = mid
							} else {
								hi = mid - 1
							}
						}
						if lo > bestLen {
							bestSrc, bestLen = src, lo
							if lo == maxMatch {
								break
							}
						}
					}
				}
				src, ok = nxt, true
			}
		}

		if bestLen >= minMatch && !(bestSrc == 0 && bestLen == 2) {
			inst := uint16(bestSrc<<4) | uint16(bestLen-2)
			body = append(body, byte(inst>>8), byte(inst))
			bit++
			if bit == 8 {
				flush()
			}
			for k := 0; k < bestLen; k++ {
				b := data[pos+k]
				i := wptr
				w[i] = b
				w[i+windowSize] = b
				s := (i - 2) & windowMask
				k2 := uint32(w[s])<<16 | uint32(w[s+1])<<8 | uint32(w[s+2])
				if p, exists := head[k2]; exists {
					prev[s] = p
				} else {
					prev[s] = windowSize
				}
				head[k2] = s
				wptr = (i + 1) & windowMask
			}
			pos += bestLen
		} else {
			b := data[pos]
			i := wptr
			w[i] = b
			w[i+windowSize] = b
			s := (i - 2) & windowMask
			k2 := uint32(w[s])<<16 | uint32(w[s+1])<<8 | uint32(w[s+2])
			if p, exists := head[k2]; exists {
				prev[s] = p
			} else {
				prev[s] = windowSize
			}
			head[k2] = s
			wptr = (i + 1) & windowMask
			flags |= 1 << bit
			body = append(body, b)
			bit++
			if bit == 8 {
				flush()
			}
			pos++
		}
	}

	body = append(body, 0, 0) // EOS
	bit++
	if bit == 8 {
		flush()
	}
	if bit > 0 {
		out = append(out, flags)
		out = append(out, body...)
	}
	return out
}

type packObject struct {
	width, height uint32
	posX, posY    uint32
	unk           uint32
	plane         []byte
	palette       []byte // 8 位时 1024 字节 RGBX；24 位为 nil
}

// pngLoad 读取 PNG，返回宽高、RGB（24 位语义）、索引与调色板（8 位时）。
func pngLoad(path string) (w, h int, rgb []byte, indices []byte, palette []byte, err error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, 0, nil, nil, nil, err
	}
	defer f.Close()
	img, err := png.Decode(f)
	if err != nil {
		return 0, 0, nil, nil, nil, err
	}
	b := img.Bounds()
	w, h = b.Dx(), b.Dy()
	count := w * h
	switch im := img.(type) {
	case *image.Paletted:
		indices = make([]byte, len(im.Pix))
		copy(indices, im.Pix)
		pal := im.Palette
		palette = make([]byte, 256*4)
		for i := 0; i < 256; i++ {
			if i < len(pal) {
				r, g, bl, _ := pal[i].RGBA()
				palette[i*4] = byte(r >> 8)
				palette[i*4+1] = byte(g >> 8)
				palette[i*4+2] = byte(bl >> 8)
			}
			palette[i*4+3] = 255
		}
		rgb = make([]byte, count*3)
		for i, idx := range indices {
			off := int(idx) * 4
			rgb[i*3] = palette[off]
			rgb[i*3+1] = palette[off+1]
			rgb[i*3+2] = palette[off+2]
		}
	case *image.NRGBA:
		rgb = make([]byte, count*3)
		for i := 0; i < count; i++ {
			c := im.NRGBAAt(i%w, i/w)
			rgb[i*3] = c.R
			rgb[i*3+1] = c.G
			rgb[i*3+2] = c.B
		}
	case *image.RGBA:
		rgb = make([]byte, count*3)
		for i := 0; i < count; i++ {
			c := im.RGBAAt(i%w, i/w)
			rgb[i*3] = c.R
			rgb[i*3+1] = c.G
			rgb[i*3+2] = c.B
		}
	case *image.Gray:
		rgb = make([]byte, count*3)
		for i := 0; i < count; i++ {
			v := im.GrayAt(i%w, i/w).Y
			rgb[i*3], rgb[i*3+1], rgb[i*3+2] = v, v, v
		}
	default:
		rgb = make([]byte, count*3)
		for i := 0; i < count; i++ {
			r, g, bl, _ := im.At(i%w, i/w).RGBA()
			rgb[i*3] = byte(r >> 8)
			rgb[i*3+1] = byte(g >> 8)
			rgb[i*3+2] = byte(bl >> 8)
		}
	}
	return w, h, rgb, indices, palette, nil
}

func rgbToPlanes(rgb []byte, count int) []byte {
	plane := make([]byte, count*3)
	b, g, r := plane[:count], plane[count:2*count], plane[2*count:]
	for i := 0; i < count; i++ {
		b[i], g[i], r[i] = rgb[i*3+2], rgb[i*3+1], rgb[i*3]
	}
	return plane
}

// quantize8 将 RGB 量化为 256 色，返回索引与 RGBX 调色板。
func quantize8(rgb []byte) ([]byte, []byte) {
	lookup := make(map[[3]byte]byte, 256)
	colors := make([][3]byte, 0, 256)
	indices := make([]byte, len(rgb)/3)
	for i := 0; i < len(indices); i++ {
		c := [3]byte{rgb[i*3], rgb[i*3+1], rgb[i*3+2]}
		idx, ok := lookup[c]
		if !ok {
			if len(colors) >= 256 {
				idx = 0
			} else {
				idx = byte(len(colors))
				lookup[c] = idx
				colors = append(colors, c)
			}
		}
		indices[i] = idx
	}
	palette := make([]byte, 256*4)
	for i, c := range colors {
		palette[i*4], palette[i*4+1], palette[i*4+2], palette[i*4+3] = c[0], c[1], c[2], 255
	}
	for i := len(colors); i < 256; i++ {
		palette[i*4+3] = 255
	}
	return indices, palette
}

func writeWip(path string, depth uint16, objects []packObject, candidates, jobs int) error {
	if jobs < 1 {
		jobs = 1
	}
	comps := make([][]byte, len(objects))
	var wg sync.WaitGroup
	sem := make(chan struct{}, jobs)
	for i := range objects {
		wg.Add(1)
		sem <- struct{}{}
		go func(i int) {
			defer wg.Done()
			defer func() { <-sem }()
			comps[i] = lzssCompress(objects[i].plane, candidates)
		}(i)
	}
	wg.Wait()

	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	head := make([]byte, headerSize+objHeaderSize*len(objects))
	copy(head[0:4], []byte("WIPF"))
	binary.LittleEndian.PutUint16(head[4:6], uint16(len(objects)))
	binary.LittleEndian.PutUint16(head[6:8], depth)
	for i, o := range objects {
		off := headerSize + i*objHeaderSize
		binary.LittleEndian.PutUint32(head[off:off+4], o.width)
		binary.LittleEndian.PutUint32(head[off+4:off+8], o.height)
		binary.LittleEndian.PutUint32(head[off+8:off+12], o.posX)
		binary.LittleEndian.PutUint32(head[off+12:off+16], o.posY)
		binary.LittleEndian.PutUint32(head[off+16:off+20], o.unk)
		binary.LittleEndian.PutUint32(head[off+20:off+24], uint32(len(comps[i])))
	}
	if _, err := f.Write(head); err != nil {
		return err
	}
	for i, o := range objects {
		if o.palette != nil {
			if _, err := f.Write(o.palette); err != nil {
				return err
			}
		}
		if _, err := f.Write(comps[i]); err != nil {
			return err
		}
	}
	return nil
}

func parsePackArgs(args []string) (inputs []string, opts map[string][]string) {
	opts = make(map[string][]string)
	single := map[string]bool{
		"-o": true, "--output": true, "--depth": true, "--unk": true,
		"--level": true, "--jobs": true, "--literal": true,
	}
	multi := map[string]string{"--positions": "positions", "--mask": "mask"}
	current := ""
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "-o" || a == "--output" {
			if i+1 < len(args) {
				opts["output"] = append(opts["output"], args[i+1])
				i++
			}
			current = ""
		} else if single[a] {
			key := strings.TrimLeft(a, "-")
			if key == "literal" {
				opts["literal"] = []string{"1"}
			} else if i+1 < len(args) {
				opts[key] = append(opts[key], args[i+1])
				i++
			}
			current = ""
		} else if k, ok := multi[a]; ok {
			opts[k] = []string{}
			current = k
		} else if current != "" {
			opts[current] = append(opts[current], a)
		} else {
			inputs = append(inputs, a)
		}
	}
	return inputs, opts
}

func firstOpt(opts map[string][]string, key, def string) string {
	if v, ok := opts[key]; ok && len(v) > 0 {
		return v[0]
	}
	return def
}

// cmdBenchPack 从 WIP 中取出原始平面数据，反复测量压缩核心耗时。
func cmdBenchPack(path string, n, candidates int) {
	wf, err := readWip(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	o := wf.objects[0]
	var plane []byte
	if wf.depth == 24 {
		rgb := planesToRGB(o.pixels, int(o.width)*int(o.height))
		plane = rgbToPlanes(rgb, int(o.width)*int(o.height))
	} else {
		plane = o.pixels
	}
	lzssCompress(plane, candidates) // warmup
	t0 := time.Now()
	var out []byte
	for i := 0; i < n; i++ {
		out = lzssCompress(plane, candidates)
	}
	el := time.Since(t0)
	fmt.Printf("压缩 %d 字节 × %d 次 (cands=%d): 平均 %.1f ms/次, 输出 %d 字节\n",
		len(plane), n, candidates, float64(el.Microseconds())/float64(n)/1000, len(out))
}

func cmdPack(args []string) {
	inputs, opts := parsePackArgs(args)
	if len(inputs) == 0 {
		fmt.Println(`wipgo pack <png...> -o <out.wip> [选项]
选项:
  --depth 8|24              位深（默认 24）
  --positions X,Y [X,Y ...] 每个对象的偏移
  --unk N                   对象头 unk 字段（默认 0）
  --mask png [png ...]      每个对象的掩码 PNG（生成 .msk）
  --level 1..9              压缩级别（默认 7）
  --jobs N                  并行压缩协程数（默认 1）
  --literal                 全字面量模式（与 RxAdvHD 等价，文件大很多）`)
		return
	}
	output := firstOpt(opts, "output", "")
	if output == "" {
		fmt.Fprintln(os.Stderr, "错误: 缺少 -o 输出路径")
		os.Exit(1)
	}
	depth := 24
	if s := firstOpt(opts, "depth", "24"); s != "24" {
		if s == "8" {
			depth = 8
		} else {
			fmt.Fprintln(os.Stderr, "错误: --depth 只能是 8 或 24")
			os.Exit(1)
		}
	}
	level := 7
	if s := firstOpt(opts, "level", "7"); s != "7" {
		if v, err := strconv.Atoi(s); err == nil && v >= 1 && v <= 9 {
			level = v
		}
	}
	candidates := levelCandidates[level-1]
	jobs := 1
	if v, err := strconv.Atoi(firstOpt(opts, "jobs", "1")); err == nil && v > 0 {
		jobs = v
	}
	unk := uint32(0)
	if v, err := strconv.ParseUint(firstOpt(opts, "unk", "0"), 10, 32); err == nil {
		unk = uint32(v)
	}
	literal := firstOpt(opts, "literal", "") == "1"

	var positions [][2]uint32
	for _, s := range opts["positions"] {
		parts := strings.Split(s, ",")
		if len(parts) != 2 {
			fmt.Fprintf(os.Stderr, "错误: --positions 格式应为 X,Y，得到 %s\n", s)
			os.Exit(1)
		}
		x, e1 := strconv.ParseUint(strings.TrimSpace(parts[0]), 10, 32)
		y, e2 := strconv.ParseUint(strings.TrimSpace(parts[1]), 10, 32)
		if e1 != nil || e2 != nil {
			fmt.Fprintf(os.Stderr, "错误: --positions 含非法数字 %s\n", s)
			os.Exit(1)
		}
		positions = append(positions, [2]uint32{uint32(x), uint32(y)})
	}
	if len(positions) == 0 {
		for range inputs {
			positions = append(positions, [2]uint32{0, 0})
		}
	} else if len(positions) != len(inputs) {
		fmt.Fprintln(os.Stderr, "错误: --positions 数量必须与图片数量一致")
		os.Exit(1)
	}
	masks := opts["mask"]
	if len(masks) > 0 && len(masks) != len(inputs) {
		fmt.Fprintln(os.Stderr, "错误: --mask 数量必须与图片数量一致")
		os.Exit(1)
	}

	objects := make([]packObject, 0, len(inputs))
	maskObjects := make([]packObject, 0, len(masks))
	for i, path := range inputs {
		w, h, rgb, indices, palette, err := pngLoad(path)
		if err != nil {
			fmt.Fprintln(os.Stderr, "错误:", err)
			os.Exit(1)
		}
		count := w * h
		o := packObject{
			width: uint32(w), height: uint32(h),
			posX: positions[i][0], posY: positions[i][1], unk: unk,
		}
		if depth == 24 {
			o.plane = rgbToPlanes(rgb, count)
		} else {
			if indices != nil && palette != nil {
				o.plane = indices
				o.palette = palette
			} else {
				o.plane, o.palette = quantize8(rgb)
			}
		}
		objects = append(objects, o)

		if len(masks) > 0 {
			mw, mh, mrgb, _, _, err := pngLoad(masks[i])
			if err != nil {
				fmt.Fprintln(os.Stderr, "错误:", err)
				os.Exit(1)
			}
			if mw != w || mh != h {
				fmt.Fprintln(os.Stderr, "错误: 掩码尺寸与主图不一致")
				os.Exit(1)
			}
			gray := make([]byte, mw*mh)
			for j := 0; j < len(gray); j++ {
				gray[j] = byte((int(mrgb[j*3])*299 + int(mrgb[j*3+1])*587 + int(mrgb[j*3+2])*114) / 1000)
			}
			maskObjects = append(maskObjects, packObject{
				width: uint32(mw), height: uint32(mh),
				posX: o.posX, posY: o.posY, unk: unk,
				plane: bytes.Join([][]byte{gray, gray, gray}, nil),
			})
		}
	}

	if literal {
		// --literal: 用 Fake_AdvHD_Encode 的全字面量流，与 RxAdvHD 等价
		for i := range objects {
			objects[i].plane = literalEncode(objects[i].plane)
		}
		for i := range maskObjects {
			maskObjects[i].plane = literalEncode(maskObjects[i].plane)
		}
		// writeWip 会再压缩一次，这里用一个特殊 candidates 绕过：
		// 直接手写输出，避免二次压缩。
		writeLiteralWip(output, uint16(depth), objects)
		fmt.Printf("写出 %s (%d 个对象, depth=%d, literal)\n", output, len(objects), depth)
		if len(maskObjects) > 0 {
			msk := strings.TrimSuffix(output, filepath.Ext(output)) + ".msk"
			writeLiteralWip(msk, 24, maskObjects)
			fmt.Printf("写出掩码 %s\n", msk)
		}
		return
	}

	if err := writeWip(output, uint16(depth), objects, candidates, jobs); err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
	fmt.Printf("写出 %s (%d 个对象, depth=%d, level=%d)\n", output, len(objects), depth, level)
	if len(maskObjects) > 0 {
		msk := strings.TrimSuffix(output, filepath.Ext(output)) + ".msk"
		if err := writeWip(msk, 24, maskObjects, candidates, jobs); err != nil {
			fmt.Fprintln(os.Stderr, "错误:", err)
			os.Exit(1)
		}
		fmt.Printf("写出掩码 %s\n", msk)
	}
}

func literalEncode(data []byte) []byte {
	out := make([]byte, 0, len(data)*9/8+3)
	for i := 0; i < len(data); i += 8 {
		out = append(out, 0xff)
		end := i + 8
		if end > len(data) {
			end = len(data)
		}
		out = append(out, data[i:end]...)
	}
	out = append(out, 0, 0, 0)
	return out
}

func writeLiteralWip(path string, depth uint16, objects []packObject) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	head := make([]byte, headerSize+objHeaderSize*len(objects))
	copy(head[0:4], []byte("WIPF"))
	binary.LittleEndian.PutUint16(head[4:6], uint16(len(objects)))
	binary.LittleEndian.PutUint16(head[6:8], depth)
	for i, o := range objects {
		off := headerSize + i*objHeaderSize
		binary.LittleEndian.PutUint32(head[off:off+4], o.width)
		binary.LittleEndian.PutUint32(head[off+4:off+8], o.height)
		binary.LittleEndian.PutUint32(head[off+8:off+12], o.posX)
		binary.LittleEndian.PutUint32(head[off+12:off+16], o.posY)
		binary.LittleEndian.PutUint32(head[off+16:off+20], o.unk)
		binary.LittleEndian.PutUint32(head[off+20:off+24], uint32(len(o.plane)))
	}
	if _, err := f.Write(head); err != nil {
		return err
	}
	for _, o := range objects {
		if o.palette != nil {
			f.Write(o.palette)
		}
		f.Write(o.plane)
	}
	return nil
}
