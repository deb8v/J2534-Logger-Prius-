package main

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"strconv"
)

type decoder struct {
	turbo                bool
	buf                  []byte
	n, bad, gap, elapsed uint64
	last, seq            uint32
	latest               string
}

func (d *decoder) feed(p []byte, host uint64, emit func(uint64, string, string, int, []byte, string)) error {
	d.buf = append(d.buf, p...)
	for {
		var id uint32
		var dlc int
		var data []byte
		var ext, rtr bool
		seq := ""
		ts := host
		if d.turbo {
			if len(d.buf) < 21 {
				return nil
			}
			b := d.buf[:21]
			d.buf = d.buf[21:]
			u := binary.LittleEndian.Uint32
			t, v, s := u(b), u(b[4:]), u(b[8:])
			dlc = int(b[12])
			ext = v>>31 != 0
			rtr = v&0x40000000 != 0
			id = v & 0x1fffffff
			if dlc > 8 || v&0x20000000 != 0 || (!ext && id > 2047) {
				return fmt.Errorf("invalid Turbo record at #%d", d.n+1)
			}
			if d.n > 0 {
				delta := s - d.seq
				if delta == 0 || delta > 0x7fffffff {
					return fmt.Errorf("invalid sequence")
				}
				d.gap += uint64(delta - 1)
				d.elapsed += uint64(t - d.last)
			}
			d.last = t
			d.seq = s
			ts = d.elapsed
			seq = strconv.FormatUint(uint64(s), 10)
			if !rtr {
				data = b[13 : 13+dlc]
			}
		} else {
			i := bytes.IndexByte(d.buf, 13)
			if i < 0 {
				if len(d.buf) > 128 {
					return fmt.Errorf("SLCAN sync lost")
				}
				return nil
			}
			b := d.buf[:i]
			d.buf = d.buf[i+1:]
			if len(b) == 0 {
				continue
			}
			if !bytes.ContainsAny(b[:1], "tTrR") {
				d.bad++
				continue
			}
			ext = b[0] == 'T' || b[0] == 'R'
			rtr = b[0] == 'r' || b[0] == 'R'
			k := 4
			if ext {
				k = 9
			}
			if len(b) <= k {
				d.bad++
				continue
			}
			v, e := strconv.ParseUint(string(b[1:k]), 16, 29)
			id = uint32(v)
			dlc = int(b[k]) - '0'
			size := dlc
			if rtr {
				size = 0
			}
			if e != nil || (!ext && id > 2047) || dlc < 0 || dlc > 8 || len(b) != k+1+2*size {
				d.bad++
				continue
			}
			data = make([]byte, size)
			if _, e = hex.Decode(data, b[k+1:]); e != nil {
				d.bad++
				continue
			}
		}
		label := fmt.Sprintf("%03X", id)
		if ext {
			label = fmt.Sprintf("%08X", id)
		}
		kind := "DATA"
		if rtr {
			kind = "RTR"
		}
		d.n++
		d.latest = fmt.Sprintf("%s [%d] % X", label, dlc, data)
		emit(ts, label, kind, dlc, data, seq)
	}
}
