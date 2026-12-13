package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestParseLine(t *testing.T) {
	ok := `{"version":1,"id":"a","type":"message.send","timestamp":"t","chat_id":"sim:me","payload":{"text":"hi"},"extra":true}`
	e, err := parseLine([]byte(ok))
	if err != nil || e.Str("text") != "hi" {
		t.Fatalf("valid line rejected: %v", err)
	}
	for _, bad := range []string{
		`nope`,
		`{"version":2,"id":"a","type":"x","timestamp":"t","payload":{}}`,
		`{"version":1,"id":"","type":"x","timestamp":"t","payload":{}}`,
		`{"version":1,"id":"a","type":"","timestamp":"t","payload":{}}`,
	} {
		if _, err := parseLine([]byte(bad)); err == nil {
			t.Errorf("accepted %s", bad)
		}
	}
}

func TestReadLineDiscardsOversized(t *testing.T) {
	r := bufio.NewReaderSize(strings.NewReader(strings.Repeat("x", maxLine*2)+"\nok\n"), 4096)
	if _, err := readLine(r); err != errTooLong {
		t.Fatalf("want errTooLong, got %v", err)
	}
	if l, err := readLine(r); err != nil || string(l) != "ok" {
		t.Fatalf("next line lost: %q %v", l, err)
	}
}

func TestMediaContainment(t *testing.T) {
	dir := t.TempDir()
	m, err := saveMedia(dir, []byte("img"), "image/png", 10)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := saveMedia(dir, []byte("too big"), "image/png", 3); err == nil {
		t.Error("size cap not enforced")
	}
	outside := filepath.Join(t.TempDir(), "secret.txt")
	_ = os.WriteFile(outside, []byte("x"), 0o600)
	for _, p := range []string{outside, filepath.Join(dir, "..", filepath.Base(outside)), dir} {
		if err := cleanupMedia(dir, p); err == nil {
			t.Errorf("cleanup allowed %s", p)
		}
	}
	if _, err := os.Stat(outside); err != nil {
		t.Error("file outside media dir was deleted")
	}
	if err := cleanupMedia(dir, m["path"].(string)); err != nil {
		t.Errorf("cleanup of managed file failed: %v", err)
	}
}

func TestSimInjectEmitsInbound(t *testing.T) {
	var buf bytes.Buffer
	s := &SimAdapter{opts: Options{Out: &Out{w: &buf}, Allow: map[string]bool{}}}
	s.Inject(&Envelope{Payload: map[string]any{"chat_id": "sim:me", "text": "hi", "duplicate": true}})
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != 2 {
		t.Fatalf("want 2 lines (duplicate), got %d", len(lines))
	}
	var a, b Envelope
	_ = json.Unmarshal([]byte(lines[0]), &a)
	_ = json.Unmarshal([]byte(lines[1]), &b)
	if a.Type != "message.inbound" || a.Str("message_id") != b.Str("message_id") || a.ChatID != "sim:me" {
		t.Fatalf("unexpected %+v / %+v", a, b)
	}
}

func TestQRRowsShape(t *testing.T) {
	rows, err := qrRows("2@abc,def,ghi,jkl")
	if err != nil {
		t.Fatal(err)
	}
	n := len(rows)
	if n < 21 || (n-21)%4 != 0 {
		t.Fatalf("unexpected QR size %d", n)
	}
	for _, r := range rows {
		if len(r) != n || strings.Trim(r, "01") != "" {
			t.Fatalf("bad row %q", r)
		}
	}
	// top-left finder pattern
	if rows[0][:7] != "1111111" || rows[1][:7] != "1000001" || rows[2][:7] != "1011101" {
		t.Fatalf("finder pattern missing: %q %q %q", rows[0][:7], rows[1][:7], rows[2][:7])
	}
}
