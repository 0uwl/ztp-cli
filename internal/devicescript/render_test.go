package devicescript

import (
	"strings"
	"testing"
)

func TestOnlyOnePlaceholder(t *testing.T) {
	if n := strings.Count(Template(), "$"); n != 1 || !strings.Contains(Template(), "SERVER = $server\n") {
		t.Fatalf("template must hold exactly one $ (the $server placeholder), found %d", n)
	}
}

func TestRender(t *testing.T) {
	s := Render("10.0.0.1:8080")
	if !strings.Contains(s, `SERVER = "http://10.0.0.1:8080"`+"\n") || strings.Contains(s, "$") {
		t.Fatal("server address not filled in")
	}
	if len(s) < 1000 {
		t.Fatal("template looks truncated")
	}
}
