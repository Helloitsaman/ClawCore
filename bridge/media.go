package main

import (
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"mime"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// insideDir reports whether path resolves (after symlinks) to a regular file
// strictly inside dir. Used before deleting anything.
func insideDir(dir, path string) (string, error) {
	root, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return "", err
	}
	real, err := filepath.EvalSymlinks(path)
	if err != nil {
		return "", err
	}
	rel, err := filepath.Rel(root, real)
	if err != nil || rel == "." || strings.HasPrefix(rel, "..") || filepath.IsAbs(rel) {
		return "", errors.New("path outside media dir")
	}
	if st, err := os.Lstat(real); err != nil || !st.Mode().IsRegular() {
		return "", errors.New("not a regular file")
	}
	return real, nil
}

// saveMedia writes bytes to a new random file in dir (0600) and returns the
// payload describing it. Raw bytes never cross IPC; only this metadata does.
func saveMedia(dir string, data []byte, mimeType string, max int64) (map[string]any, error) {
	if int64(len(data)) > max {
		return nil, fmt.Errorf("media too large (%d bytes)", len(data))
	}
	ext := ".bin"
	if exts, _ := mime.ExtensionsByType(strings.Split(mimeType, ";")[0]); len(exts) > 0 {
		ext = exts[0]
	}
	path := filepath.Join(dir, newID()+ext)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		return nil, err
	}
	return map[string]any{"path": path, "mime": mimeType, "size": len(data)}, nil
}

// sweepMedia deletes media files older than retention.
func sweepMedia(dir string, retention time.Duration) {
	cutoff := time.Now().Add(-retention)
	_ = filepath.WalkDir(dir, func(p string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if info, err := d.Info(); err == nil && info.ModTime().Before(cutoff) {
			if os.Remove(p) == nil {
				slog.Info("media_expired")
			}
		}
		return nil
	})
}

func cleanupMedia(dir, path string) error {
	real, err := insideDir(dir, path)
	if err != nil {
		return err
	}
	return os.Remove(real)
}
