// PNG 坐标信息提取与回封工具 —— 基于 simple-png 实现
//
// 用法:
//
//	png_pos_tool_simple.exe test.png -info
//	png_pos_tool_simple.exe test.png -xy 0,0
package main

import (
	"bytes"
	"compress/zlib"
	"encoding/binary"
	"fmt"
	"os"
	"strconv"
	"strings"

	sp "github.com/knoweather/simple-png"
)

type chunkStat struct {
	name string
	len  int
	ok   bool
}

// scanChunks 只做原始块遍历以补足库不暴露的诊断视图（块顺序 + 逐块 CRC）。
// 不解析内容、不拷贝像素，纯 CRC 计算，开销可忽略。
func scanChunks(path string) ([]chunkStat, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var out []chunkStat
	pos := 8
	for pos+12 <= len(data) {
		n := binary.BigEndian.Uint32(data[pos : pos+4])
		name := string(data[pos+4 : pos+8])
		end := pos + 12 + int(n)
		if end > len(data) {
			break
		}
		stored := binary.BigEndian.Uint32(data[pos+8+int(n) : pos+12+int(n)])
		calc := sp.ISO_3309_CRC32(data[pos+4 : pos+8+int(n)])
		out = append(out, chunkStat{name, int(n), stored == calc})
		pos = end
		if name == "IEND" {
			break
		}
	}
	return out, nil
}

func parse(path string, verifyCRC bool) (*sp.Png, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return sp.ParsePng(f, verifyCRC)
}

func boolText(ok bool) string {
	if ok {
		return "OK"
	}
	return "BAD"
}

func printInfo(p *sp.Png, path string, stats []chunkStat) {
	fmt.Printf("文件: %s\n", path)
	fmt.Println(strings.Repeat("-", 56))

	crcOK := true
	for _, c := range stats {
		fmt.Printf("  %-6s len=%-8d CRC=%s\n", c.name, c.len, boolText(c.ok))
		if !c.ok {
			crcOK = false
		}
	}
	fmt.Println(strings.Repeat("-", 56))

	ct := map[uint8]string{0: "灰度", 2: "RGB", 3: "索引", 4: "灰度+Alpha", 6: "RGBA"}[p.IHDR.ColorType]
	fmt.Printf("IHDR : %dx%d  位深=%d  颜色类型=%d(%s)  隔行=%d\n",
		p.IHDR.Width, p.IHDR.Height, p.IHDR.BitDepth, p.IHDR.ColorType, ct, p.IHDR.InterlaceMethod)

	for _, t := range p.TEXTs {
		fmt.Printf("tEXt : %s = %s\n", t.Keyword, t.Text)
	}
	if p.PHYS != nil {
		ph := p.PHYS
		dpi := "None"
		if ph.UnitSpecifier == 1 {
			dpi = fmt.Sprintf("%.1f", float64(ph.X)*0.0254)
		}
		fmt.Printf("pHYs : %dx%d px/m  unit=%d  ≈ %s DPI\n", ph.X, ph.Y, ph.UnitSpecifier, dpi)
	}

	for _, t := range p.TEXTs {
		if t.Keyword != "comment" {
			continue
		}
		parts := strings.Split(t.Text, ",")
		if len(parts) == 5 && parts[0] == "pos" {
			vals := [4]int{}
			ok := true
			for i := 1; i < 5; i++ {
				n, err := strconv.Atoi(parts[i])
				if err != nil {
					ok = false
					break
				}
				vals[i-1] = n
			}
			if ok {
				fmt.Printf("坐标 : x=%d y=%d w=%d h=%d\n", vals[0], vals[1], vals[2], vals[3])
			}
		}
	}

	// IDAT 完整性：拼接全部 IDAT，zlib 解压后计字节数
	var idat bytes.Buffer
	for _, c := range p.IDATs {
		idat.Write(c.Data)
	}
	if idat.Len() > 0 {
		planes := map[uint8]int{0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[p.IHDR.ColorType]
		if p.IHDR.BitDepth == 16 {
			planes *= 2
		}
		expected := int(p.IHDR.Height) * (1 + int(p.IHDR.Width)*planes)
		got := 0
		if zr, err := zlib.NewReader(bytes.NewReader(idat.Bytes())); err == nil {
			buf := make([]byte, 64*1024)
			for {
				n, e := zr.Read(buf)
				got += n
				if e != nil {
					break
				}
			}
			zr.Close()
		}
		match := "不匹配"
		if got == expected {
			match = "OK"
		}
		fmt.Printf("IDAT : 解压 %d / 预期 %d 字节 (%s)\n", got, expected, match)
	}

	fmt.Printf("CRC  : %s\n", map[bool]string{true: "全部正确", false: "存在错误"}[crcOK])
}

func repack(path string, x, y int) error {
	p, err := parse(path, true)
	if err != nil {
		return err
	}
	// x/y 来自入参、w/h 恒取 IHDR；旧 comment 四字段都会被覆盖，无需解析
	value := fmt.Sprintf("pos,%d,%d,%d,%d", x, y, p.Width, p.Height)

	replaced := false
	for _, t := range p.TEXTs {
		if t.Keyword == "comment" {
			t.Text = value
			replaced = true
			break
		}
	}
	if !replaced {
		// 裸图无 comment：AddRawChunk 自动插到第一个 IDAT 之前
		payload := append([]byte("comment\x00"), value...)
		if err := p.AddRawChunk(sp.ChunkName("tEXt"), payload); err != nil {
			return err
		}
	}

	var buf bytes.Buffer
	if _, err := p.WriteTo(&buf); err != nil {
		return err
	}
	return os.WriteFile(path, buf.Bytes(), 0644)
}

func main() {
	// 手写解析以支持 `file.png -xy 0,0`
	var path, xy string
	var infoFlag bool
	for i := 1; i < len(os.Args); i++ {
		a := os.Args[i]
		switch {
		case a == "-info":
			infoFlag = true
		case a == "-xy" && i+1 < len(os.Args):
			i++
			xy = os.Args[i]
		case strings.HasPrefix(a, "-xy="):
			xy = strings.TrimPrefix(a, "-xy=")
		case strings.HasPrefix(a, "-"):
			fmt.Fprintln(os.Stderr, "未知参数:", a)
			os.Exit(2)
		default:
			path = a
		}
	}
	if path == "" {
		fmt.Fprintln(os.Stderr, "需要提供 PNG 文件路径")
		os.Exit(2)
	}
	if infoFlag && xy != "" {
		fmt.Fprintln(os.Stderr, "-info 和 -xy 不能同时使用")
		os.Exit(2)
	}
	if !infoFlag && xy == "" {
		fmt.Fprintln(os.Stderr, "必须指定 -info 或 -xy")
		os.Exit(2)
	}

	if infoFlag {
		// 宽松模式解析，CRC 状态由 scanChunks 逐块判定（对齐 Python 版输出）
		p, err := parse(path, false)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		stats, err := scanChunks(path)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		printInfo(p, path, stats)
		return
	}

	parts := strings.Split(xy, ",")
	if len(parts) != 2 {
		fmt.Fprintln(os.Stderr, "-xy 必须恰好两个值")
		os.Exit(2)
	}
	x, e1 := strconv.Atoi(parts[0])
	y, e2 := strconv.Atoi(parts[1])
	if e1 != nil || e2 != nil {
		fmt.Fprintln(os.Stderr, "-xy 必须是两个整数，用逗号分隔")
		os.Exit(2)
	}
	if err := repack(path, x, y); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	fmt.Printf("已回封: %s\n", path)
	p, err := parse(path, false)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	stats, err := scanChunks(path)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	printInfo(p, path, stats)
}
