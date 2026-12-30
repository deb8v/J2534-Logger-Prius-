package main

import (
	"encoding/binary"
	"fmt"
	"testing"
)

func TestFrames(t *testing.T) {
	var got string
	emit := func(u uint64, id, k string, l int, b []byte, s string) {
		got += fmt.Sprintf("%d:%s:%s:%d:%X:%s/", u, id, k, l, b, s)
	}
	d := decoder{}
	for _, b := range []byte("t1232CAFE\rT18ABCDEF0\rr0018\rt7771ZZ\r") {
		if e := d.feed([]byte{b}, 8, emit); e != nil {
			t.Fatal(e)
		}
	}
	if got != "8:123:DATA:2:CAFE:/8:18ABCDEF:DATA:0::/8:001:RTR:8::/" || d.bad != 1 {
		t.Fatal(got)
	}
	got = ""
	d = decoder{turbo: true}
	for i, s := range []uint32{7, 9} {
		b := make([]byte, 21)
		binary.LittleEndian.PutUint32(b, 0xfffffff0+uint32(i)*32)
		binary.LittleEndian.PutUint32(b[4:], 0x98abcdef)
		binary.LittleEndian.PutUint32(b[8:], s)
		b[12] = 1
		b[13] = 0xff
		for _, v := range b {
			if e := d.feed([]byte{v}, 0, emit); e != nil {
				t.Fatal(e)
			}
		}
	}
	if got != "0:18ABCDEF:DATA:1:FF:7/32:18ABCDEF:DATA:1:FF:9/" || d.gap != 1 {
		t.Fatal(got)
	}
}
