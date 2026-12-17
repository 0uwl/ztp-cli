package files

import (
	"crypto/md5"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestParseVersion(t *testing.T) {
	for name, want := range map[string]string{
		"cat9k_iosxe.17.09.04a.SPA.bin":     "17.09.04a",
		"cat9k_lite_iosxe.17.12.03.SPA.bin": "17.12.03",
		"random.bin":                        "",
	} {
		if got := ParseVersion(name); got != want {
			t.Errorf("ParseVersion(%q) = %q, want %q", name, got, want)
		}
	}
}

func TestIsSafeName(t *testing.T) {
	for name, want := range map[string]bool{
		"day0.cfg": true, "a+b-c_d.bin": true, "my image.bin": false, "a/b": false, "": false, "x;y": false,
	} {
		if IsSafeName(name) != want {
			t.Errorf("IsSafeName(%q) != %v", name, want)
		}
	}
}

func TestServedFileAndPlanJSON(t *testing.T) {
	p := filepath.Join(t.TempDir(), "day0.cfg")
	os.WriteFile(p, []byte("hostname a\n"), 0o644)
	f, err := NewServedFile(p)
	if err != nil {
		t.Fatal(err)
	}
	sum := md5.Sum([]byte("hostname a\n"))
	if f.Size != 11 || f.MD5 != hex.EncodeToString(sum[:]) || len(f.SHA256) != 64 || f.Name() != "day0.cfg" {
		t.Fatalf("bad served file %+v", f)
	}
	b, _ := json.Marshal(Plan{Config: f})
	want := `{"version":null,"image":null,"config":{"name":"day0.cfg","size":11,"md5":"` + f.MD5 + `"}}`
	if string(b) != want {
		t.Fatalf("got %s", b)
	}
}

func TestReadDevices(t *testing.T) {
	dir := t.TempDir()
	csv := filepath.Join(dir, "d.csv")
	os.WriteFile(csv, []byte("\xef\xbb\xbf# c\nfoc1, /abs/a.bin ,,b.cfg\n\n,,\nFOC2,x.bin,"+
		"0123456789ABCDEF0123456789abcdef\n"), 0o644)
	order, rows, err := ReadDevices(csv)
	if err != nil {
		t.Fatal(err)
	}
	if len(order) != 2 || order[0] != "FOC1" || order[1] != "FOC2" {
		t.Fatalf("order %v", order)
	}
	if r := rows["FOC1"]; r.Image != "/abs/a.bin" || r.MD5 != "" || r.Config != filepath.Join(dir, "b.cfg") {
		t.Fatalf("FOC1 %+v", r)
	}
	if r := rows["FOC2"]; r.Image != filepath.Join(dir, "x.bin") || r.MD5 != "0123456789abcdef0123456789abcdef" || r.Config != "" {
		t.Fatalf("FOC2 %+v", r)
	}
}

func TestReadDevicesErrors(t *testing.T) {
	for _, text := range []string{"FOC1\n", "FOC1,a.bin,b,c\n", "bad serial,x.bin\n", "FOC1,x.bin\nfoc1,x.bin\n", "A,b,c,d,e\n"} {
		csv := filepath.Join(t.TempDir(), "d.csv")
		os.WriteFile(csv, []byte(text), 0o644)
		if _, _, err := ReadDevices(csv); err == nil {
			t.Errorf("%q: expected an error", text)
		}
	}
	if _, _, err := ReadDevices("/nonexistent/d.csv"); err == nil {
		t.Error("missing file: expected an error")
	}
}

func TestReadDevicesLineNumbers(t *testing.T) {
	csv := filepath.Join(t.TempDir(), "d.csv")
	os.WriteFile(csv, []byte("# c\n\nFOC1,a.bin\nbad serial,x.bin\n"), 0o644)
	_, _, err := ReadDevices(csv)
	if err == nil || err.Error() != csv+":4: bad serial 'bad serial'" {
		t.Fatalf("got %v", err)
	}
}
