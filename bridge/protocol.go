package main

// Versioned NDJSON envelope; see docs/PROTOCOL.md. stdout carries protocol
// lines only; all diagnostics go to stderr via slog.

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"
)

const (
	protoVersion = 1
	maxLine      = 256 * 1024
)

type Envelope struct {
	Version   int            `json:"version"`
	ID        string         `json:"id"`
	Type      string         `json:"type"`
	Timestamp string         `json:"timestamp"`
	ChatID    string         `json:"chat_id,omitempty"`
	Payload   map[string]any `json:"payload"`
}

func (e *Envelope) Str(k string) string {
	s, _ := e.Payload[k].(string)
	return s
}

func (e *Envelope) Bool(k string) bool {
	b, _ := e.Payload[k].(bool)
	return b
}

func newID() string {
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func parseLine(line []byte) (*Envelope, error) {
	if len(line) > maxLine {
		return nil, errors.New("line too long")
	}
	var e Envelope
	if err := json.Unmarshal(line, &e); err != nil {
		return nil, fmt.Errorf("invalid json: %w", err)
	}
	switch {
	case e.Version != protoVersion:
		return nil, fmt.Errorf("unsupported protocol version %d", e.Version)
	case e.ID == "" || len(e.ID) > 128:
		return nil, errors.New("invalid id")
	case e.Type == "" || len(e.Type) > 64:
		return nil, errors.New("invalid type")
	case len(e.ChatID) > 256:
		return nil, errors.New("invalid chat_id")
	}
	if e.Payload == nil {
		e.Payload = map[string]any{}
	}
	return &e, nil
}

// readLine returns one line, or errTooLong after discarding an oversized line.
var errTooLong = errors.New("line too long")

func readLine(r *bufio.Reader) ([]byte, error) {
	var buf []byte
	tooLong := false
	for {
		part, isPrefix, err := r.ReadLine()
		if err != nil {
			if err == io.EOF && len(buf) > 0 && !tooLong {
				return buf, nil
			}
			return nil, err
		}
		if !tooLong {
			buf = append(buf, part...)
			if len(buf) > maxLine {
				tooLong, buf = true, nil
			}
		}
		if !isPrefix {
			if tooLong {
				return nil, errTooLong
			}
			return buf, nil
		}
	}
}

// Out serializes writes to stdout so concurrent goroutines never interleave lines.
type Out struct {
	mu sync.Mutex
	w  io.Writer
}

func (o *Out) Emit(typ, chat string, payload map[string]any) string {
	if payload == nil {
		payload = map[string]any{}
	}
	e := Envelope{Version: protoVersion, ID: newID(), Type: typ, Timestamp: time.Now().UTC().Format(time.RFC3339Nano), ChatID: chat, Payload: payload}
	b, _ := json.Marshal(e)
	o.write(b)
	return e.ID
}

// Raw writes an arbitrary line (simulator only: used to test malformed IPC).
func (o *Out) Raw(s string) { o.write([]byte(s)) }

func (o *Out) write(b []byte) {
	o.mu.Lock()
	defer o.mu.Unlock()
	_, _ = o.w.Write(append(b, '\n'))
}
