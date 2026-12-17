// Package cli is the command line entry point: flag parsing, startup validation, banner.
package cli

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"unicode"

	"github.com/0uwl/ztp-cli/internal/files"
	"github.com/0uwl/ztp-cli/internal/server"
)

// Version is set at release time with -ldflags "-X github.com/0uwl/ztp-cli/internal/cli.Version=...".
var Version = "0.2.0"

// Env is what Main needs from the outside world.
type Env struct {
	Stdout, Stderr io.Writer
	Stop           <-chan struct{} // closed on Ctrl-C / SIGTERM
	// OnReady, if set, is called once the server is accepting connections (tests use it).
	OnReady func(app *server.App, addr net.Addr)
}

type options struct {
	image, md5, config, devices, bind, versionOverride, advertise string
	port                                                          int
	exclusive, version                                            bool
}

func newFlagSet(o *options) *flag.FlagSet {
	fs := flag.NewFlagSet("ztp", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	fs.StringVar(&o.image, "image", os.Getenv("ZTP_IMAGE"), "software image to serve (default: $ZTP_IMAGE)")
	fs.StringVar(&o.md5, "md5", "", "expected MD5 of --image from Cisco's download page; startup fails if the file differs\n"+
		"(default: computed from the file, which cannot catch a corrupt download)")
	fs.StringVar(&o.config, "config", os.Getenv("ZTP_CONFIG"), "IOS CLI config to serve (default: $ZTP_CONFIG)")
	fs.StringVar(&o.devices, "devices", "", "per-device files: lines of serial,image[,md5[,config]] (relative paths are relative to the CSV).\n"+
		"A missing config skips the config step")
	fs.BoolVar(&o.exclusive, "exclusive", false, "with --devices: refuse serials that are not in the CSV (default: they get --image/--config)")
	fs.StringVar(&o.bind, "bind", "0.0.0.0", "bind address")
	fs.IntVar(&o.port, "port", 8080, "port")
	fs.StringVar(&o.versionOverride, "version-override", "", "target version (default: parsed from image filename)")
	fs.StringVar(&o.advertise, "advertise", "", "server address embedded in the device script, HOST[:PORT] (default: request Host header)")
	fs.BoolVar(&o.version, "version", false, "print version and exit")
	return fs
}

func usage(fs *flag.FlagSet, w io.Writer) {
	fmt.Fprintln(w, "usage: ztp [--image PATH] [--md5 HEX] [--config PATH] [--devices CSV] [--exclusive]\n"+
		"           [--bind ADDR] [--port N] [--version-override STR] [--advertise HOST[:PORT]] [--version]\n\n"+
		"HTTP side of Zero Touch Provisioning for Cisco Catalyst (IOS XE).\n\noptions:")
	fs.SetOutput(w)
	fs.PrintDefaults()
	fs.SetOutput(io.Discard)
}

// Main runs the tool and returns the process exit code: 0 after a clean stop,
// 1 for a startup error, 2 for a usage error.
func Main(args []string, env Env) int {
	var o options
	fs := newFlagSet(&o)
	usageErr := func(msg string) int {
		fmt.Fprintf(env.Stderr, "usage: ztp [-h] [--image PATH] [--config PATH] [--devices CSV] ...\nztp: error: %s\n", msg)
		return 2
	}
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			usage(fs, env.Stdout)
			return 0
		}
		return usageErr(err.Error())
	}
	if fs.NArg() > 0 {
		return usageErr("unrecognized arguments: " + strings.Join(fs.Args(), " "))
	}
	if o.version {
		fmt.Fprintf(env.Stdout, "ztp %s\n", Version)
		return 0
	}
	if o.exclusive && o.devices == "" {
		return usageErr("--exclusive needs --devices")
	}
	if o.devices == "" && o.image == "" && o.config == "" {
		return usageErr("--image or --config (or --devices) is required")
	}
	if o.md5 != "" && (o.image == "" || !files.MD5RE.MatchString(o.md5)) {
		return usageErr("--md5 needs --image and must be 32 hex digits")
	}
	fail := func(format string, a ...any) int {
		fmt.Fprintf(env.Stderr, "ztp: error: "+format+"\n", a...)
		return 1
	}
	clean := func(p string) string {
		if p == "" {
			return ""
		}
		return filepath.Clean(p)
	}
	o.image, o.config = clean(o.image), clean(o.config)

	var serials []string
	rows := map[string]files.DeviceRow{}
	if o.devices != "" {
		var err error
		serials, rows, err = files.ReadDevices(o.devices)
		if err != nil {
			return fail("%s", err)
		}
		if len(serials) == 0 {
			return fail("%s: no devices listed", o.devices)
		}
	}
	paths := newOrderedSet(o.image, o.config)
	for _, s := range serials {
		paths.add(rows[s].Image, rows[s].Config)
	}
	for _, p := range paths.items {
		if st, err := os.Stat(p); err != nil || !st.Mode().IsRegular() {
			return fail("%s: not a file", p)
		}
		if fh, err := os.Open(p); err != nil {
			return fail("%s: not readable", p)
		} else {
			fh.Close()
		}
		if !files.IsSafeName(filepath.Base(p)) {
			return fail("%s: filename may only contain letters, digits, '.', '_', '+', '-'", filepath.Base(p))
		}
	}
	if o.port < 0 || o.port > 65535 {
		return fail("--port must be 0-65535")
	}
	if o.advertise != "" && !server.HostRE.MatchString(o.advertise) {
		return fail("--advertise must look like HOST or HOST:PORT")
	}

	// Without a target version the device would reinstall after every reload.
	versions := map[string]string{}
	images := newOrderedSet(o.image)
	for _, s := range serials {
		images.add(rows[s].Image)
	}
	for _, p := range images.items {
		v := ""
		if p == o.image {
			v = o.versionOverride
		}
		if v == "" {
			v = files.ParseVersion(filepath.Base(p))
		}
		if v == "" {
			hint := ""
			if p == o.image {
				hint = "; pass --version-override"
			}
			return fail("cannot parse a version from '%s'%s", filepath.Base(p), hint)
		}
		versions[p] = v
	}

	ln, err := listen(o.bind, o.port) // bind before hashing so a busy port fails fast
	if err != nil {
		return fail("cannot bind %s:%d: %s", o.bind, o.port, bindError(err))
	}
	defer ln.Close()
	port := ln.Addr().(*net.TCPAddr).Port

	out := env.Stdout
	fmt.Fprintf(out, "ztp %s\n", Version)
	fmt.Fprintln(out, "hashing files...")
	cache := map[string]*files.ServedFile{}
	for _, p := range paths.items {
		sf, err := files.NewServedFile(p)
		if err != nil {
			return fail("%s", err)
		}
		cache[p] = sf
	}
	type expect struct{ path, md5 string }
	expected := []expect{{o.image, o.md5}}
	for _, s := range serials {
		expected = append(expected, expect{rows[s].Image, rows[s].MD5})
	}
	for _, e := range expected {
		if want := strings.ToLower(e.md5); want != "" && cache[e.path].MD5 != want {
			return fail("%s: MD5 is %s but %s was supplied; the file is corrupt or the wrong one", e.path, cache[e.path].MD5, want)
		}
	}
	var def *files.Plan
	if o.image != "" || o.config != "" {
		def = &files.Plan{Image: cache[o.image], Config: cache[o.config], Version: versions[o.image]}
	}
	devices := map[string]*files.Plan{}
	for _, s := range serials {
		devices[s] = &files.Plan{Image: cache[rows[s].Image], Config: cache[rows[s].Config], Version: versions[rows[s].Image]}
	}
	log := server.NewLogger(out)
	app, err := server.NewApp(def, o.advertise, devices, o.exclusive, log)
	if err != nil {
		return fail("%s", err)
	}

	for _, l := range []struct{ label, path string }{{"image", o.image}, {"config", o.config}} {
		if l.path == "" {
			continue
		}
		f := cache[l.path]
		fmt.Fprintf(out, "%s: %s  %s (%d bytes)\n  md5    %s\n  sha256 %s\n", l.label, f.Name(), server.FmtSize(float64(f.Size)), f.Size, f.MD5, f.SHA256)
	}
	anyMD5 := o.md5 != ""
	for _, s := range serials {
		anyMD5 = anyMD5 || rows[s].MD5 != ""
	}
	if anyMD5 {
		fmt.Fprintln(out, "supplied MD5 checksums match the image files")
	}
	if def != nil && def.Version != "" {
		fmt.Fprintf(out, "target version: %s\n", def.Version)
	}
	for _, s := range serials {
		p := devices[s]
		cfg := "none (skipped)"
		if p.Config != nil {
			cfg = p.Config.Name()
		}
		fmt.Fprintf(out, "device %s: image %s (%s), config %s\n", s, p.Image.Name(), p.Version, cfg)
	}
	if o.devices != "" {
		others := "refused (no defaults)"
		switch {
		case o.exclusive:
			others = "refused (--exclusive)"
		case def != nil:
			others = "get the --image/--config defaults"
		}
		fmt.Fprintln(out, "other serials: "+others)
	}
	if o.bind == "0.0.0.0" {
		fmt.Fprintf(out, "listening on 0.0.0.0:%d (all interfaces)\n", port)
		hint := ""
		if ips := localIPv4s(); len(ips) > 0 {
			hint = "   (local IPv4: " + strings.Join(ips, ", ") + ")"
		}
		fmt.Fprintf(out, "point DHCP option 67 at: http://<laptop-ip>:%d/ztp.py%s\n", port, hint)
	} else {
		fmt.Fprintf(out, "listening on %s:%d\n", o.bind, port)
		fmt.Fprintf(out, "point DHCP option 67 at: http://%s:%d/ztp.py\n", o.bind, port)
	}
	fmt.Fprintln(out, "Ctrl-C to stop.")

	srv := &http.Server{Handler: app}
	errc := make(chan error, 1)
	go func() { errc <- srv.Serve(ln) }()
	if env.OnReady != nil {
		env.OnReady(app, ln.Addr())
	}
	select {
	case <-env.Stop:
		log.Info("shutting down")
		srv.Close()
		return 0
	case err := <-errc:
		return fail("server stopped: %s", err)
	}
}

func listen(bind string, port int) (net.Listener, error) {
	network := "tcp"
	if ip := net.ParseIP(bind); ip != nil && ip.To4() != nil {
		network = "tcp4" // like Python's AF_INET server; "tcp" on 0.0.0.0 would be dual-stack
	}
	return net.Listen(network, net.JoinHostPort(bind, strconv.Itoa(port)))
}

// bindError gives the OS error text ("Address already in use") rather than Go's full chain.
func bindError(err error) string {
	var errno syscall.Errno
	var dns *net.DNSError
	msg := err.Error()
	switch {
	case errors.As(err, &errno):
		msg = errno.Error()
	case errors.As(err, &dns):
		msg = dns.Err
	}
	if msg == "" {
		return msg
	}
	r := []rune(msg)
	r[0] = unicode.ToUpper(r[0])
	return string(r)
}

type orderedSet struct {
	seen  map[string]bool
	items []string
}

func newOrderedSet(items ...string) *orderedSet {
	s := &orderedSet{seen: map[string]bool{}}
	s.add(items...)
	return s
}

// add appends the non-empty items not seen before.
func (s *orderedSet) add(items ...string) {
	for _, it := range items {
		if it != "" && !s.seen[it] {
			s.seen[it] = true
			s.items = append(s.items, it)
		}
	}
}
