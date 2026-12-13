// clawcore-bridge: messaging sidecar. Speaks NDJSON on stdin/stdout with the
// gateway, logs JSON to stderr, exits when stdin closes. Opens no listeners.
package main

import (
	"bufio"
	"context"
	"errors"
	"flag"
	"io"
	"log/slog"
	"os"
	"strings"
	"time"
)

type Options struct {
	DataDir       string
	MediaDir      string
	Retention     time.Duration
	MaxMediaBytes int64
	Allow         map[string]bool
	Out           *Out
}

type Adapter interface {
	Start(ctx context.Context) error
	Send(ctx context.Context, chat, text, replyTo string) (messageID string, err error)
	SetPresence(ctx context.Context, chat, state string) error
	Close()
}

type injector interface{ Inject(*Envelope) }

func main() {
	adapter := flag.String("adapter", "sim", "sim | whatsapp")
	dataDir := flag.String("data-dir", "", "bridge-owned data directory (session db)")
	mediaDir := flag.String("media-dir", "", "managed media directory")
	retention := flag.Int("media-retention-hours", 24, "delete media older than this")
	maxMedia := flag.Int64("max-media-bytes", 20<<20, "largest media download accepted")
	allow := flag.String("allow", "", "comma-separated chat IDs whose media may be downloaded")
	pair := flag.Bool("pair", false, "interactive WhatsApp pairing (QR on stderr), then exit")
	events := flag.Bool("events", false, "with --pair: QR and result as NDJSON on stdout instead of a terminal QR")
	unpair := flag.Bool("unpair", false, "log out the linked WhatsApp account, delete the session, then exit")
	linkStatus := flag.Bool("link-status", false, "print {linked, account} as JSON, then exit")
	flag.Parse()

	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stderr, nil)).With("component", "bridge"))
	opts := Options{
		DataDir: *dataDir, MediaDir: *mediaDir, Retention: time.Duration(*retention) * time.Hour,
		MaxMediaBytes: *maxMedia, Allow: map[string]bool{}, Out: &Out{w: os.Stdout},
	}
	for _, c := range strings.Split(*allow, ",") {
		if c = strings.TrimSpace(c); c != "" {
			opts.Allow[c] = true
		}
	}
	var task func(Options) error // one-shot WhatsApp session tasks
	switch {
	case *pair:
		task = func(o Options) error { return runPairing(o, *events) }
	case *unpair:
		task = runUnpair
	case *linkStatus:
		task = runLinkStatus
	}
	if task != nil {
		if opts.DataDir == "" {
			slog.Error("missing_flags", "hint", "--data-dir is required")
			os.Exit(2)
		}
		if err := task(opts); err != nil {
			slog.Error("session_task_failed", "error", err.Error())
			os.Exit(1)
		}
		return
	}
	if opts.DataDir == "" || opts.MediaDir == "" {
		slog.Error("missing_flags", "hint", "--data-dir and --media-dir are required")
		os.Exit(2)
	}
	var a Adapter
	switch *adapter {
	case "sim":
		a = &SimAdapter{opts: opts}
	case "whatsapp":
		a = &WhatsAppAdapter{opts: opts}
	default:
		slog.Error("unknown_adapter", "adapter", *adapter)
		os.Exit(2)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if err := a.Start(ctx); err != nil {
		slog.Error("adapter_start_failed", "error", err.Error())
		os.Exit(1)
	}
	defer a.Close()

	go func() {
		for {
			sweepMedia(opts.MediaDir, opts.Retention)
			select {
			case <-ctx.Done():
				return
			case <-time.After(10 * time.Minute):
			}
		}
	}()

	// Sends and presence go through one ordered queue so replies to a chat keep
	// their order (e.g. answer before approval prompt).
	work := make(chan *Envelope, 256)
	drained := make(chan struct{})
	go func() {
		for e := range work {
			handleOutbound(ctx, a, opts, e)
		}
		close(drained)
	}()
	defer func() { // flush queued replies before exiting, but never hang shutdown
		close(work)
		select {
		case <-drained:
		case <-time.After(3 * time.Second):
		}
	}()

	opts.Out.Emit("bridge.ready", "", map[string]any{"adapter": *adapter})
	in := bufio.NewReaderSize(os.Stdin, 64*1024)
	for {
		line, err := readLine(in)
		if errors.Is(err, errTooLong) {
			slog.Warn("ipc_malformed", "error", "line too long")
			continue
		}
		if err != nil {
			if err != io.EOF {
				slog.Error("stdin_error", "error", err.Error())
			}
			break
		}
		if len(strings.TrimSpace(string(line))) == 0 {
			continue
		}
		e, err := parseLine(line)
		if err != nil {
			slog.Warn("ipc_malformed", "error", err.Error())
			continue
		}
		switch e.Type {
		case "shutdown":
			slog.Info("shutdown_requested")
			return
		case "sim.inject":
			if inj, ok := a.(injector); ok {
				inj.Inject(e)
			} else {
				slog.Warn("sim_inject_ignored", "reason", "not the sim adapter")
			}
		case "media.cleanup":
			if err := cleanupMedia(opts.MediaDir, e.Str("path")); err != nil {
				slog.Warn("media_cleanup_rejected", "error", err.Error())
			}
		case "message.send", "presence.set":
			select {
			case work <- e:
			default:
				opts.Out.Emit("delivery.status", e.ChatID, map[string]any{"ref": e.ID, "status": "failed", "error": "bridge busy"})
			}
		default:
			slog.Debug("ipc_unknown_type", "type", e.Type)
		}
	}
	slog.Info("stdin_closed_exiting")
}

func handleOutbound(ctx context.Context, a Adapter, opts Options, e *Envelope) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	switch e.Type {
	case "message.send":
		id, err := a.Send(ctx, e.ChatID, e.Str("text"), e.Str("reply_to"))
		p := map[string]any{"ref": e.ID, "status": "sent", "message_id": id}
		if err != nil {
			p = map[string]any{"ref": e.ID, "status": "failed", "error": err.Error()}
		}
		opts.Out.Emit("delivery.status", e.ChatID, p)
	case "presence.set":
		if err := a.SetPresence(ctx, e.ChatID, e.Str("state")); err != nil {
			slog.Warn("presence_failed", "error", err.Error())
		}
	}
}
