package cli

import (
	"net"
	"strings"
)

// localIPv4s is a best-effort list of local IPv4 addresses, loopback excluded. It never fails.
func localIPv4s() []string {
	var found []string
	seen := map[string]bool{}
	ifaces, err := net.Interfaces()
	if err != nil {
		return nil
	}
	for _, iface := range ifaces {
		addrs, err := iface.Addrs()
		if err != nil {
			continue
		}
		for _, a := range addrs {
			ipn, ok := a.(*net.IPNet)
			if !ok || ipn.IP.To4() == nil {
				continue
			}
			ip := ipn.IP.To4().String()
			if strings.HasPrefix(ip, "127.") || seen[ip] {
				continue
			}
			seen[ip] = true
			found = append(found, ip)
		}
	}
	return found
}
