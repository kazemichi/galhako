package main

import (
	"bufio"
	"bytes"
	"compress/zlib"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

type rawEntry struct {
	first      uint64 // 存储的第一个整数
	second     uint64 // 存储的第二个整数
	prefix     []byte
	prefixOnly bool // 形如 (start,) 的条目，只有前缀没有数据块
}

type extractor struct {
	path      string
	f         *os.File
	size      uint64
	key       uint64
	indexOff  uint64
	entries   map[string][]rawEntry
	tupleOrder int // 0: (offset, length)  1: (length, offset)
}

func main() {
	if len(os.Args) != 2 {
		fmt.Printf("USAGE: %s <rpa file>\n", os.Args[0])
		os.Exit(1)
	}

	rpaFile := os.Args[1]
	ext := strings.ToLower(filepath.Ext(rpaFile))
	if ext != ".rpa" {
		fmt.Println("❌ 请输入 .rpa 后缀文件")
		os.Exit(1)
	}

	if err := run(rpaFile); err != nil {
		fmt.Println("❌ 提取失败:", err)
		os.Exit(1)
	}
}

func run(rpaFile string) error {
	f, err := os.Open(rpaFile)
	if err != nil {
		return err
	}
	defer f.Close()

	st, err := f.Stat()
	if err != nil {
		return err
	}

	ex := &extractor{
		path: rpaFile,
		f:    f,
		size: uint64(st.Size()),
	}

	if err := ex.readHeader(); err != nil {
		return err
	}
	if err := ex.readIndex(); err != nil {
		return err
	}
	if err := ex.detectOrder(); err != nil {
		return err
	}

	outDir := strings.TrimSuffix(rpaFile, filepath.Ext(rpaFile))
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return err
	}

	names := make([]string, 0, len(ex.entries))
	for name := range ex.entries {
		names = append(names, name)
	}
	sort.Strings(names)

	for _, name := range names {
		fmt.Printf("提取 %s\n", name)
		outPath, err := safeOutputPath(outDir, name)
		if err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if err := os.MkdirAll(filepath.Dir(outPath), 0o755); err != nil {
			return err
		}
		data, err := ex.readFile(ex.entries[name])
		if err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if err := os.WriteFile(outPath, data, 0o644); err != nil {
			return err
		}
	}

	abs, err := filepath.Abs(outDir)
	if err != nil {
		abs = outDir
	}
	fmt.Printf("\n✅ 全部提取完成！输出目录：%s\n", abs)
	return nil
}

func (ex *extractor) readHeader() error {
	r := bufio.NewReader(ex.f)
	line, err := r.ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return err
	}
	line = strings.TrimRight(line, "\r\n")

	switch {
	case strings.HasPrefix(line, "RPA-3.0 "), strings.HasPrefix(line, "RPA-3.2 "), strings.HasPrefix(line, "ARC-3.0 "):
		if len(line) < 33 {
			return fmt.Errorf("RPA-3.x header too short: %q", line)
		}
		off, err := strconv.ParseUint(line[8:24], 16, 64)
		if err != nil {
			return fmt.Errorf("bad index offset: %w", err)
		}
		key, err := strconv.ParseUint(line[25:33], 16, 32)
		if err != nil {
			return fmt.Errorf("bad xor key: %w", err)
		}
		ex.indexOff, ex.key = off, key
	case strings.HasPrefix(line, "RPA-2.0 "):
		if len(line) < 9 {
			return fmt.Errorf("RPA-2.0 header too short: %q", line)
		}
		off, err := strconv.ParseUint(strings.TrimSpace(line[8:]), 16, 64)
		if err != nil {
			return fmt.Errorf("bad index offset: %w", err)
		}
		ex.indexOff, ex.key = off, 0
	default:
		return fmt.Errorf("unsupported archive header: %q", line)
	}

	if ex.indexOff > ex.size {
		return fmt.Errorf("index offset %d is beyond file size %d", ex.indexOff, ex.size)
	}
	return nil
}

func (ex *extractor) readIndex() error {
	if _, err := ex.f.Seek(int64(ex.indexOff), io.SeekStart); err != nil {
		return err
	}
	compressed, err := io.ReadAll(ex.f)
	if err != nil {
		return err
	}

	raw := compressed
	zr, err := zlib.NewReader(bytes.NewReader(compressed))
	if err == nil {
		decoded, readErr := io.ReadAll(zr)
		closeErr := zr.Close()
		if readErr != nil {
			return readErr
		}
		if closeErr != nil {
			return closeErr
		}
		raw = decoded
	}

	value, err := decodePickle(raw)
	if err != nil {
		return fmt.Errorf("decode index pickle: %w", err)
	}
	dict, ok := value.(*pyDict)
	if !ok {
		return fmt.Errorf("index root is %T, expected dict", value)
	}

	entries := make(map[string][]rawEntry)
	for i := range dict.keys {
		name, ok := asString(dict.keys[i])
		if !ok {
			return fmt.Errorf("index key at %d is not a string", i)
		}
		list, ok := dict.vals[i].(pyList)
		if !ok {
			if tuple, ok2 := dict.vals[i].(pyTuple); ok2 {
				list = pyList(tuple)
			} else {
				return fmt.Errorf("index value for %q is %T, expected list", name, dict.vals[i])
			}
		}

		for _, item := range list {
			tuple, ok := item.(pyTuple)
			if !ok {
				return fmt.Errorf("entry in %q is %T, expected tuple", name, item)
			}
			switch len(tuple) {
			case 1:
				prefix, err := valueToBytes(tuple[0])
				if err != nil {
					return fmt.Errorf("%s prefix: %w", name, err)
				}
				entries[name] = append(entries[name], rawEntry{prefix: prefix, prefixOnly: true})
			case 2, 3:
				a, ok1 := asUint64(tuple[0])
				b, ok2 := asUint64(tuple[1])
				if !ok1 || !ok2 {
					return fmt.Errorf("%s entry has non-integer offset/length", name)
				}
				e := rawEntry{first: a, second: b}
				if len(tuple) == 3 {
					prefix, err := valueToBytes(tuple[2])
					if err != nil {
						return fmt.Errorf("%s prefix: %w", name, err)
					}
					e.prefix = prefix
				}
				entries[name] = append(entries[name], e)
			default:
				return fmt.Errorf("%s entry has %d elements", name, len(tuple))
			}
		}
	}
	ex.entries = entries
	return nil
}

func valueToBytes(v any) ([]byte, error) {
	switch x := v.(type) {
	case pyBytes:
		return []byte(x), nil
	case pyStr:
		// Ren'Py 对非 bytes 的 prefix 做 encode("latin-1")。
		b, err := encodeString(string(x), "latin-1")
		if err != nil {
			return nil, err
		}
		return []byte(b), nil
	case pyNoneType:
		return nil, nil
	default:
		return nil, fmt.Errorf("unsupported prefix type %T", v)
	}
}

func (ex *extractor) candidateOffsets(e rawEntry) (off, length uint64) {
	if ex.tupleOrder == 0 {
		return e.first ^ ex.key, e.second ^ ex.key
	}
	return e.second ^ ex.key, e.first ^ ex.key
}

var rpaMarker = []byte("Made with Ren'Py.")

func (ex *extractor) hasMarkerBefore(off uint64) bool {
	if off < uint64(len(rpaMarker)) || off > ex.size {
		return false
	}
	buf := make([]byte, len(rpaMarker))
	n, err := ex.f.ReadAt(buf, int64(off)-int64(len(rpaMarker)))
	if err != nil && err != io.EOF {
		return false
	}
	return n == len(rpaMarker) && bytes.Equal(buf, rpaMarker)
}

func (ex *extractor) detectOrder() error {
	score := [2]int{}
	for _, list := range ex.entries {
		for _, e := range list {
			if e.prefixOnly {
				continue
			}
			for order := 0; order < 2; order++ {
				saved := ex.tupleOrder
				ex.tupleOrder = order
				off, length := ex.candidateOffsets(e)
				ex.tupleOrder = saved
				if off > ex.size || length > ex.size-off {
					continue
				}
				score[order]++
				// Ren'Py 在每个文件数据前写 17 字节标记，这是最强判据。
				if ex.hasMarkerBefore(off) {
					score[order] += 10
				}
			}
		}
	}
	if score[0] == 0 && score[1] == 0 {
		return errors.New("could not determine tuple order: no valid offset/length pair")
	}
	if score[1] > score[0] {
		ex.tupleOrder = 1
	} else {
		ex.tupleOrder = 0
	}
	return nil
}

func (ex *extractor) readFile(entries []rawEntry) ([]byte, error) {
	var buf bytes.Buffer
	for _, e := range entries {
		if e.prefixOnly {
			buf.Write(e.prefix)
			continue
		}
		off, length := ex.candidateOffsets(e)
		if off > ex.size || length > ex.size-off {
			return nil, fmt.Errorf("invalid range off=%d len=%d (file size %d)", off, length, ex.size)
		}
		if length > 1<<31 {
			return nil, fmt.Errorf("entry too large: %d bytes", length)
		}
		buf.Write(e.prefix)
		if length == 0 {
			continue
		}
		if _, err := ex.f.Seek(int64(off), io.SeekStart); err != nil {
			return nil, err
		}
		chunk := make([]byte, int(length))
		if _, err := io.ReadFull(ex.f, chunk); err != nil {
			return nil, err
		}
		buf.Write(chunk)
	}
	return buf.Bytes(), nil
}

func safeOutputPath(outdir, name string) (string, error) {
	name = strings.ReplaceAll(name, "\\", "/")
	clean := filepath.Clean(filepath.FromSlash(name))
	if clean == "." || clean == "" {
		return "", errors.New("empty archive path")
	}
	if filepath.IsAbs(clean) || clean == ".." || strings.HasPrefix(clean, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("unsafe archive path %q", name)
	}
	return filepath.Join(outdir, clean), nil
}
