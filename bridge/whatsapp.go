package main

// WhatsApp adapter built on whatsmeow (an unofficial multi-device client, not
// the WhatsApp Business API). The session database is owned by this process.

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/mdp/qrterminal/v3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
	_ "modernc.org/sqlite" // pure-Go driver: no cgo toolchain needed
)

type WhatsAppAdapter struct {
	opts   Options
	client *whatsmeow.Client
	mu     sync.Mutex
	sent   map[string]time.Time // IDs we sent; their echoes in the self-chat are ignored
}

func openClient(ctx context.Context, dataDir string) (*whatsmeow.Client, error) {
	if err := os.MkdirAll(dataDir, 0o700); err != nil {
		return nil, err
	}
	dsn := "file:" + filepath.ToSlash(filepath.Join(dataDir, "whatsmeow.db")) +
		"?_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)&_pragma=journal_mode(WAL)"
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	container := sqlstore.NewWithDB(db, "sqlite3", nil)
	if err := container.Upgrade(ctx); err != nil {
		return nil, fmt.Errorf("session db upgrade failed: %w", err)
	}
	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		return nil, err
	}
	return whatsmeow.NewClient(device, nil), nil
}

func (w *WhatsAppAdapter) Start(ctx context.Context) error {
	cli, err := openClient(ctx, w.opts.DataDir)
	if err != nil {
		return err
	}
	w.client, w.sent = cli, map[string]time.Time{}
	cli.AddEventHandler(w.onEvent)
	if cli.Store.ID == nil {
		// stay up so the gateway sees a clear state instead of a restart loop
		w.opts.Out.Emit("bridge.status", "", map[string]any{"state": "pairing_required"})
		return nil
	}
	return cli.Connect()
}

func (w *WhatsAppAdapter) Close() {
	if w.client != nil {
		w.client.Disconnect()
	}
}

func parseChat(chat string) (types.JID, error) {
	if !strings.HasPrefix(chat, "wa:") {
		return types.JID{}, errors.New("not a whatsapp chat id")
	}
	return types.ParseJID(strings.TrimPrefix(chat, "wa:"))
}

// chatID maps a JID to the stable ID used in allowlists, preferring the phone
// number form over a hidden LID when the mapping is known.
func (w *WhatsAppAdapter) chatID(ctx context.Context, jid types.JID) string {
	if jid.Server == types.HiddenUserServer {
		if pn, err := w.client.Store.LIDs.GetPNForLID(ctx, jid); err == nil && !pn.IsEmpty() {
			jid = pn
		}
	}
	return "wa:" + jid.ToNonAD().String()
}

func (w *WhatsAppAdapter) markSent(id string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	for k, t := range w.sent {
		if time.Since(t) > 10*time.Minute {
			delete(w.sent, k)
		}
	}
	w.sent[id] = time.Now()
}

func (w *WhatsAppAdapter) wasSent(id string) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	_, ok := w.sent[id]
	return ok
}

func (w *WhatsAppAdapter) Send(ctx context.Context, chat, text, replyTo string) (string, error) {
	if w.client.Store.ID == nil {
		return "", errors.New("not paired")
	}
	jid, err := parseChat(chat)
	if err != nil {
		return "", err
	}
	msg := &waE2E.Message{Conversation: proto.String(text)}
	if replyTo != "" {
		msg = &waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{
			Text:        proto.String(text),
			ContextInfo: &waE2E.ContextInfo{StanzaID: proto.String(replyTo), Participant: proto.String(jid.String())},
		}}
	}
	id := w.client.GenerateMessageID()
	w.markSent(id) // before sending: the self-chat echo can arrive before SendMessage returns
	if _, err := w.client.SendMessage(ctx, jid, msg, whatsmeow.SendRequestExtra{ID: id}); err != nil {
		return "", err
	}
	return id, nil
}

func (w *WhatsAppAdapter) SetPresence(ctx context.Context, chat, state string) error {
	if w.client.Store.ID == nil {
		return nil
	}
	jid, err := parseChat(chat)
	if err != nil {
		return err
	}
	p := types.ChatPresencePaused
	if state == "composing" {
		p = types.ChatPresenceComposing
	}
	return w.client.SendChatPresence(ctx, jid, p, types.ChatPresenceMediaText)
}

func (w *WhatsAppAdapter) onEvent(evt any) {
	ctx := context.Background()
	out := w.opts.Out
	switch v := evt.(type) {
	case *events.Message:
		w.onMessage(ctx, v)
	case *events.ChatPresence:
		if !v.IsFromMe {
			out.Emit("presence.typing", w.chatID(ctx, v.Chat), map[string]any{"state": string(v.State)})
		}
	case *events.Receipt:
		status := map[types.ReceiptType]string{types.ReceiptTypeDelivered: "delivered", types.ReceiptTypeRead: "read"}[v.Type]
		if status != "" && v.IsFromMe == false {
			for _, id := range v.MessageIDs {
				out.Emit("delivery.status", w.chatID(ctx, v.Chat), map[string]any{"message_id": id, "status": status})
			}
		}
	case *events.Connected:
		out.Emit("bridge.status", "", map[string]any{"state": "connected"})
	case *events.Disconnected:
		out.Emit("bridge.status", "", map[string]any{"state": "disconnected"})
	case *events.LoggedOut:
		slog.Error("whatsapp_logged_out", "hint", "run `clawcore pair` again")
		out.Emit("bridge.status", "", map[string]any{"state": "logged_out"})
	case *events.StreamReplaced:
		slog.Error("whatsapp_stream_replaced", "hint", "another client took over this session")
		out.Emit("bridge.status", "", map[string]any{"state": "replaced"})
	}
}

func (w *WhatsAppAdapter) isSelfChat(chat types.JID) bool {
	own := w.client.Store.ID
	return own != nil && (chat.User == own.User || (!w.client.Store.LID.IsEmpty() && chat.User == w.client.Store.LID.User))
}

func (w *WhatsAppAdapter) onMessage(ctx context.Context, v *events.Message) {
	info := v.Info
	// our own messages only count in the "message yourself" chat, and never our bot replies
	if info.IsFromMe && (!w.isSelfChat(info.Chat) || w.wasSent(info.ID)) {
		return
	}
	chat := w.chatID(ctx, info.Chat)
	m := v.Message
	text := m.GetConversation()
	ctxInfo := m.GetExtendedTextMessage().GetContextInfo()
	if text == "" {
		text = m.GetExtendedTextMessage().GetText()
	}
	var dl whatsmeow.DownloadableMessage
	var mimeType string
	var size uint64
	switch {
	case m.GetImageMessage() != nil:
		x := m.GetImageMessage()
		dl, mimeType, size, ctxInfo = x, x.GetMimetype(), x.GetFileLength(), x.GetContextInfo()
		text = x.GetCaption()
	case m.GetAudioMessage() != nil:
		x := m.GetAudioMessage()
		dl, mimeType, size, ctxInfo = x, x.GetMimetype(), x.GetFileLength(), x.GetContextInfo()
	case m.GetDocumentMessage() != nil:
		x := m.GetDocumentMessage()
		dl, mimeType, size, ctxInfo = x, x.GetMimetype(), x.GetFileLength(), x.GetContextInfo()
		text = x.GetCaption()
	case m.GetVideoMessage() != nil:
		x := m.GetVideoMessage()
		dl, mimeType, size, ctxInfo = x, x.GetMimetype(), x.GetFileLength(), x.GetContextInfo()
		text = x.GetCaption()
	}
	p := map[string]any{"message_id": info.ID, "sender": w.chatID(ctx, info.Sender), "text": text}
	if r := ctxInfo.GetStanzaID(); r != "" {
		p["reply_to"] = r
	}
	// shortcut: media downloads run inline in the event handler (keeps order, blocks
	// other events up to 60s); move to a per-chat goroutine if that becomes a problem.
	if dl != nil && w.opts.Allow[chat] {
		if int64(size) > w.opts.MaxMediaBytes {
			slog.Warn("media_too_large", "size", size)
		} else {
			dctx, cancel := context.WithTimeout(ctx, 60*time.Second)
			data, err := w.client.Download(dctx, dl)
			cancel()
			if err == nil {
				p["media"], err = saveMedia(w.opts.MediaDir, data, mimeType, w.opts.MaxMediaBytes)
			}
			if err != nil {
				slog.Warn("media_download_failed", "error", err.Error())
			}
		}
	}
	if text == "" && p["media"] == nil {
		return // reactions, protocol messages, etc.
	}
	w.opts.Out.Emit("message.inbound", chat, p)
}

// runPairing links a new device by QR code. Interactive; writes to stderr only.
func runPairing(opts Options) error {
	ctx := context.Background()
	cli, err := openClient(ctx, opts.DataDir)
	if err != nil {
		return err
	}
	if cli.Store.ID == nil {
		qr, err := cli.GetQRChannel(ctx)
		if err != nil {
			return err
		}
		if err := cli.Connect(); err != nil {
			return err
		}
		for evt := range qr {
			switch evt.Event {
			case "code":
				fmt.Fprintln(os.Stderr, "\nOn your phone: WhatsApp > Settings > Linked devices > Link a device, then scan:")
				qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stderr)
			case "success":
				fmt.Fprintln(os.Stderr, "Paired. Finishing initial sync...")
				time.Sleep(10 * time.Second)
			default:
				cli.Disconnect()
				return fmt.Errorf("pairing ended: %s", evt.Event)
			}
		}
		cli.Disconnect()
	}
	fmt.Fprintf(os.Stderr, "Linked account chat ID (\"message yourself\"): wa:%s\n", cli.Store.ID.ToNonAD().String())
	fmt.Fprintln(os.Stderr, "Add the chat IDs you want to allow to gateway.allowed_chats, e.g. \"wa:<number>@s.whatsapp.net\".")
	return nil
}
