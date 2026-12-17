package cli

import (
	"bytes"
	"crypto/md5"
	"encoding/hex"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/0uwl/ztp-cli/internal/server"
)

type result struct {
	code        int
	out, errOut string
	app         *server.App
}

// run starts Main and stops the server as soon as it is ready.
func run(t *testing.T, args ...string) result {
	t.Helper()
	var out, errOut bytes.Buffer
	stop := make(chan struct{})
	var app *server.App
	code := Main(args, Env{Stdout: &out, Stderr: &errOut, Stop: stop, OnReady: func(a *server.App, _ net.Addr) {
		app = a
		close(stop)
	}})
	return result{code, out.String(), errOut.String(), app}
}

func fixtures(t *testing.T) (img, cfg, dir string) {
	dir = t.TempDir()
	img = filepath.Join(dir, "cat9k_iosxe.17.09.04a.SPA.bin")
	cfg = filepath.Join(dir, "day0.cfg")
	os.WriteFile(img, bytes.Repeat([]byte("x"), 1000), 0o644)
	os.WriteFile(cfg, []byte("hostname a\n"), 0o644)
	return
}

func md5hex(t *testing.T, path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	sum := md5.Sum(data)
	return hex.EncodeToString(sum[:])
}

func TestVersion(t *testing.T) {
	r := run(t, "--version")
	if r.code != 0 || r.out != "ztp "+Version+"\n" {
		t.Fatalf("%+v", r)
	}
}

func TestHelp(t *testing.T) {
	r := run(t, "--help")
	if r.code != 0 || !strings.Contains(r.out, "-version-override") {
		t.Fatalf("%+v", r)
	}
}

func TestUsageErrors(t *testing.T) {
	img, cfg, _ := fixtures(t)
	for _, args := range [][]string{
		{"--image", img, "--config", cfg, "--exclusive"}, // --exclusive needs --devices
		{"--port", "0"}, // nothing to serve
		{"--image", img, "--md5", "xyz"},
		{"--config", cfg, "--md5", strings.Repeat("0", 32)}, // nothing to check it against
		{"--nope"},
		{"--port", "x", "--image", img},
		{"--image", img, "stray"},
	} {
		if r := run(t, args...); r.code != 2 || !strings.Contains(r.errOut, "ztp: error: ") {
			t.Errorf("%v: %+v", args, r)
		}
	}
}

func TestEnvDefaults(t *testing.T) {
	img, cfg, _ := fixtures(t)
	t.Setenv("ZTP_IMAGE", img)
	t.Setenv("ZTP_CONFIG", cfg)
	if r := run(t, "--port", "0"); r.code != 0 || r.app.Default.Image == nil || r.app.Default.Config == nil {
		t.Fatalf("%+v", r)
	}
}

func TestMissingFiles(t *testing.T) {
	img, cfg, dir := fixtures(t)
	if r := run(t, "--image", filepath.Join(dir, "nope.bin"), "--config", cfg); r.code != 1 || !strings.Contains(r.errOut, "not a file") {
		t.Fatalf("%+v", r)
	}
	if r := run(t, "--image", img, "--config", dir); r.code != 1 || !strings.Contains(r.errOut, "not a file") {
		t.Fatalf("%+v", r)
	}
}

func TestUnreadableFile(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root can read anything")
	}
	img, cfg, _ := fixtures(t)
	os.Chmod(cfg, 0)
	if r := run(t, "--image", img, "--config", cfg, "--port", "0"); r.code != 1 || !strings.Contains(r.errOut, "not readable") {
		t.Fatalf("%+v", r)
	}
}

func TestUnparseableVersionNeedsOverride(t *testing.T) {
	_, cfg, dir := fixtures(t)
	odd := filepath.Join(dir, "firmware.bin")
	os.WriteFile(odd, []byte("x"), 0o644)
	if r := run(t, "--image", odd, "--config", cfg, "--port", "0"); r.code != 1 || !strings.Contains(r.errOut, "--version-override") {
		t.Fatalf("%+v", r)
	}
	r := run(t, "--image", odd, "--config", cfg, "--port", "0", "--version-override", "1.2.3")
	if r.code != 0 || !strings.Contains(r.out, "target version: 1.2.3") {
		t.Fatalf("%+v", r)
	}
}

func TestUnsafeFilename(t *testing.T) {
	_, cfg, dir := fixtures(t)
	bad := filepath.Join(dir, "my image.bin")
	os.WriteFile(bad, []byte("x"), 0o644)
	if r := run(t, "--image", bad, "--config", cfg, "--version-override", "1"); r.code != 1 || !strings.Contains(r.errOut, "filename may only") {
		t.Fatalf("%+v", r)
	}
}

func TestBadPortAndAdvertise(t *testing.T) {
	img, _, _ := fixtures(t)
	if r := run(t, "--image", img, "--port", "70000"); r.code != 1 || !strings.Contains(r.errOut, "--port must be 0-65535") {
		t.Fatalf("%+v", r)
	}
	if r := run(t, "--image", img, "--advertise", "a b"); r.code != 1 || !strings.Contains(r.errOut, "--advertise must look like") {
		t.Fatalf("%+v", r)
	}
}

func TestPortInUse(t *testing.T) {
	img, cfg, _ := fixtures(t)
	l, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	port := strconv.Itoa(l.Addr().(*net.TCPAddr).Port)
	r := run(t, "--image", img, "--config", cfg, "--bind", "127.0.0.1", "--port", port)
	if r.code != 1 || !strings.Contains(r.errOut, "cannot bind 127.0.0.1:"+port+": Address already in use") {
		t.Fatalf("%+v", r)
	}
}

func TestBannerAndCleanShutdown(t *testing.T) {
	img, cfg, _ := fixtures(t)
	r := run(t, "--image", img, "--config", cfg, "--port", "0")
	if r.code != 0 {
		t.Fatalf("%+v", r)
	}
	for _, want := range []string{"ztp " + Version + "\n", "hashing files...\n", "image: cat9k_iosxe.17.09.04a.SPA.bin  1000 B (1000 bytes)\n  md5    ",
		"  sha256 ", "config: day0.cfg  11 B (11 bytes)", "target version: 17.09.04a\n", "/ztp.py", "(all interfaces)", "Ctrl-C to stop.\n", "INFO  shutting down\n"} {
		if !strings.Contains(r.out, want) {
			t.Errorf("banner lacks %q:\n%s", want, r.out)
		}
	}
	if strings.Contains(r.out, "other serials") || strings.Contains(r.out, "supplied MD5") {
		t.Error(r.out)
	}
}

func TestBindAddressBanner(t *testing.T) {
	img, _, _ := fixtures(t)
	r := run(t, "--image", img, "--bind", "127.0.0.1", "--port", "0")
	if r.code != 0 || !strings.Contains(r.out, "listening on 127.0.0.1:") || !strings.Contains(r.out, "point DHCP option 67 at: http://127.0.0.1:") {
		t.Fatalf("%+v", r)
	}
}

func TestDevicesCSV(t *testing.T) {
	img, cfg, dir := fixtures(t)
	img2 := filepath.Join(dir, "cat9k_iosxe.17.12.01.SPA.bin")
	os.WriteFile(img2, []byte("y"), 0o644)
	csv := filepath.Join(dir, "devices.csv")
	os.WriteFile(csv, []byte(fmt.Sprintf("# comment\nfoc1,%s,,%s\n\nFOC2,%s\n", img, cfg, filepath.Base(img2))), 0o644) // 2nd path is relative to the CSV
	r := run(t, "--devices", csv, "--exclusive", "--port", "0")                                                         // no --image/--config needed
	if r.code != 0 {
		t.Fatalf("%+v", r)
	}
	a := r.app
	if len(a.Devices) != 2 || a.Devices["FOC1"] == nil || !a.Exclusive || a.Default != nil {
		t.Fatalf("%+v", a)
	}
	if a.Devices["FOC2"].Config != nil || a.Devices["FOC2"].Version != "17.12.01" {
		t.Fatalf("%+v", a.Devices["FOC2"])
	}
	for _, want := range []string{
		"device FOC1: image cat9k_iosxe.17.09.04a.SPA.bin (17.09.04a), config day0.cfg\n",
		"device FOC2: image cat9k_iosxe.17.12.01.SPA.bin (17.12.01), config none (skipped)\n",
		"other serials: refused (--exclusive)\n",
	} {
		if !strings.Contains(r.out, want) {
			t.Errorf("lacks %q:\n%s", want, r.out)
		}
	}
	if !strings.Contains(r.out, "device FOC1") || strings.Index(r.out, "device FOC1") > strings.Index(r.out, "device FOC2") {
		t.Error("devices not in CSV order")
	}
}

func TestDevicesCSVOtherSerials(t *testing.T) {
	img, cfg, dir := fixtures(t)
	csv := filepath.Join(dir, "d.csv")
	os.WriteFile(csv, []byte("FOC1,"+img+"\n"), 0o644)
	if r := run(t, "--devices", csv, "--config", cfg, "--port", "0"); !strings.Contains(r.out, "other serials: get the --image/--config defaults") {
		t.Fatal(r.out)
	}
	if r := run(t, "--devices", csv, "--port", "0"); !strings.Contains(r.out, "other serials: refused (no defaults)") {
		t.Fatal(r.out)
	}
}

func TestDevicesCSVErrors(t *testing.T) {
	for _, text := range []string{"FOC1\n", "FOC1,a.bin,b,c\n", "bad serial,x.bin\n", "FOC1,x.bin\nfoc1,x.bin\n", "FOC1,missing.bin\n", ""} {
		_, _, dir := fixtures(t)
		csv := filepath.Join(dir, "d.csv")
		os.WriteFile(csv, []byte(text), 0o644)
		if r := run(t, "--devices", csv, "--port", "0"); r.code != 1 {
			t.Errorf("%q: %+v", text, r)
		}
	}
}

func TestImageOnlyOrConfigOnly(t *testing.T) {
	img, cfg, _ := fixtures(t)
	r := run(t, "--image", img, "--port", "0")
	if r.code != 0 || r.app.Default.Config != nil || r.app.Default.Image == nil {
		t.Fatalf("%+v", r)
	}
	r = run(t, "--config", cfg, "--port", "0") // no image, so no version needed
	if r.code != 0 || r.app.Default.Image != nil || r.app.Default.Version != "" {
		t.Fatalf("%+v", r)
	}
}

func TestMD5Flag(t *testing.T) {
	img, _, _ := fixtures(t)
	good := md5hex(t, img)
	if r := run(t, "--image", img, "--md5", strings.ToUpper(good), "--port", "0"); r.code != 0 || !strings.Contains(r.out, "checksums match") {
		t.Fatalf("%+v", r)
	}
	if r := run(t, "--image", img, "--md5", strings.Repeat("0", 32), "--port", "0"); r.code != 1 || !strings.Contains(r.errOut, "corrupt") {
		t.Fatalf("%+v", r)
	}
}

func TestDevicesCSVMD5Column(t *testing.T) {
	img, cfg, dir := fixtures(t)
	good := md5hex(t, img)
	csv := filepath.Join(dir, "d.csv")
	write := func(s string) { os.WriteFile(csv, []byte(s), 0o644) }
	write(fmt.Sprintf("FOC1,%s,%s,%s\nFOC2,%s,%s\n", img, good, cfg, img, good))
	if r := run(t, "--devices", csv, "--port", "0"); r.code != 0 {
		t.Fatalf("%+v", r)
	}
	write(fmt.Sprintf("FOC1,%s,%s\n", img, strings.Repeat("0", 32)))
	if r := run(t, "--devices", csv, "--port", "0"); r.code != 1 {
		t.Fatalf("%+v", r)
	}
	write(fmt.Sprintf("FOC1,%s,%s\n", img, cfg)) // old column order: config where md5 now goes
	if r := run(t, "--devices", csv, "--port", "0"); r.code != 1 {
		t.Fatalf("%+v", r)
	}
}

func TestSameNameDifferentFiles(t *testing.T) {
	img, _, dir := fixtures(t)
	os.Mkdir(filepath.Join(dir, "sub"), 0o755)
	img2 := filepath.Join(dir, "sub", filepath.Base(img))
	os.WriteFile(img2, []byte("other"), 0o644)
	csv := filepath.Join(dir, "d.csv")
	os.WriteFile(csv, []byte("FOC1,"+img2+"\n"), 0o644)
	if r := run(t, "--devices", csv, "--image", img, "--port", "0"); r.code != 1 || !strings.Contains(r.errOut, "two different image files") {
		t.Fatalf("%+v", r)
	}
}
