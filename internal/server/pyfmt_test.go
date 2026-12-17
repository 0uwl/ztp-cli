package server

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestClean(t *testing.T) {
	if got := Clean("a\x1bb\nc\u00a0é"); got != "a?b?c?é" {
		t.Fatalf("got %q", got)
	}
	if got := Clean(strings.Repeat("é", 300)); got != strings.Repeat("é", 200) {
		t.Fatal("not cut to 200 characters")
	}
	if Clean("\xff") != "?" {
		t.Fatal("invalid UTF-8 kept")
	}
}

func TestFmtSize(t *testing.T) {
	for n, want := range map[float64]string{0: "0 B", 1023: "1023 B", 1024: "1.0 KB", 6144: "6.0 KB", 1.2 * (1 << 30): "1.2 GB", 5 << 40: "5120.0 GB"} {
		if got := FmtSize(n); got != want {
			t.Errorf("FmtSize(%v) = %q, want %q", n, got, want)
		}
	}
}

func TestPyQuote(t *testing.T) {
	// Expected values from Python's urllib.parse.quote.
	for in, want := range map[string]string{"a+b c.bin": "a%2Bb%20c.bin", "x_y-z~/w": "x_y-z~/w", "é": "%C3%A9"} {
		if got := PyQuote(in); got != want {
			t.Errorf("PyQuote(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestPyJSONString(t *testing.T) {
	// Expected values from Python's json.dumps.
	for in, want := range map[string]string{`a"b\c`: `"a\"b\\c"`, "é<>&": `"\u00e9<>&"`, "\x01\n": `"\u0001\n"`, "😀": `"\ud83d\ude00"`} {
		if got := PyJSONString(in); got != want {
			t.Errorf("PyJSONString(%q) = %s, want %s", in, got, want)
		}
	}
}

func TestPyStr(t *testing.T) {
	for in, want := range map[string]string{
		`"s"`: "s", `null`: "None", `true`: "True", `5`: "5", `5.0`: "5.0", `1.5`: "1.5",
		`[1, "a"]`: "[1, 'a']", `{"b": 1, "a": null}`: "{'a': None, 'b': 1}",
	} {
		d := json.NewDecoder(strings.NewReader(in))
		d.UseNumber()
		var v any
		d.Decode(&v)
		if got := PyStr(v); got != want {
			t.Errorf("PyStr(%s) = %q, want %q", in, got, want)
		}
	}
}
