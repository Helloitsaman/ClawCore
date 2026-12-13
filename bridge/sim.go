package main

import (
	"context"
	"log/slog"
	"mime"
	"os"
	"path/filepath"
)

// SimAdapter is the development bridge: the gateway's console injects inbound
// messages via `sim.inject`; outbound sends are echoed back as `sim.outbound`.
type SimAdapter struct {
	opts Options
}

func (s *SimAdapter) Start(ctx context.Context) error { return nil }
func (s *SimAdapter) Close()                          {}

func (s *SimAdapter) Send(ctx context.Context, chat, text, replyTo string) (string, error) {
	id := "sim-out-" + newID()[:12]
	s.opts.Out.Emit("sim.outbound", chat, map[string]any{"message_id": id, "text": text, "reply_to": replyTo})
	return id, nil
}

func (s *SimAdapter) SetPresence(ctx context.Context, chat, state string) error {
	slog.Debug("presence", "state", state)
	return nil
}

func (s *SimAdapter) Inject(e *Envelope) {
	out := s.opts.Out
	if raw := e.Str("raw"); raw != "" {
		out.Raw(raw)
		return
	}
	if e.Bool("crash") {
		slog.Warn("sim_crash_requested")
		os.Exit(3)
	}
	chat := e.Str("chat_id")
	if e.Bool("typing") {
		out.Emit("presence.typing", chat, map[string]any{"state": "composing"})
		return
	}
	p := map[string]any{
		"message_id": "sim-in-" + newID()[:12], // unique across bridge restarts, like real provider IDs
		"sender":     e.Str("sender"),
		"text":       e.Str("text"),
	}
	if r := e.Str("reply_to"); r != "" {
		p["reply_to"] = r
	}
	if f := e.Str("media_file"); f != "" && s.opts.Allow[chat] {
		data, err := os.ReadFile(f)
		if err == nil {
			p["media"], err = saveMedia(s.opts.MediaDir, data, mime.TypeByExtension(filepath.Ext(f)), s.opts.MaxMediaBytes)
		}
		if err != nil {
			slog.Warn("sim_media_failed", "error", err.Error())
		}
	}
	out.Emit("message.inbound", chat, p)
	if e.Bool("duplicate") {
		out.Emit("message.inbound", chat, p)
	}
}
