package server

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/0uwl/ztp-cli/internal/files"
)

const (
	imageName = "cat9k_iosxe.17.09.04a.SPA.bin"
	imageSize = 32 << 20 // big enough that an aborted client can't fit it all in socket buffers
)

type syncBuf struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (s *syncBuf) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}

func (s *syncBuf) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.String()
}

type fixture struct {
	t      *testing.T
	app    *App
	srv    *httptest.Server
	log    *syncBuf
	image  string
	config string
	dir    string
}

func served(t *testing.T, mutate ...func(*fixture)) *fixture {
	t.Helper()
	dir := t.TempDir()
	f := &fixture{t: t, log: &syncBuf{}, dir: dir, image: filepath.Join(dir, imageName), config: filepath.Join(dir, "day0.cfg")}
	if err := os.WriteFile(f.image, bytes.Repeat([]byte("0123456789abcdef"), imageSize/16), 0o644); err != nil {
		t.Fatal(err)
	}
	os.WriteFile(f.config, []byte("hostname ztp-test\n"), 0o644)
	img, _ := files.NewServedFile(f.image)
	cfg, _ := files.NewServedFile(f.config)
	app, err := NewApp(&files.Plan{Image: img, Config: cfg, Version: "17.09.04a"}, "", nil, false, NewLogger(f.log))
	if err != nil {
		t.Fatal(err)
	}
	f.app = app
	for _, m := range mutate {
		m(f)
	}
	f.srv = httptest.NewServer(f.app)
	t.Cleanup(f.srv.Close)
	return f
}

func (f *fixture) addr() string { return f.srv.Listener.Addr().String() }

func (f *fixture) req(method, path string, body []byte, headers map[string]string) (*http.Response, []byte) {
	f.t.Helper()
	r, _ := http.NewRequest(method, f.srv.URL+path, bytes.NewReader(body))
	if body == nil {
		r.Body = nil
	}
	for k, v := range headers {
		if k == "Host" {
			r.Host = v
		} else {
			r.Header.Set(k, v)
		}
	}
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(r)
	if err != nil {
		f.t.Fatal(err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	return resp, data
}

// raw sends a request line exactly as given and returns the status code.
func (f *fixture) raw(requestLine string) int {
	f.t.Helper()
	c, err := net.Dial("tcp", f.addr())
	if err != nil {
		f.t.Fatal(err)
	}
	defer c.Close()
	fmt.Fprintf(c, "%s\r\nHost: %s\r\nConnection: close\r\n\r\n", requestLine, f.addr())
	resp, err := http.ReadResponse(bufio.NewReader(c), nil)
	if err != nil {
		f.t.Fatal(err)
	}
	return resp.StatusCode
}

func (f *fixture) waitFor(text string) string {
	f.t.Helper()
	end := time.Now().Add(5 * time.Second)
	for time.Now().Before(end) {
		if out := f.log.String(); strings.Contains(out, text) {
			return out
		}
		time.Sleep(20 * time.Millisecond)
	}
	f.t.Fatalf("%q not in log:\n%s", text, f.log.String())
	return ""
}

func TestScriptRendered(t *testing.T) {
	f := served(t)
	r, body := f.req("GET", "/ztp.py", nil, nil)
	if r.StatusCode != 200 || !strings.Contains(string(body), f.addr()) || r.Header.Get("Server") != "ztp" {
		t.Fatalf("status %d", r.StatusCode)
	}
	if r.Header.Get("Content-Type") != "text/x-python; charset=utf-8" {
		t.Fatal(r.Header.Get("Content-Type"))
	}
	f.waitFor("STATE script fetched (server address " + f.addr() + ")")
}

func TestScriptHostHeaderAndBadHost(t *testing.T) {
	f := served(t)
	_, body := f.req("GET", "/ztp.py", nil, map[string]string{"Host": "10.1.2.3:9000"})
	if !strings.Contains(string(body), `"http://10.1.2.3:9000"`) {
		t.Fatal("Host header not used")
	}
	// net/http itself refuses Host headers with characters like quotes; ours catches the rest.
	c, _ := net.Dial("tcp", f.addr())
	defer c.Close()
	fmt.Fprint(c, "GET /ztp.py HTTP/1.1\r\nHost: x\"; import os #\r\n\r\n")
	if resp, err := http.ReadResponse(bufio.NewReader(c), nil); err != nil || resp.StatusCode != 400 {
		t.Fatalf("resp %v err %v", resp, err)
	}
	if r, _ := f.req("GET", "/ztp.py", nil, map[string]string{"Host": "a_b"}); r.StatusCode != 400 {
		t.Fatalf("status %d", r.StatusCode)
	}
	f.waitFor("400  bad Host header")
}

func TestMissingHostFallsBackToLocalAddress(t *testing.T) {
	f := served(t)
	c, _ := net.Dial("tcp", f.addr())
	defer c.Close()
	fmt.Fprint(c, "GET /ztp.py HTTP/1.0\r\n\r\n")
	body, _ := io.ReadAll(c)
	if !strings.Contains(string(body), `"http://`+f.addr()+`"`) {
		t.Fatalf("local address not used:\n%.300s", body)
	}
}

func TestAdvertiseOverridesHost(t *testing.T) {
	f := served(t, func(f *fixture) { f.app.Advertise = "192.0.2.9:80" })
	_, body := f.req("GET", "/ztp.py", nil, map[string]string{"Host": "10.1.2.3:9000"})
	if !strings.Contains(string(body), "http://192.0.2.9:80") {
		t.Fatal("advertise not used")
	}
}

func TestImageStreamed(t *testing.T) {
	f := served(t)
	r, body := f.req("GET", "/image/"+imageName, nil, nil)
	want, _ := os.ReadFile(f.image)
	if r.StatusCode != 200 || r.ContentLength != int64(len(want)) || !bytes.Equal(body, want) {
		t.Fatalf("status %d len %d", r.StatusCode, len(body))
	}
	out := f.waitFor("complete")
	if !strings.Contains(out, "200  started, 32.0 MB") || !strings.Contains(out, "STATE image fetched") {
		t.Fatal(out)
	}
}

func TestConfigAndHead(t *testing.T) {
	f := served(t)
	r, body := f.req("GET", "/config/day0.cfg", nil, nil)
	if r.StatusCode != 200 || string(body) != "hostname ztp-test\n" {
		t.Fatalf("status %d body %q", r.StatusCode, body)
	}
	r, body = f.req("HEAD", "/config/day0.cfg", nil, nil)
	if r.StatusCode != 200 || len(body) != 0 || r.Header.Get("Content-Length") != "18" {
		t.Fatalf("status %d body %q len %q", r.StatusCode, body, r.Header.Get("Content-Length"))
	}
	f.waitFor("HEAD /config/day0.cfg  200")
}

func Test404(t *testing.T) {
	f := served(t)
	for _, p := range []string{
		"/", "/image/", "/image", "/nope", "/image/../../etc/passwd", "/image/%2e%2e/%2e%2e/etc/passwd",
		"/image/..%2f..%2fetc%2fpasswd", "/config/../day0.cfg", "//etc/passwd", "/image/other.bin",
		"/image/cat9k_iosxe.17.09.04a.SPA.bin/", "/config/day0%2Ecfg",
	} {
		if code := f.raw("GET " + p + " HTTP/1.1"); code != 404 {
			t.Errorf("%s: status %d", p, code)
		}
	}
	f.waitFor("GET /nope  404")
}

func TestPlusIsPercentEncodedInRoutes(t *testing.T) {
	f := served(t, func(f *fixture) {
		p := filepath.Join(f.dir, "a+b.cfg")
		os.WriteFile(p, []byte("x"), 0o644)
		sf, _ := files.NewServedFile(p)
		app, err := NewApp(&files.Plan{Config: sf}, "", nil, false, f.app.Log)
		if err != nil {
			t.Fatal(err)
		}
		f.app = app
	})
	// The device script uses urllib.parse.quote, which turns '+' into %2B.
	if code := f.raw("GET /config/a%2Bb.cfg HTTP/1.1"); code != 200 {
		t.Fatalf("status %d", code)
	}
	if code := f.raw("GET /config/a+b.cfg HTTP/1.1"); code != 404 {
		t.Fatalf("status %d", code)
	}
}

func TestConcurrentDownloads(t *testing.T) {
	f := served(t)
	want, _ := os.ReadFile(f.image)
	var wg sync.WaitGroup
	ok := make([]bool, 4)
	for i := range ok {
		wg.Add(1)
		go func() {
			defer wg.Done()
			resp, err := http.Get(f.srv.URL + "/image/" + imageName)
			if err != nil {
				return
			}
			defer resp.Body.Close()
			body, _ := io.ReadAll(resp.Body)
			ok[i] = bytes.Equal(body, want)
		}()
	}
	wg.Wait()
	for i, o := range ok {
		if !o {
			t.Errorf("download %d differs", i)
		}
	}
}

func TestAbortedTransferLoggedAndServerSurvives(t *testing.T) {
	f := served(t)
	c, err := net.Dial("tcp", f.addr())
	if err != nil {
		t.Fatal(err)
	}
	fmt.Fprintf(c, "GET /image/%s HTTP/1.0\r\n\r\n", imageName)
	c.Read(make([]byte, 1024))
	c.(*net.TCPConn).SetLinger(0) // close with RST
	c.Close()
	f.waitFor("aborted by client after")
	if r, _ := f.req("GET", "/config/day0.cfg", nil, nil); r.StatusCode != 200 {
		t.Fatalf("status %d", r.StatusCode)
	}
}

func TestEventOK(t *testing.T) {
	f := served(t)
	body, _ := json.Marshal(map[string]string{"serial": "FCW1234ABCD", "stage": "config_applied", "message": "hi é"})
	r, _ := f.req("POST", "/event", body, map[string]string{"Content-Type": "application/json"})
	if r.StatusCode != 200 || !r.Close {
		t.Fatalf("status %d close %v", r.StatusCode, r.Close)
	}
	f.waitFor(`FCW1234ABCD  EVENT stage=config_applied msg="hi \u00e9"`)
}

func TestDeviceRegisteredAndSerialInLogs(t *testing.T) {
	f := served(t)
	f.req("POST", "/event", []byte(`{"serial": "FCW1", "stage": "started", "model": "C9300", "version": "17.9.4a"}`), nil)
	f.waitFor("127.0.0.1  DEVICE registered serial=FCW1 model=C9300 version=17.9.4a")
	if f.app.Clients.Who("127.0.0.1") != "FCW1" {
		t.Fatal("not registered")
	}
	f.req("GET", "/config/day0.cfg", nil, nil)
	out := f.waitFor("STATE config fetched")
	if !strings.Contains(out, "FCW1  STATE config fetched") || strings.Contains(out, "127.0.0.1  STATE") {
		t.Fatal(out)
	}
	// Same info again: no second registration line.
	f.req("POST", "/event", []byte(`{"serial": "FCW1", "stage": "x", "model": "C9300", "version": "17.9.4a"}`), nil)
	f.waitFor("EVENT stage=x")
	if strings.Count(f.log.String(), "DEVICE registered") != 1 {
		t.Fatal("registered twice")
	}
}

func TestEventNonStringFieldsLikePython(t *testing.T) {
	f := served(t)
	f.req("POST", "/event", []byte(`{"serial": "S1", "stage": "s", "model": 5, "version": null, "message": true}`), nil)
	f.waitFor(`DEVICE registered serial=S1 model=5 version=None`)
	f.waitFor(`S1  EVENT stage=s msg="True"`)
}

func TestEventMalformed(t *testing.T) {
	for _, body := range []string{"not json", "[]", `{"serial": "x"}`, `{"stage": 5}`, "\xff\xfe", "", `{"stage":"a"} x`, `{"stage":"\xff"}`} {
		f := served(t)
		r, _ := f.req("POST", "/event", []byte(body), nil)
		if r.StatusCode != 400 {
			t.Errorf("%q: status %d", body, r.StatusCode)
		}
		f.waitFor("POST /event  400")
	}
	f := served(t)
	big := append([]byte(`{"stage":"`), bytes.Repeat([]byte("a"), MaxEventBytes)...)
	if r, _ := f.req("POST", "/event", append(big, `"}`...), nil); r.StatusCode != 400 {
		t.Errorf("oversized: status %d", r.StatusCode)
	}
}

func TestPostOtherPath404AndOtherMethods501(t *testing.T) {
	f := served(t)
	if r, _ := f.req("POST", "/ztp.py", []byte("{}"), nil); r.StatusCode != 404 {
		t.Fatalf("status %d", r.StatusCode)
	}
	if r, _ := f.req("PUT", "/ztp.py", []byte("{}"), nil); r.StatusCode != 501 {
		t.Fatalf("status %d", r.StatusCode)
	}
}

func TestPlanDefaultAndBadSerial(t *testing.T) {
	f := served(t)
	r, body := f.req("GET", "/plan?serial=ABC123", nil, nil)
	var plan struct {
		Version string
		Image   struct{ Name string }
		Config  struct{ MD5 string }
	}
	json.Unmarshal(body, &plan)
	if r.StatusCode != 200 || plan.Version != "17.09.04a" || plan.Image.Name != imageName || plan.Config.MD5 != f.app.Default.Config.MD5 {
		t.Fatalf("status %d plan %+v", r.StatusCode, plan)
	}
	if r.Header.Get("Content-Type") != "application/json" {
		t.Fatal(r.Header.Get("Content-Type"))
	}
	for _, q := range []string{"", "?serial=", "?serial=a%20b", "?serial=" + strings.Repeat("A", 33)} {
		if r, _ := f.req("GET", "/plan"+q, nil, nil); r.StatusCode != 400 {
			t.Errorf("%q: status %d", q, r.StatusCode)
		}
	}
	f.waitFor("PLAN image=" + imageName + " config=day0.cfg")
}

func TestPlanPerDeviceAndExclusive(t *testing.T) {
	var other string
	setup := func(exclusive bool) func(*fixture) {
		return func(f *fixture) {
			other = filepath.Join(f.dir, "cat9k_iosxe.17.12.01.SPA.bin")
			os.WriteFile(other, bytes.Repeat([]byte("o"), 10), 0o644)
			sf, _ := files.NewServedFile(other)
			app, err := NewApp(f.app.Default, "", map[string]*files.Plan{"FOC1": {Image: sf, Version: "17.12.01"}}, exclusive, f.app.Log)
			if err != nil {
				t.Fatal(err)
			}
			f.app = app
		}
	}
	f := served(t, setup(false))
	_, body := f.req("GET", "/plan?serial=foc1", nil, nil) // case-insensitive
	if !strings.Contains(string(body), `"name":"cat9k_iosxe.17.12.01.SPA.bin"`) || !strings.Contains(string(body), `"config":null`) {
		t.Fatal(string(body))
	}
	f.waitFor("PLAN image=cat9k_iosxe.17.12.01.SPA.bin config=None")
	want, _ := os.ReadFile(other)
	if _, b := f.req("GET", "/image/cat9k_iosxe.17.12.01.SPA.bin", nil, nil); !bytes.Equal(b, want) {
		t.Fatal("per-device image not served")
	}
	if _, b := f.req("GET", "/plan?serial=FOC2", nil, nil); !strings.Contains(string(b), imageName) {
		t.Fatal(string(b))
	}
	f = served(t, setup(true))
	if r, _ := f.req("GET", "/plan?serial=FOC2", nil, nil); r.StatusCode != 404 {
		t.Fatalf("status %d", r.StatusCode)
	}
	f.waitFor("serial not in device list")
}

func TestSameNameDifferentFilesRejected(t *testing.T) {
	dir := t.TempDir()
	var sfs []*files.ServedFile
	for _, d := range []string{"a", "b"} {
		os.Mkdir(filepath.Join(dir, d), 0o755)
		p := filepath.Join(dir, d, "x.bin")
		os.WriteFile(p, []byte(d), 0o644)
		sf, _ := files.NewServedFile(p)
		sfs = append(sfs, sf)
	}
	_, err := NewApp(&files.Plan{Image: sfs[0], Version: "1"}, "", map[string]*files.Plan{"S": {Image: sfs[1], Version: "1"}}, false, NewLogger(io.Discard))
	if err == nil || !strings.Contains(err.Error(), "two different image files are named x.bin") {
		t.Fatalf("got %v", err)
	}
}

func TestFirstContactLoggedOnce(t *testing.T) {
	f := served(t)
	f.req("GET", "/nope", nil, nil)
	f.req("GET", "/nope", nil, nil)
	f.waitFor("127.0.0.1  first contact")
	if strings.Count(f.log.String(), "first contact") != 1 {
		t.Fatal(f.log.String())
	}
}
