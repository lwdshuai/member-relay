package adapters

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"math/big"
	"strings"
	"time"
)

const txspCKeyB64Alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"

var (
	txspCKeyTEAKey = [16]byte{
		0x89, 0xbc, 0x47, 0x09, 0x2c, 0xdd, 0x96, 0x71,
		0x45, 0x4b, 0xc1, 0x1e, 0x4d, 0xc1, 0x53, 0x60,
	}
	txspCKeyB64Enc = base64.NewEncoding(txspCKeyB64Alphabet).WithPadding(base64.NoPadding)
)

// TxspCKeyOptions 定义 libckeygenerator.so (ckey.5104.5.1.002 / encryptVer=7.1) 离线生成参数。
type TxspCKeyOptions struct {
	VID      string
	TM       uint32
	AppVer   string
	Platform uint32
	GUID     string
	Mode     uint32 // 默认 20737 (0x5101)
	SdtFrom  string
	Str4     string
	Str5     string
	Str6     string
	PkgName  string // 默认 "com.tencent.qqlive"
	Ints     []int32
	Init300  string
	Init400  string
	SerialNo string // 默认 "null"
	InitA5B8 string
	InitA660 string
	InitA51C string
}

// TxspCKeyDecoded 表示解码后的 cKey 内部明文结构（用于自检与单元测试）。
type TxspCKeyDecoded struct {
	HeaderXorOk bool
	ChecksumOk  bool
	Mode        uint32
	Magic       uint32
	Platform    uint32
	TM          uint32
	SdtFrom     string
	VID         string
	AppVer      string
	GUIDWith4   string
	PkgName     string
}

func txspBKDRHash(data []byte) uint32 {
	var h uint32
	for _, b := range data {
		h = h*131 + uint32(b)
	}
	return h & 0x7fffffff
}

func txspBKDRHashPkt(pkt []byte) uint32 {
	if len(pkt) < 2 {
		return 0
	}
	h := uint32(pkt[1])
	for _, b := range pkt[2:] {
		h = h*131 + uint32(b)
	}
	return h & 0x7fffffff
}

func txspRandByte(maxExclusive int64) byte {
	n, err := rand.Int(rand.Reader, big.NewInt(maxExclusive))
	if err != nil {
		return byte(time.Now().UnixNano() % maxExclusive)
	}
	return byte(n.Int64())
}

func txspTeaEncBlock(v0, v1 uint32, k [4]uint32) (uint32, uint32) {
	const delta uint32 = 0x9e3779b9
	var sum uint32
	for i := 0; i < 16; i++ {
		sum += delta
		v0 += ((v1 << 4) + k[0]) ^ (v1 + sum) ^ ((v1 >> 5) + k[1])
		v1 += ((v0 << 4) + k[2]) ^ (v0 + sum) ^ ((v0 >> 5) + k[3])
	}
	return v0, v1
}

func txspTeaDecBlock(v0, v1 uint32, k [4]uint32) (uint32, uint32) {
	const delta uint32 = 0x9e3779b9
	var sum uint32 = 0xe3779b90 // (delta * 16) & 0xffffffff
	for i := 0; i < 16; i++ {
		v1 -= ((v0 << 4) + k[2]) ^ (v0 + sum) ^ ((v0 >> 5) + k[3])
		v0 -= ((v1 << 4) + k[0]) ^ (v1 + sum) ^ ((v1 >> 5) + k[1])
		sum -= delta
	}
	return v0, v1
}

func txspQQTeaEncrypt(plain []byte, key [16]byte) []byte {
	n := len(plain)
	padLen := (8 - ((n + 10) % 8)) % 8
	buf := make([]byte, 0, 1+padLen+2+n+7)
	r0 := (txspRandByte(255) & 0xf8) | byte(padLen&7)
	buf = append(buf, r0)
	for i := 0; i < padLen+2; i++ {
		buf = append(buf, txspRandByte(255))
	}
	buf = append(buf, plain...)
	buf = append(buf, 0, 0, 0, 0, 0, 0, 0)

	k := [4]uint32{
		binary.BigEndian.Uint32(key[0:4]),
		binary.BigEndian.Uint32(key[4:8]),
		binary.BigEndian.Uint32(key[8:12]),
		binary.BigEndian.Uint32(key[12:16]),
	}
	out := make([]byte, len(buf))
	var prePlain, preCrypt uint64
	for i := 0; i < len(buf); i += 8 {
		p := binary.BigEndian.Uint64(buf[i : i+8])
		x := p ^ preCrypt
		c0, c1 := txspTeaEncBlock(uint32(x>>32), uint32(x), k)
		c := ((uint64(c0) << 32) | uint64(c1)) ^ prePlain
		binary.BigEndian.PutUint64(out[i:i+8], c)
		prePlain = x
		preCrypt = c
	}
	return out
}

func txspQQTeaDecrypt(cipher []byte, key [16]byte) ([]byte, error) {
	if len(cipher) < 16 || len(cipher)%8 != 0 {
		return nil, errors.New("invalid tea cipher length")
	}
	k := [4]uint32{
		binary.BigEndian.Uint32(key[0:4]),
		binary.BigEndian.Uint32(key[4:8]),
		binary.BigEndian.Uint32(key[8:12]),
		binary.BigEndian.Uint32(key[12:16]),
	}
	out := make([]byte, len(cipher))
	var prePlain, preCrypt uint64
	for i := 0; i < len(cipher); i += 8 {
		c := binary.BigEndian.Uint64(cipher[i : i+8])
		x := c ^ prePlain
		p0, p1 := txspTeaDecBlock(uint32(x>>32), uint32(x), k)
		p := (uint64(p0) << 32) | uint64(p1)
		plainBlk := p ^ preCrypt
		binary.BigEndian.PutUint64(out[i:i+8], plainBlk)
		prePlain = p
		preCrypt = c
	}
	padLen := int(out[0] & 7)
	start := 1 + padLen + 2
	if start > len(out)-7 {
		return nil, errors.New("invalid tea padding")
	}
	return out[start : len(out)-7], nil
}

// GenTxspCKey 纯离线生成腾讯视频 cKey（对应 libckeygenerator.so ckey.5104.5.1.002 / encryptVer=7.1）。
func GenTxspCKey(opts TxspCKeyOptions) string {
	if opts.Mode == 0 {
		opts.Mode = 20737
	}
	if opts.TM == 0 {
		opts.TM = uint32(time.Now().Unix())
	}
	if opts.Platform == 0 {
		opts.Platform = 10901
	}
	if opts.AppVer == "" {
		opts.AppVer = "8.9.10.27885"
	}
	if opts.SdtFrom == "" {
		opts.SdtFrom = "v1010"
	}
	if opts.PkgName == "" {
		opts.PkgName = "com.tencent.qqlive"
	}
	if opts.SerialNo == "" {
		opts.SerialNo = "null"
	}

	guid4 := opts.GUID
	if !(strings.HasPrefix(guid4, "4") && len(guid4) == 33) {
		guid4 = "4" + guid4
	}

	pkt := make([]byte, 22, 256)
	binary.BigEndian.PutUint32(pkt[2:6], opts.Mode)
	binary.BigEndian.PutUint32(pkt[6:10], 0x4db92f9a)
	binary.BigEndian.PutUint32(pkt[10:14], opts.Platform)
	binary.BigEndian.PutUint32(pkt[14:18], txspBKDRHash([]byte(opts.Init300)))
	binary.BigEndian.PutUint32(pkt[18:22], opts.TM)

	appendL16 := func(s string) {
		var hdr [2]byte
		binary.BigEndian.PutUint16(hdr[:], uint16(len(s)))
		pkt = append(pkt, hdr[:]...)
		pkt = append(pkt, s...)
	}
	appendU32 := func(v uint32) {
		var b [4]byte
		binary.BigEndian.PutUint32(b[:], v)
		pkt = append(pkt, b[:]...)
	}

	appendL16(opts.Str4)
	appendL16(opts.SdtFrom)
	appendL16(opts.VID)
	appendL16(opts.AppVer)
	appendL16(guid4)

	appendU32(txspBKDRHash([]byte(opts.Init400)))
	appendU32(txspBKDRHash([]byte(opts.SerialNo)))

	var mask uint32
	var validInts []uint32
	for i, v := range opts.Ints {
		if i >= 10 {
			break
		}
		if v != -1 {
			mask |= 1 << uint(i)
			validInts = append(validInts, uint32(v))
		}
	}
	appendU32(mask)
	for _, v := range validInts {
		appendU32(v)
	}

	appendL16(opts.InitA5B8)
	appendL16(opts.PkgName)

	var b5 [8]byte
	if len(opts.Str5) == 16 {
		if decoded, err := hex.DecodeString(opts.Str5); err == nil && len(decoded) == 8 {
			copy(b5[:], decoded)
		}
	} else if len(opts.Str5) == 8 {
		copy(b5[:], opts.Str5)
	}
	pkt = append(pkt, 0x00, 0x08)
	pkt = append(pkt, b5[:]...)

	appendL16(opts.Str6)
	appendL16(opts.InitA660)
	appendL16(opts.InitA51C)

	binary.BigEndian.PutUint16(pkt[0:2], uint16(len(pkt)-2))
	checksum := txspBKDRHashPkt(pkt)
	teaCipher := txspQQTeaEncrypt(pkt, txspCKeyTEAKey)

	r0 := txspRandByte(255)
	r1 := txspRandByte(255)
	r2 := txspRandByte(255)
	r3 := txspRandByte(255)
	out := make([]byte, 0, 8+len(teaCipher)+4)
	out = append(out, r0, r1, r2, r3, r0^0x6a, r1^0x66, r2^0x10, r3^0xfe)
	out = append(out, teaCipher...)
	var tail [4]byte
	binary.BigEndian.PutUint32(tail[:], checksum)
	out = append(out, tail[:]...)

	return txspCKeyB64Enc.EncodeToString(out)
}

// DecodeTxspCKey 解码并校验 encryptVer=7.1 cKey，用于单元测试和离线校验。
func DecodeTxspCKey(ckey string) (*TxspCKeyDecoded, error) {
	raw, err := txspCKeyB64Enc.DecodeString(ckey)
	if err != nil {
		return nil, err
	}
	if len(raw) < 28 {
		return nil, errors.New("ckey too short")
	}
	hdrXorOk := (raw[0]^raw[4]) == 0x6a &&
		(raw[1]^raw[5]) == 0x66 &&
		(raw[2]^raw[6]) == 0x10 &&
		(raw[3]^raw[7]) == 0xfe
	teaCipher := raw[8 : len(raw)-4]
	tailSum := binary.BigEndian.Uint32(raw[len(raw)-4:])
	plain, err := txspQQTeaDecrypt(teaCipher, txspCKeyTEAKey)
	if err != nil {
		return nil, err
	}
	if len(plain) < 22 {
		return nil, errors.New("plain too short")
	}
	calcSum := txspBKDRHashPkt(plain)

	pos := 22
	readL16 := func() (string, error) {
		if pos+2 > len(plain) {
			return "", errors.New("truncated l16")
		}
		l := int(binary.BigEndian.Uint16(plain[pos : pos+2]))
		pos += 2
		if pos+l > len(plain) {
			return "", errors.New("truncated l16 body")
		}
		s := string(plain[pos : pos+l])
		pos += l
		return s, nil
	}
	readU32 := func() (uint32, error) {
		if pos+4 > len(plain) {
			return 0, errors.New("truncated u32")
		}
		v := binary.BigEndian.Uint32(plain[pos : pos+4])
		pos += 4
		return v, nil
	}

	if _, err := readL16(); err != nil { // str4
		return nil, err
	}
	sdtfrom, err := readL16()
	if err != nil {
		return nil, err
	}
	vid, err := readL16()
	if err != nil {
		return nil, err
	}
	appver, err := readL16()
	if err != nil {
		return nil, err
	}
	guid4, err := readL16()
	if err != nil {
		return nil, err
	}
	if _, err := readU32(); err != nil { // h400
		return nil, err
	}
	if _, err := readU32(); err != nil { // h_serial
		return nil, err
	}
	mask, err := readU32()
	if err != nil {
		return nil, err
	}
	for bit := 0; bit < 10; bit++ {
		if mask&(1<<uint(bit)) != 0 {
			if _, err := readU32(); err != nil {
				return nil, err
			}
		}
	}
	if _, err := readL16(); err != nil { // init_a5b8
		return nil, err
	}
	pkgName, err := readL16()
	if err != nil {
		return nil, err
	}

	return &TxspCKeyDecoded{
		HeaderXorOk: hdrXorOk,
		ChecksumOk:  tailSum == calcSum,
		Mode:        binary.BigEndian.Uint32(plain[2:6]),
		Magic:       binary.BigEndian.Uint32(plain[6:10]),
		Platform:    binary.BigEndian.Uint32(plain[10:14]),
		TM:          binary.BigEndian.Uint32(plain[18:22]),
		SdtFrom:     sdtfrom,
		VID:         vid,
		AppVer:      appver,
		GUIDWith4:   guid4,
		PkgName:     pkgName,
	}, nil
}
