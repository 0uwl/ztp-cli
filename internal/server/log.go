package server

import (
	"fmt"
	"io"
	"sync"
	"time"
)

// Logger writes timestamped one-line entries, safe for concurrent use.
type Logger struct {
	mu sync.Mutex
	w  io.Writer
}

// NewLogger logs to w.
func NewLogger(w io.Writer) *Logger { return &Logger{w: w} }

// Log writes "YYYY-MM-DD HH:MM:SS LEVEL msg" (level padded to 5).
func (l *Logger) Log(level, msg string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	fmt.Fprintf(l.w, "%s %-5s %s\n", time.Now().Format("2006-01-02 15:04:05"), level, msg)
}

// Info logs at INFO.
func (l *Logger) Info(format string, a ...any) { l.Log("INFO", fmt.Sprintf(format, a...)) }

// Warn logs at WARN.
func (l *Logger) Warn(format string, a ...any) { l.Log("WARN", fmt.Sprintf(format, a...)) }

// Error logs at ERROR.
func (l *Logger) Error(format string, a ...any) { l.Log("ERROR", fmt.Sprintf(format, a...)) }
