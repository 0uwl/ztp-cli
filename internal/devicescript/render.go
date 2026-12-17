// Package devicescript holds the Python ZTP script that runs on the device.
package devicescript

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"strings"
)

//go:embed device_script.py.tmpl
var tmpl string

// Template returns the unrendered script.
func Template() string { return tmpl }

// Render fills in the server address. The JSON string is also a valid Python literal.
func Render(host string) string {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	enc.Encode("http://" + host) // cannot fail for a string
	return strings.Replace(tmpl, "$server", strings.TrimSpace(b.String()), 1)
}
