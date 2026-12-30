package main

import (
	"bufio"
	"fmt"
	"go.bug.st/serial"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"time"
)

func main() {
	var port string
	if len(os.Args) > 1 {
		port = os.Args[1]
	} else {
		ports, _ := serial.GetPortsList()
		fmt.Println("CAN Reader |", ports)
		fmt.Print("Port (COM7 or 7): ")
		fmt.Scanln(&port)
	}
	if port == "" {
		return
	}
	if port[0] >= '0' && port[0] <= '9' {
		port = "COM" + port
	}
	if e := run(port); e != nil {
		fmt.Println("\nERROR:", e)
	}
	if len(os.Args) == 1 {
		fmt.Println("\nPress Enter to exit")
		fmt.Scanln()
	}
}
func drain(p serial.Port) string {
	var s strings.Builder
	b := make([]byte, 4096)
	for i := 0; i < 32; i++ {
		n, e := p.Read(b)
		if e != nil || n == 0 {
			break
		}
		s.Write(b[:n])
	}
	return s.String()
}
func run(name string) error {
	p, e := serial.Open(name, &serial.Mode{BaudRate: 115200})
	if e != nil {
		return e
	}
	defer p.Close()
	if e = p.SetReadTimeout(40 * time.Millisecond); e != nil {
		return e
	}
	time.Sleep(350 * time.Millisecond)
	send := func(s string) error { _, err := p.Write([]byte(s + "\r")); return err }
	if e = send("C"); e != nil {
		return e
	}
	drain(p)
	if e = send("V"); e != nil {
		return e
	}
	v := strings.TrimSpace(drain(p))
	d := decoder{turbo: strings.Contains(v, "CANBridge Turbo 1.0")}
	if !d.turbo && !strings.Contains(v, "canbridge 1.0") {
		return fmt.Errorf("unknown adapter %q, check port and reconnect", v)
	}
	fmt.Println(v)
	mode, cmd := "SLCAN", "L"
	if d.turbo {
		mode, cmd = "Turbo", "B"
		send("?")
		fmt.Println(strings.TrimSpace(drain(p)))
	}
	dir, err := os.Getwd()
	if err != nil {
		return err
	}
	dir = filepath.Join(dir, "logs")
	if e = os.MkdirAll(dir, 0755); e != nil {
		return e
	}
	path := filepath.Join(dir, time.Now().Format("20060102_150405.000")+"_"+mode+".csv")
	f, e := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if e != nil {
		return e
	}
	defer f.Close()
	w := bufio.NewWriterSize(f, 262144)
	defer w.Flush()
	fmt.Println(path)
	fmt.Println("Listen only | Ctrl+C to stop | latest frame only on screen")
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, os.Interrupt)
	defer signal.Stop(stop)
	if e = send(cmd); e != nil {
		return e
	}
	defer send("C")
	b := make([]byte, 16384)
	n, e := p.Read(b[:1])
	if e != nil || n != 1 || b[0] != 13 {
		return fmt.Errorf("no mode ACK, check MCP2515")
	}
	fmt.Fprintln(w, "time_us;id;type;dlc;data_hex;seq")
	emit := func(t uint64, id, k string, l int, data []byte, s string) {
		fmt.Fprintf(w, "%d;0x%s;%s;%d;% X;%s\r\n", t, id, k, l, data, s)
	}
	start := time.Now()
	last := start
	var prev uint64
	for {
		select {
		case <-stop:
			fmt.Printf("\nSaved %d frames, malformed=%d, trailing bytes=%d\n", d.n, d.bad, len(d.buf))
			if d.turbo {
				send("C")
				drain(p)
				send("?")
				fmt.Println("Sequence gaps:", d.gap, strings.TrimSpace(drain(p)))
			}
			return w.Flush()
		default:
		}
		n, e = p.Read(b)
		if e != nil {
			return e
		}
		if e = d.feed(b[:n], uint64(time.Since(start).Microseconds()), emit); e != nil {
			return e
		}
		if dt := time.Since(last); dt >= time.Second {
			if e = w.Flush(); e != nil {
				return e
			}
			gap := "n/a"
			if d.turbo {
				gap = fmt.Sprint(d.gap)
			}
			fmt.Printf("\rRX %d | %.0f fps | gap %s | bad %d | %-39s", d.n, float64(d.n-prev)/dt.Seconds(), gap, d.bad, d.latest)
			prev = d.n
			last = time.Now()
		}
	}
}
