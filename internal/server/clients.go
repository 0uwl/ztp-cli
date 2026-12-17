package server

import "sync"

type deviceInfo struct{ serial, model, version string }

// Clients is an in-memory, thread-safe record of what each client IP has done.
type Clients struct {
	mu      sync.Mutex
	seen    map[string]map[string]bool
	devices map[string]deviceInfo // ip -> serial/model/version
}

// NewClients returns an empty registry.
func NewClients() *Clients {
	return &Clients{seen: map[string]map[string]bool{}, devices: map[string]deviceInfo{}}
}

// Mark records a milestone. It returns (first contact, first time for key).
func (c *Clients) Mark(ip, key string) (first, isNew bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	keys, ok := c.seen[ip]
	if !ok {
		keys = map[string]bool{}
		c.seen[ip] = keys
	}
	isNew = !keys[key]
	keys[key] = true
	return !ok, isNew
}

// Register remembers a device by IP. It returns true if it is new or changed.
func (c *Clients) Register(ip, serial, model, version string) bool {
	info := deviceInfo{serial, model, version}
	c.mu.Lock()
	defer c.mu.Unlock()
	old, ok := c.devices[ip]
	c.devices[ip] = info
	return !ok || old != info
}

// Who returns the serial if the device at ip has reported in, else the IP.
func (c *Clients) Who(ip string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	if d, ok := c.devices[ip]; ok {
		return d.serial
	}
	return ip
}
