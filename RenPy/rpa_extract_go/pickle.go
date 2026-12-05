package main

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"math"
	"math/big"
	"strconv"
	"strings"
	"unicode/utf8"
)

// 受限 pickle 解析器：只接受 RPA 索引会用到的内置类型。
// 遇到任何 GLOBAL / REDUCE 指向非白名单类时直接报错。

type markType struct{}
type pyNoneType struct{}

var pyMark = markType{}
var pyNone = pyNoneType{}

type pyStr string
type pyBytes []byte
type pyList []any
type pyTuple []any

type pyDict struct {
	keys     []any
	vals     []any
	strIndex map[string]int
}

func newPyDict() *pyDict {
	return &pyDict{strIndex: make(map[string]int)}
}

func (d *pyDict) set(k, v any) {
	if s, ok := k.(pyStr); ok {
		if i, exists := d.strIndex[string(s)]; exists {
			d.vals[i] = v
			return
		}
		d.strIndex[string(s)] = len(d.keys)
	}
	d.keys = append(d.keys, k)
	d.vals = append(d.vals, v)
}

func (d *pyDict) getStr(s string) (any, bool) {
	i, ok := d.strIndex[s]
	if !ok {
		return nil, false
	}
	return d.vals[i], true
}

type callableKind int

const (
	callableUnknown callableKind = iota
	callableCodecEncode
	callableBytes
	callableBytearray
)

type pyCallable struct {
	kind callableKind
}

type decoder struct {
	data     []byte
	pos      int
	stack    []any
	memo     map[int]any
	nextMemo int
	proto    int
}

func decodePickle(data []byte) (any, error) {
	d := &decoder{data: data, memo: make(map[int]any)}
	for d.pos < len(d.data) {
		op := d.data[d.pos]
		d.pos++
		done, err := d.step(op)
		if err != nil {
			return nil, fmt.Errorf("opcode 0x%02x at byte %d: %w", op, d.pos-1, err)
		}
		if done {
			if len(d.stack) != 1 {
				return nil, fmt.Errorf("STOP with %d values left on stack", len(d.stack))
			}
			return d.stack[0], nil
		}
	}
	return nil, errors.New("pickle stream ended without STOP")
}

func (d *decoder) read(n int) ([]byte, error) {
	if n < 0 || d.pos+n > len(d.data) {
		return nil, errors.New("unexpected end of pickle data")
	}
	b := d.data[d.pos : d.pos+n]
	d.pos += n
	return b, nil
}

func (d *decoder) readByte() (byte, error) {
	b, err := d.read(1)
	if err != nil {
		return 0, err
	}
	return b[0], nil
}

func (d *decoder) readLine() (string, error) {
	start := d.pos
	for d.pos < len(d.data) && d.data[d.pos] != '\n' {
		d.pos++
	}
	if d.pos >= len(d.data) {
		return "", errors.New("unterminated line")
	}
	s := string(d.data[start:d.pos])
	d.pos++
	return s, nil
}

func (d *decoder) readUint16() (uint16, error) {
	b, err := d.read(2)
	if err != nil {
		return 0, err
	}
	return binary.LittleEndian.Uint16(b), nil
}

func (d *decoder) readUint32() (uint32, error) {
	b, err := d.read(4)
	if err != nil {
		return 0, err
	}
	return binary.LittleEndian.Uint32(b), nil
}

func (d *decoder) readUint64() (uint64, error) {
	b, err := d.read(8)
	if err != nil {
		return 0, err
	}
	return binary.LittleEndian.Uint64(b), nil
}

func (d *decoder) push(v any) {
	d.stack = append(d.stack, v)
}

func (d *decoder) pop() (any, error) {
	if len(d.stack) == 0 {
		return nil, errors.New("stack underflow")
	}
	v := d.stack[len(d.stack)-1]
	d.stack = d.stack[:len(d.stack)-1]
	return v, nil
}

func (d *decoder) popMark() ([]any, error) {
	for i := len(d.stack) - 1; i >= 0; i-- {
		if _, ok := d.stack[i].(markType); ok {
			items := d.stack[i+1:]
			d.stack = d.stack[:i]
			return items, nil
		}
	}
	return nil, errors.New("MARK not found")
}

func (d *decoder) memoize(idx int) error {
	if len(d.stack) == 0 {
		return errors.New("cannot memoize empty stack")
	}
	d.memo[idx] = d.stack[len(d.stack)-1]
	if idx >= d.nextMemo {
		d.nextMemo = idx + 1
	}
	return nil
}

func (d *decoder) autoMemo() error {
	return d.memoize(d.nextMemo)
}

func (d *decoder) getMemo(idx int) error {
	v, ok := d.memo[idx]
	if !ok {
		return fmt.Errorf("memo[%d] not found", idx)
	}
	d.push(v)
	return nil
}

func makeCallable(module, name string) pyCallable {
	key := module + "." + name
	switch key {
	case "_codecs.encode":
		return pyCallable{kind: callableCodecEncode}
	case "builtins.bytes", "__builtin__.bytes":
		return pyCallable{kind: callableBytes}
	case "builtins.bytearray", "__builtin__.bytearray":
		return pyCallable{kind: callableBytearray}
	default:
		return pyCallable{kind: callableUnknown}
	}
}

func decodeSignedLong(b []byte) any {
	if len(b) == 0 {
		return int64(0)
	}
	reversed := make([]byte, len(b))
	for i := range b {
		reversed[len(b)-1-i] = b[i]
	}
	z := new(big.Int).SetBytes(reversed)
	if b[len(b)-1]&0x80 != 0 {
		mod := new(big.Int).Lsh(big.NewInt(1), uint(len(b)*8))
		z.Sub(z, mod)
	}
	if z.IsInt64() {
		return z.Int64()
	}
	return z
}

func parsePythonInt(s string) (any, error) {
	s = strings.TrimSpace(s)
	if strings.HasSuffix(s, "L") || strings.HasSuffix(s, "l") {
		s = s[:len(s)-1]
	}
	if i, err := strconv.ParseInt(s, 10, 64); err == nil {
		return i, nil
	}
	z, ok := new(big.Int).SetString(s, 10)
	if !ok {
		return nil, fmt.Errorf("invalid integer %q", s)
	}
	return z, nil
}

func parsePythonStringRepr(s string) (pyStr, error) {
	s = strings.TrimSpace(s)
	if len(s) < 2 {
		return "", errors.New("invalid STRING opcode")
	}
	q := s[0]
	if (q != '\'' && q != '"') || s[len(s)-1] != q {
		return "", errors.New("invalid STRING quoting")
	}
	body := s[1 : len(s)-1]
	var out bytes.Buffer
	for i := 0; i < len(body); i++ {
		c := body[i]
		if c != '\\' {
			out.WriteByte(c)
			continue
		}
		i++
		if i >= len(body) {
			return "", errors.New("dangling backslash in STRING")
		}
		switch body[i] {
		case 'n':
			out.WriteByte('\n')
		case 'r':
			out.WriteByte('\r')
		case 't':
			out.WriteByte('\t')
		case '\\':
			out.WriteByte('\\')
		case '\'':
			out.WriteByte('\'')
		case '"':
			out.WriteByte('"')
		case 'x':
			if i+2 >= len(body) {
				return "", errors.New("bad \\x escape")
			}
			v, err := strconv.ParseUint(body[i+1:i+3], 16, 8)
			if err != nil {
				return "", err
			}
			out.WriteByte(byte(v))
			i += 2
		default:
			return "", fmt.Errorf("unsupported escape \\%c", body[i])
		}
	}
	return pyStr(out.String()), nil
}

func parseUnicodeLine(s string) (pyStr, error) {
	var out bytes.Buffer
	for i := 0; i < len(s); i++ {
		if s[i] != '\\' || i+1 >= len(s) {
			out.WriteByte(s[i])
			continue
		}
		i++
		switch s[i] {
		case 'n':
			out.WriteByte('\n')
		case 'r':
			out.WriteByte('\r')
		case 't':
			out.WriteByte('\t')
		case '\\':
			out.WriteByte('\\')
		case 'u':
			if i+4 >= len(s) {
				return "", errors.New("bad \\u escape")
			}
			v, err := strconv.ParseUint(s[i+1:i+5], 16, 32)
			if err != nil {
				return "", err
			}
			out.WriteRune(rune(v))
			i += 4
		case 'U':
			if i+8 >= len(s) {
				return "", errors.New("bad \\U escape")
			}
			v, err := strconv.ParseUint(s[i+1:i+9], 16, 32)
			if err != nil {
				return "", err
			}
			out.WriteRune(rune(v))
			i += 8
		default:
			return "", fmt.Errorf("unsupported unicode escape \\%c", s[i])
		}
	}
	return pyStr(out.String()), nil
}

func asString(v any) (string, bool) {
	switch x := v.(type) {
	case pyStr:
		return string(x), true
	case pyBytes:
		return string(x), true
	case string:
		return x, true
	}
	return "", false
}

func asUint64(v any) (uint64, bool) {
	switch x := v.(type) {
	case int64:
		if x < 0 {
			return 0, false
		}
		return uint64(x), true
	case int:
		if x < 0 {
			return 0, false
		}
		return uint64(x), true
	case *big.Int:
		if x.Sign() < 0 || !x.IsUint64() {
			return 0, false
		}
		return x.Uint64(), true
	}
	return 0, false
}

func encodeString(s, encoding string) (pyBytes, error) {
	e := strings.ToLower(strings.NewReplacer("-", "", "_", "").Replace(encoding))
	switch e {
	case "utf8", "ascii", "usascii":
		return pyBytes([]byte(s)), nil
	case "latin1", "iso88591", "l1":
		if utf8.ValidString(s) {
			out := make(pyBytes, 0, len(s))
			for _, r := range s {
				if r > 255 {
					return nil, fmt.Errorf("character %q cannot be encoded as latin-1", r)
				}
				out = append(out, byte(r))
			}
			return out, nil
		}
		return pyBytes([]byte(s)), nil
	default:
		return nil, fmt.Errorf("unsupported encoding %q", encoding)
	}
}

func toBytes(v any) (pyBytes, error) {
	switch x := v.(type) {
	case pyBytes:
		return append(pyBytes(nil), x...), nil
	case pyStr:
		return nil, errors.New("str needs an explicit encoding")
	case pyList:
		out := make(pyBytes, 0, len(x))
		for _, item := range x {
			n, ok := asUint64(item)
			if !ok || n > 255 {
				return nil, errors.New("bytes() argument contains a non-byte integer")
			}
			out = append(out, byte(n))
		}
		return out, nil
	case pyTuple:
		return toBytes(pyList(x))
	case int64:
		if x < 0 {
			return nil, errors.New("negative bytes() length")
		}
		return make(pyBytes, int(x)), nil
	case *big.Int:
		n, ok := asUint64(x)
		if !ok {
			return nil, errors.New("invalid bytes() length")
		}
		if n > 1<<30 {
			return nil, errors.New("bytes() length too large")
		}
		return make(pyBytes, int(n)), nil
	default:
		return nil, fmt.Errorf("unsupported bytes() argument %T", v)
	}
}

func applyCallable(fn any, args any) (any, error) {
	c, ok := fn.(pyCallable)
	if !ok || c.kind == callableUnknown {
		return nil, errors.New("REDUCE calls a class that is not allowed")
	}
	var argv []any
	switch a := args.(type) {
	case pyTuple:
		argv = []any(a)
	case pyList:
		argv = []any(a)
	default:
		argv = []any{a}
	}

	switch c.kind {
	case callableCodecEncode:
		if len(argv) != 2 {
			return nil, errors.New("_codecs.encode() expects 2 arguments")
		}
		s, ok1 := asString(argv[0])
		enc, ok2 := asString(argv[1])
		if !ok1 || !ok2 {
			return nil, errors.New("_codecs.encode() got non-string arguments")
		}
		return encodeString(s, enc)
	case callableBytes, callableBytearray:
		if len(argv) == 2 {
			s, ok1 := asString(argv[0])
			enc, ok2 := asString(argv[1])
			if !ok1 || !ok2 {
				return nil, errors.New("bytes() got invalid encoding arguments")
			}
			return encodeString(s, enc)
		}
		if len(argv) != 1 {
			return nil, errors.New("bytes() expects 1 or 2 arguments")
		}
		return toBytes(argv[0])
	default:
		return nil, errors.New("unsupported callable")
	}
}

func dictFromItems(items []any) (*pyDict, error) {
	if len(items)%2 != 0 {
		return nil, errors.New("odd number of items for dict")
	}
	d := newPyDict()
	for i := 0; i < len(items); i += 2 {
		d.set(items[i], items[i+1])
	}
	return d, nil
}

func (d *decoder) step(op byte) (bool, error) {
	switch op {
	case '.':
		return true, nil

	case '(':
		d.push(pyMark)
	case '0':
		if _, err := d.pop(); err != nil {
			return false, err
		}
	case '1':
		if _, err := d.popMark(); err != nil {
			return false, err
		}
	case '2':
		if len(d.stack) == 0 {
			return false, errors.New("DUP on empty stack")
		}
		d.push(d.stack[len(d.stack)-1])

	case '\x80':
		p, err := d.readByte()
		if err != nil {
			return false, err
		}
		d.proto = int(p)
	case '\x95':
		if _, err := d.read(8); err != nil {
			return false, err
		}

	case 'N':
		d.push(pyNone)
	case '\x88':
		d.push(true)
	case '\x89':
		d.push(false)

	case 'J':
		b, err := d.read(4)
		if err != nil {
			return false, err
		}
		d.push(int64(int32(binary.LittleEndian.Uint32(b))))
	case 'K':
		b, err := d.readByte()
		if err != nil {
			return false, err
		}
		d.push(int64(b))
	case 'M':
		n, err := d.readUint16()
		if err != nil {
			return false, err
		}
		d.push(int64(n))
	case 'L':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		v, err := parsePythonInt(line)
		if err != nil {
			return false, err
		}
		d.push(v)
	case '\x8a':
		n, err := d.readByte()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(decodeSignedLong(b))
	case '\x8b':
		n32, err := d.readUint32()
		if err != nil {
			return false, err
		}
		if n32 > 1<<24 {
			return false, errors.New("LONG4 too large")
		}
		b, err := d.read(int(n32))
		if err != nil {
			return false, err
		}
		d.push(decodeSignedLong(b))
	case 'I':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		v, err := parsePythonInt(line)
		if err != nil {
			return false, err
		}
		d.push(v)
	case 'G':
		b, err := d.read(8)
		if err != nil {
			return false, err
		}
		d.push(math.Float64frombits(binary.BigEndian.Uint64(b)))
	case 'F':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		f, err := strconv.ParseFloat(strings.TrimSpace(line), 64)
		if err != nil {
			return false, err
		}
		d.push(f)

	case 'S':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		v, err := parsePythonStringRepr(line)
		if err != nil {
			return false, err
		}
		d.push(v)
	case 'T':
		n, err := d.readUint32()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyStr(b))
	case 'U':
		n, err := d.readByte()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyStr(b))
	case 'V':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		v, err := parseUnicodeLine(line)
		if err != nil {
			return false, err
		}
		d.push(v)
	case 'X':
		n, err := d.readUint32()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyStr(b))
	case '\x8c':
		n, err := d.readByte()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyStr(b))
	case '\x8d':
		n, err := d.readUint64()
		if err != nil {
			return false, err
		}
		if n > 1<<28 {
			return false, errors.New("BINUNICODE8 too large")
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyStr(b))
	case 'B':
		n, err := d.readUint32()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyBytes(b))
	case 'C':
		n, err := d.readByte()
		if err != nil {
			return false, err
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyBytes(b))
	case '\x8e', '\x96':
		n, err := d.readUint64()
		if err != nil {
			return false, err
		}
		if n > 1<<28 {
			return false, errors.New("BINBYTES8 too large")
		}
		b, err := d.read(int(n))
		if err != nil {
			return false, err
		}
		d.push(pyBytes(b))

	case 'c':
		module, err := d.readLine()
		if err != nil {
			return false, err
		}
		name, err := d.readLine()
		if err != nil {
			return false, err
		}
		d.push(makeCallable(module, name))
	case '\x93':
		name, err := d.pop()
		if err != nil {
			return false, err
		}
		module, err := d.pop()
		if err != nil {
			return false, err
		}
		ns, ok1 := asString(name)
		ms, ok2 := asString(module)
		if !ok1 || !ok2 {
			return false, errors.New("STACK_GLOBAL got non-string names")
		}
		d.push(makeCallable(ms, ns))
	case 'R':
		args, err := d.pop()
		if err != nil {
			return false, err
		}
		fn, err := d.pop()
		if err != nil {
			return false, err
		}
		v, err := applyCallable(fn, args)
		if err != nil {
			return false, err
		}
		d.push(v)
	case 'b':
		if _, err := d.pop(); err != nil {
			return false, err
		}

	case 'p', 'q', 'r':
		var idx int
		if op == 'p' {
			line, err := d.readLine()
			if err != nil {
				return false, err
			}
			n, err := strconv.Atoi(strings.TrimSpace(line))
			if err != nil {
				return false, err
			}
			idx = n
		} else if op == 'q' {
			b, err := d.readByte()
			if err != nil {
				return false, err
			}
			idx = int(b)
		} else {
			n, err := d.readUint32()
			if err != nil {
				return false, err
			}
			idx = int(n)
		}
		if err := d.memoize(idx); err != nil {
			return false, err
		}
	case '\x94':
		if err := d.autoMemo(); err != nil {
			return false, err
		}
	case 'g':
		line, err := d.readLine()
		if err != nil {
			return false, err
		}
		n, err := strconv.Atoi(strings.TrimSpace(line))
		if err != nil {
			return false, err
		}
		if err := d.getMemo(n); err != nil {
			return false, err
		}
	case 'h':
		b, err := d.readByte()
		if err != nil {
			return false, err
		}
		if err := d.getMemo(int(b)); err != nil {
			return false, err
		}
	case 'j':
		n, err := d.readUint32()
		if err != nil {
			return false, err
		}
		if err := d.getMemo(int(n)); err != nil {
			return false, err
		}

	case ']':
		d.push(pyList{})
	case 'l':
		items, err := d.popMark()
		if err != nil {
			return false, err
		}
		d.push(pyList(items))
	case 'a':
		v, err := d.pop()
		if err != nil {
			return false, err
		}
		if len(d.stack) == 0 {
			return false, errors.New("APPEND with no list")
		}
		list, ok := d.stack[len(d.stack)-1].(pyList)
		if !ok {
			return false, errors.New("APPEND target is not a list")
		}
		d.stack[len(d.stack)-1] = append(list, v)
	case 'e':
		items, err := d.popMark()
		if err != nil {
			return false, err
		}
		if len(d.stack) == 0 {
			return false, errors.New("APPENDS with no list")
		}
		list, ok := d.stack[len(d.stack)-1].(pyList)
		if !ok {
			return false, errors.New("APPENDS target is not a list")
		}
		d.stack[len(d.stack)-1] = append(list, items...)

	case ')':
		d.push(pyTuple{})
	case 't':
		items, err := d.popMark()
		if err != nil {
			return false, err
		}
		d.push(pyTuple(items))
	case '\x85', '\x86', '\x87':
		n := int(op) - int('\x84')
		if len(d.stack) < n {
			return false, errors.New("TUPLE1/2/3 stack underflow")
		}
		items := append(pyTuple{}, d.stack[len(d.stack)-n:]...)
		d.stack = d.stack[:len(d.stack)-n]
		d.push(items)

	case '}':
		d.push(newPyDict())
	case 'd':
		items, err := d.popMark()
		if err != nil {
			return false, err
		}
		dict, err := dictFromItems(items)
		if err != nil {
			return false, err
		}
		d.push(dict)
	case 's':
		v, err := d.pop()
		if err != nil {
			return false, err
		}
		k, err := d.pop()
		if err != nil {
			return false, err
		}
		if len(d.stack) == 0 {
			return false, errors.New("SETITEM with no dict")
		}
		dict, ok := d.stack[len(d.stack)-1].(*pyDict)
		if !ok {
			return false, errors.New("SETITEM target is not a dict")
		}
		dict.set(k, v)
	case 'u':
		items, err := d.popMark()
		if err != nil {
			return false, err
		}
		if len(d.stack) == 0 {
			return false, errors.New("SETITEMS with no dict")
		}
		dict, ok := d.stack[len(d.stack)-1].(*pyDict)
		if !ok {
			return false, errors.New("SETITEMS target is not a dict")
		}
		if len(items)%2 != 0 {
			return false, errors.New("odd number of items for SETITEMS")
		}
		for i := 0; i < len(items); i += 2 {
			dict.set(items[i], items[i+1])
		}

	case 'o', 'i', 'P', 'Q', '\x81', '\x82', '\x83', '\x84', '\x8f', '\x90', '\x91', '\x92', '\x97', '\x98':
		return false, fmt.Errorf("opcode 0x%02x is not allowed in a restricted RPA index", op)

	default:
		return false, fmt.Errorf("unsupported opcode 0x%02x", op)
	}
	return false, nil
}
