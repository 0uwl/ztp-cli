// Package files models the served files: path, size, hashes, version parsing
// and the per-device CSV.
package files

import (
	"bytes"
	"crypto/md5"
	"crypto/sha256"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// Chunk is the read/write buffer size for hashing and streaming.
const Chunk = 1 << 20

var (
	// cat9k_iosxe.17.09.04a.SPA.bin, cat9k_lite_iosxe.17.09.04a.SPA.bin -> 17.09.04a
	versionRE = regexp.MustCompile(`iosxe\.(\d+(?:\.\d+)+[A-Za-z]?)\.SPA`)
	// Names end up in IOS commands and URLs: keep them boring.
	safeNameRE = regexp.MustCompile(`^[\p{L}\p{N}_.+-]+$`)
	// MD5RE matches 32 hex digits (anchored).
	MD5RE    = regexp.MustCompile(`^[0-9a-fA-F]{32}$`)
	serialRE = regexp.MustCompile(`^[A-Z0-9]{1,32}$`)
)

// ParseVersion returns the IOS XE version in an image filename, or "".
func ParseVersion(filename string) string {
	if m := versionRE.FindStringSubmatch(filename); m != nil {
		return m[1]
	}
	return ""
}

// IsSafeName reports whether name may be served.
func IsSafeName(name string) bool { return safeNameRE.MatchString(name) }

// ServedFile is a file hashed once at startup.
type ServedFile struct {
	Path   string
	Size   int64
	MD5    string
	SHA256 string
}

// Name is the file's base name.
func (f *ServedFile) Name() string { return filepath.Base(f.Path) }

// NewServedFile hashes path in a single pass.
func NewServedFile(path string) (*ServedFile, error) {
	fh, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer fh.Close()
	m, s := md5.New(), sha256.New()
	n, err := io.CopyBuffer(io.MultiWriter(m, s), fh, make([]byte, Chunk))
	if err != nil {
		return nil, err
	}
	return &ServedFile{path, n, hex.EncodeToString(m.Sum(nil)), hex.EncodeToString(s.Sum(nil))}, nil
}

// Plan is what one device gets. A nil Image or Config means that step is skipped.
type Plan struct {
	Image   *ServedFile
	Config  *ServedFile
	Version string // target version of Image; "" when there is no image
}

type fileJSON struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
	MD5  string `json:"md5"`
}

type planJSON struct {
	Version *string   `json:"version"`
	Image   *fileJSON `json:"image"`
	Config  *fileJSON `json:"config"`
}

func asFileJSON(f *ServedFile) *fileJSON {
	if f == nil {
		return nil
	}
	return &fileJSON{f.Name(), f.Size, f.MD5}
}

// MarshalJSON gives {"version": ..., "image": {...}|null, "config": {...}|null}.
func (p Plan) MarshalJSON() ([]byte, error) {
	out := planJSON{Image: asFileJSON(p.Image), Config: asFileJSON(p.Config)}
	if p.Version != "" {
		v := p.Version
		out.Version = &v
	}
	return json.Marshal(out)
}

// DeviceRow is one CSV line: image path, optional md5 (lower case), optional config path.
type DeviceRow struct {
	Image  string
	MD5    string
	Config string
}

// ReadDevices parses `serial,image[,md5[,config]]` rows (md5 and config may be empty).
// Blank lines and #comments are ignored; relative paths are relative to the CSV.
// Serials are returned upper case, in file order.
func ReadDevices(path string) ([]string, map[string]DeviceRow, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, nil, err
	}
	data = bytes.TrimPrefix(data, []byte("\xef\xbb\xbf"))
	r := csv.NewReader(bytes.NewReader(data))
	r.FieldsPerRecord = -1
	r.LazyQuotes = true
	dir := filepath.Dir(path)
	rel := func(p string) string {
		if filepath.IsAbs(p) {
			return p
		}
		return filepath.Join(dir, p)
	}
	var order []string
	rows := map[string]DeviceRow{}
	for {
		row, err := r.Read()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, nil, fmt.Errorf("%s: %w", path, err)
		}
		n, _ := r.FieldPos(0)
		empty := true
		for i := range row {
			row[i] = strings.TrimSpace(row[i])
			if row[i] != "" {
				empty = false
			}
		}
		if empty || strings.HasPrefix(row[0], "#") {
			continue
		}
		if len(row) < 2 || len(row) > 4 || row[1] == "" {
			return nil, nil, fmt.Errorf("%s:%d: expected serial,image[,md5[,config]]", path, n)
		}
		serial := strings.ToUpper(row[0])
		if !serialRE.MatchString(serial) {
			return nil, nil, fmt.Errorf("%s:%d: bad serial %s", path, n, pyRepr(row[0]))
		}
		if _, dup := rows[serial]; dup {
			return nil, nil, fmt.Errorf("%s:%d: duplicate serial %s", path, n, serial)
		}
		d := DeviceRow{Image: rel(row[1])}
		if len(row) > 2 && row[2] != "" {
			d.MD5 = strings.ToLower(row[2])
			if !MD5RE.MatchString(d.MD5) {
				return nil, nil, fmt.Errorf("%s:%d: md5 must be 32 hex digits (columns are serial,image,md5,config)", path, n)
			}
		}
		if len(row) > 3 && row[3] != "" {
			d.Config = rel(row[3])
		}
		order = append(order, serial)
		rows[serial] = d
	}
	return order, rows, nil
}

// pyRepr quotes s roughly as Python's repr() does for plain strings.
func pyRepr(s string) string {
	if strings.Contains(s, "'") && !strings.Contains(s, `"`) {
		return `"` + s + `"`
	}
	return "'" + strings.ReplaceAll(strings.ReplaceAll(s, `\`, `\\`), "'", `\'`) + "'"
}
