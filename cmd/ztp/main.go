// Command ztp serves the HTTP side of Zero Touch Provisioning for Cisco Catalyst (IOS XE).
package main

import (
	"context"
	"os"
	"os/signal"
	"syscall"

	"github.com/0uwl/ztp-cli/internal/cli"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	code := cli.Main(os.Args[1:], cli.Env{Stdout: os.Stdout, Stderr: os.Stderr, Stop: ctx.Done()})
	stop()
	os.Exit(code)
}
