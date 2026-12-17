// Package server is the HTTP side of ZTP: exact-path routing, file streaming,
// logging and per-client state.
package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/0uwl/ztp-cli/internal/devicescript"
	"github.com/0uwl/ztp-cli/internal/files"
)

// MaxEventBytes caps the body of POST /event.
const MaxEventBytes = 64 * 1024

var (
	// HostRE matches a Host header / --advertise value: hostname or IPv4 or [IPv6], optional port.
	HostRE        = regexp.MustCompile(`^(?:[A-Za-z0-9.\-]+(?::\d+)?|\[[0-9A-Fa-f:.]+\](?::\d+)?)$`)
	requestSerial = regexp.MustCompile(`^[A-Za-z0-9]{1,32}$`)
)

type route struct {
	kind string // "script", "image" or "config"
	file *files.ServedFile
}

// App holds what is served and the per-client state. Build it with NewApp.
type App struct {
	Default   *files.Plan            // for serials not in Devices; may be nil
	Advertise string                 // server address for the device script; "" = Host header
	Devices   map[string]*files.Plan // serial (upper case) -> plan
	Exclusive bool                   // refuse serials not in Devices
	Clients   *Clients
	Log       *Logger
	routes    map[string]route
}

// NewApp builds the route table. Two different files with the same name are an error.
func NewApp(def *files.Plan, advertise string, devices map[string]*files.Plan, exclusive bool, log *Logger) (*App, error) {
	if devices == nil {
		devices = map[string]*files.Plan{}
	}
	a := &App{Default: def, Advertise: advertise, Devices: devices, Exclusive: exclusive, Clients: NewClients(), Log: log,
		routes: map[string]route{"/ztp.py": {kind: "script"}}}
	plans := []*files.Plan{def}
	for _, s := range slices.Sorted(maps.Keys(devices)) {
		plans = append(plans, devices[s])
	}
	for _, p := range plans {
		if p == nil {
			continue
		}
		for _, r := range []route{{"image", p.Image}, {"config", p.Config}} {
			if r.file == nil {
				continue
			}
			key := "/" + r.kind + "/" + PyQuote(r.file.Name())
			if old, ok := a.routes[key]; ok && old.file.Path != r.file.Path {
				return nil, fmt.Errorf("two different %s files are named %s", r.kind, r.file.Name())
			}
			a.routes[key] = r
		}
	}
	return a, nil
}

// PlanFor returns the plan for serial, or nil if the serial is refused.
func (a *App) PlanFor(serial string) *files.Plan {
	if p, ok := a.Devices[strings.ToUpper(serial)]; ok {
		return p
	}
	if a.Exclusive {
		return nil
	}
	return a.Default
}

// ServeHTTP dispatches on method and exact path.
func (a *App) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Server", "ztp")
	switch r.Method {
	case http.MethodGet, http.MethodHead:
		a.serve(w, r, r.Method == http.MethodHead)
	case http.MethodPost:
		a.post(w, r)
	default:
		http.Error(w, "Unsupported method", http.StatusNotImplemented)
	}
}

// rawPath is the request path without decoding: "/image/%2e%2e" must not match "/image/..".
func rawPath(r *http.Request) (path, query string) {
	uri := r.RequestURI
	if r.URL.IsAbs() {
		uri = r.URL.EscapedPath()
		if r.URL.RawQuery != "" {
			uri += "?" + r.URL.RawQuery
		}
	}
	uri, _, _ = strings.Cut(uri, "#")
	path, query, _ = strings.Cut(uri, "?")
	return path, query
}

func clientIP(r *http.Request) string {
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		return host
	}
	return r.RemoteAddr
}

func (a *App) who(r *http.Request) string { return a.Clients.Who(clientIP(r)) }

// touch logs first contact and returns true the first time this client hits key.
func (a *App) touch(r *http.Request, key string) bool {
	first, isNew := a.Clients.Mark(clientIP(r), key)
	if first {
		a.Log.Info("%s  first contact", a.who(r))
	}
	return isNew
}

func reply(w http.ResponseWriter, code int, body []byte, ctype string) error {
	h := w.Header()
	h.Set("Content-Type", ctype)
	h.Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(code)
	if _, err := w.Write(body); err != nil {
		return err
	}
	return http.NewResponseController(w).Flush()
}

const textPlain = "text/plain; charset=utf-8"

func (a *App) serve(w http.ResponseWriter, r *http.Request, head bool) {
	method := r.Method
	path, query := rawPath(r)
	shown := Clean(r.RequestURI)
	t0 := time.Now()
	a.touch(r, "contact")
	if path == "/plan" {
		a.plan(w, r, query, shown)
		return
	}
	rt, ok := a.routes[path]
	if !ok {
		if a.abortable(r, method, shown, reply(w, 404, []byte("not found\n"), textPlain)) {
			a.Log.Warn("%s  %s %s  404", a.who(r), method, shown)
		}
		return
	}
	if rt.file != nil {
		a.sendFile(w, r, rt, head, shown)
		return
	}
	host := a.Advertise
	if host == "" {
		host = r.Host
	}
	if host == "" {
		if la, ok := r.Context().Value(http.LocalAddrContextKey).(net.Addr); ok {
			if h, p, err := net.SplitHostPort(la.String()); err == nil {
				host = net.JoinHostPort(h, p)
			}
		}
	}
	if !HostRE.MatchString(host) {
		if a.abortable(r, method, shown, reply(w, 400, []byte("bad Host header\n"), textPlain)) {
			a.Log.Warn("%s  %s %s  400  bad Host header", a.who(r), method, shown)
		}
		return
	}
	body := []byte(devicescript.Render(host))
	if !a.abortable(r, method, shown, reply(w, 200, body, "text/x-python; charset=utf-8")) {
		return
	}
	a.Log.Info("%s  %s %s  200  %s  %.2fs", a.who(r), method, shown, FmtSize(float64(len(body))), time.Since(t0).Seconds())
	if !head && a.touch(r, "script") {
		a.Log.Info("%s  STATE script fetched (server address %s)", a.who(r), host)
	}
}

// abortable logs a write error (the client went away) and reports whether the reply was sent.
func (a *App) abortable(r *http.Request, method, shown string, err error) bool {
	if err != nil {
		a.Log.Warn("%s  %s %s  aborted", a.who(r), method, shown)
		return false
	}
	return true
}

func firstNonEmpty(vals []string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func (a *App) plan(w http.ResponseWriter, r *http.Request, query, shown string) {
	q, _ := url.ParseQuery(query) // a partial result is fine, like Python's parse_qs
	serial := firstNonEmpty(q["serial"])
	if !requestSerial.MatchString(serial) {
		reply(w, 400, []byte("bad serial\n"), textPlain)
		a.Log.Warn("%s  GET %s  400", a.who(r), shown)
		return
	}
	p := a.PlanFor(serial)
	if p == nil {
		reply(w, 404, []byte("no plan for this serial\n"), textPlain)
		a.Log.Warn("%s  GET %s  404  serial not in device list", a.who(r), shown)
		return
	}
	body, _ := json.Marshal(p)
	reply(w, 200, body, "application/json")
	name := func(f *files.ServedFile) string {
		if f == nil {
			return "None"
		}
		return f.Name()
	}
	a.Log.Info("%s  PLAN image=%s config=%s", a.who(r), name(p.Image), name(p.Config))
}

func (a *App) sendFile(w http.ResponseWriter, r *http.Request, rt route, head bool, shown string) {
	sf := rt.file
	h := w.Header()
	h.Set("Content-Type", "application/octet-stream")
	h.Set("Content-Length", strconv.FormatInt(sf.Size, 10))
	w.WriteHeader(200)
	if head {
		a.Log.Info("%s  HEAD %s  200", a.who(r), shown)
		return
	}
	if rt.kind == "image" {
		a.Log.Info("%s  GET %s  200  started, %s", a.who(r), shown, FmtSize(float64(sf.Size)))
	}
	t0 := time.Now()
	var sent int64
	aborted := func() {
		a.Log.Warn("%s  GET %s  aborted by client after %s of %s", a.who(r), shown, FmtSize(float64(sent)), FmtSize(float64(sf.Size)))
	}
	short := func() { // file changed on disk while serving; Go closes the connection
		a.Log.Error("%s  GET %s  short read, %d of %d bytes", a.who(r), shown, sent, sf.Size)
	}
	f, err := os.Open(sf.Path)
	if err != nil {
		a.Log.Error("%s  GET %s  cannot open file: %s", a.who(r), shown, Clean(err.Error()))
		return
	}
	defer f.Close()
	buf := make([]byte, files.Chunk)
	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			if _, werr := w.Write(buf[:n]); werr != nil {
				if errors.Is(werr, http.ErrContentLength) {
					short()
				} else {
					aborted()
				}
				return
			}
			sent += int64(n)
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			short()
			return
		}
	}
	if sent != sf.Size {
		short()
		return
	}
	if err := http.NewResponseController(w).Flush(); err != nil {
		aborted()
		return
	}
	dt := max(time.Since(t0).Seconds(), 1e-6)
	a.Log.Info("%s  GET %s  200  complete, %s in %.0fs (%.0f MB/s)", a.who(r), shown, FmtSize(float64(sent)), dt, float64(sent)/dt/1e6)
	if a.touch(r, rt.kind) {
		a.Log.Info("%s  STATE %s fetched", a.who(r), rt.kind)
	}
}

func (a *App) post(w http.ResponseWriter, r *http.Request) {
	ip := clientIP(r)
	w.Header().Set("Connection", "close")
	a.touch(r, "contact")
	if path, _ := rawPath(r); path != "/event" {
		if a.abortable(r, "POST", Clean(r.RequestURI), reply(w, 404, []byte("not found\n"), textPlain)) {
			a.Log.Warn("%s  POST %s  404", a.who(r), Clean(r.RequestURI))
		}
		return
	}
	data, err := readEvent(r)
	if err != nil {
		if a.abortable(r, "POST", "/event", reply(w, 400, []byte("bad event\n"), textPlain)) {
			a.Log.Warn("%s  POST /event  400  %s", a.who(r), Clean(err.Error()))
		}
		return
	}
	msg := ""
	if m, ok := data["message"]; ok {
		msg = Clean(PyStr(m))
	}
	if s, ok := data["serial"].(string); ok && s != "unknown" {
		field := func(k string) string {
			if v, ok := data[k]; ok {
				return Clean(PyStr(v))
			}
			return "?"
		}
		f := []string{field("serial"), field("model"), field("version")}
		if a.Clients.Register(ip, f[0], f[1], f[2]) {
			a.Log.Info("%s  DEVICE registered serial=%s model=%s version=%s", ip, f[0], f[1], f[2])
		}
	}
	a.Log.Info("%s  EVENT stage=%s msg=%s", a.who(r), Clean(data["stage"].(string)), PyJSONString(msg))
	a.abortable(r, "POST", "/event", reply(w, 200, []byte("ok\n"), textPlain))
}

func readEvent(r *http.Request) (map[string]any, error) {
	raw := r.Header.Get("Content-Length")
	n, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil {
		return nil, fmt.Errorf("invalid literal for int() with base 10: '%s'", raw)
	}
	if n <= 0 || n > MaxEventBytes {
		return nil, errors.New("bad length")
	}
	body := make([]byte, n)
	if _, err := io.ReadFull(r.Body, body); err != nil {
		return nil, fmt.Errorf("short body: %w", err)
	}
	if !utf8.Valid(body) {
		return nil, errors.New("body is not valid UTF-8")
	}
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("extra data after the JSON value")
	}
	obj, ok := v.(map[string]any)
	if !ok {
		return nil, errors.New("need a JSON object with a string 'stage'")
	}
	if _, ok := obj["stage"].(string); !ok {
		return nil, errors.New("need a JSON object with a string 'stage'")
	}
	return obj, nil
}
