package ledger

import (
	"bytes"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func beginMediaInbox(t *testing.T, s *Store, b model.Binding, start int64) int64 {
	t.Helper()
	after, _, gen, err := s.Inbox(b)
	if err != nil || after != -1 {
		t.Fatal("expected a fresh inbox", after, err)
	}
	if err := s.AcceptInbox(b, after, gen, start, nil); err != nil {
		t.Fatal(err)
	}
	return gen
}

func mediaDM(id string, localID int64, kind string) model.Inbound {
	m := incomingDM(id, "friend")
	m.Kind, m.LocalID, m.Text = kind, localID, ""
	return m
}

func cannotRead(t *testing.T, s *Store, client string, b model.Binding, id string, want error) {
	t.Helper()
	got, err := s.InboundMedia(client, b, id)
	if !errors.Is(err, want) || got.LocalID != 0 || got.SenderID != "" || got.MessageID != "" {
		t.Fatalf("expected an empty lookup and %v, got %v, %v", want, got, err)
	}
}

func TestQuotedMediaUsesOnlyTheAuthorizedOuterEvent(t *testing.T) {
	for _, kind := range []string{"image", "native_gif", "file", "video"} {
		t.Run(kind, func(t *testing.T) {
			s, b, _ := setup(t)
			grant(t, s, b, "friend", "second")
			gen := beginMediaInbox(t, s, b, 10)
			now := time.Now().UTC()
			s.now = func() time.Time { return now }
			quote := roomQuestion("701")
			quote.LocalID, quote.Kind, quote.Text = 11, "quote", "请看这份原件"
			quote.Quoted = &model.Quoted{MessageID: "315", Kind: kind, Available: true}
			quote.QuotedMedia = true
			if err := s.AcceptScannedInbox(b, 10, gen, 11, []model.Inbound{quote}, QuoteOwner{}, true); err != nil {
				t.Fatal(err)
			}
			page, err := s.Events(native, b, 0, 10)
			if err != nil || len(page.Items) != 1 {
				t.Fatal("the original must not be added to the stream", len(page.Items), err)
			}
			event := page.Items[0]
			var exposed model.Inbound
			if err := json.Unmarshal(event.Data, &exposed); err != nil || exposed.Kind != "quote" || !exposed.QuotedMedia ||
				exposed.LocalID != 0 || exposed.Quoted == nil || *exposed.Quoted != *quote.Quoted {
				t.Fatal("wrong public quote", exposed, err)
			}
			cannotRead(t, s, owner, b, event.EventID, model.ErrForbidden)
			cannotRead(t, s, native, b, quote.Quoted.MessageID, model.ErrNotFound)
			got, err := s.InboundMedia(native, b, event.EventID)
			if err != nil || got.LocalID != quote.LocalID || got.SenderID != quote.SenderID ||
				got.MessageID != quote.MessageID || got.Conversation != quote.Conversation || got.Kind != kind ||
				got.Quoted == nil || *got.Quoted != *quote.Quoted || !got.MediaUntil.Equal(now.Add(replyWindow)) {
				t.Fatal("fetch lost the verified outer event identity or reference", got, err)
			}
			if _, _, err := s.ClaimTranscript(native, b, event.EventID); !errors.Is(err, model.ErrNotFound) {
				t.Fatal("quoted media authorized a transcript", err)
			}
			for attempt := 0; attempt < 2; attempt++ {
				if _, start, err := s.ClaimDownload(native, b, event.EventID); err != nil || start != (attempt == 0) {
					t.Fatal("incorrect native download permission", attempt, start, err)
				}
			}
			if kind == "file" {
				grant(t, s, b, "second")
				cannotRead(t, s, native, b, event.EventID, model.ErrNotFound)
				grant(t, s, b, "friend", "second")
				cannotRead(t, s, native, b, event.EventID, model.ErrNotFound)
			} else {
				now = now.Add(replyWindow)
				cannotRead(t, s, native, b, event.EventID, model.ErrNotFound)
			}
		})
	}
}

func TestPrivateMediaAndFollowingTextPreserveSeparateIdentities(t *testing.T) {
	for _, kind := range []string{"file", "image", "video", "native_gif"} {
		t.Run(kind, func(t *testing.T) {
			s, b, _ := setup(t)
			grant(t, s, b, "friend")
			gen := beginMediaInbox(t, s, b, 10)
			original := mediaDM("401", 11, kind)
			next := incomingDM("402", "friend")
			next.LocalID, next.Text = 12, "请整理刚才的附件"
			quote := mediaDM("403", 13, "quote")
			quote.Text, quote.QuotedMedia = "附件呢？", true
			quote.Quoted = &model.Quoted{MessageID: original.MessageID, Kind: kind, Available: true}
			other := quote
			other.MessageID, other.LocalID, other.Conversation.ID = "404", 14, "another"
			if err := s.AcceptScannedInbox(b, 10, gen, 14, []model.Inbound{original, next, quote, other}, QuoteOwner{}, true); err != nil {
				t.Fatal(err)
			}
			page, err := s.Events(native, b, 0, 8)
			if err != nil || len(page.Items) != 3 || page.NextAfter != 3 {
				t.Fatal("dropped event or accepted cross-chat quote", len(page.Items), err)
			}
			if err = s.Ack(native, b, 3); err != nil {
				t.Fatal(err)
			}
			cannotRead(t, s, native, b, page.Items[1].EventID, model.ErrNotFound)
			for i, expected := range map[int]model.Inbound{0: original, 2: quote} {
				got, start, err := s.ClaimDownload(native, b, page.Items[i].EventID)
				if err != nil || !start || got.LocalID != expected.LocalID || got.MessageID != expected.MessageID ||
					got.Kind != kind || got.Conversation != original.Conversation || got.QuotedMedia != (i == 2) {
					t.Fatal("lost immutable native identity", got, err)
				}
			}
			grant(t, s, b)
			cannotRead(t, s, native, b, page.Items[2].EventID, model.ErrNotFound)
		})
	}
}

func TestQuotedMediaProofCannotComeFromAnUnscopedImport(t *testing.T) {
	for _, mode := range []string{"direct", "unscoped", "legacy", "missing-original-proof", "private-legacy", "private-missing-proof", "unknown", "voice", "unmentioned-owner"} {
		t.Run(mode, func(t *testing.T) {
			s, b, _ := setup(t)
			p := testDeliveryPolicy(s, b)
			p.ActivePair = "test-pair"
			grant(t, s, b, "friend")
			gen := beginMediaInbox(t, s, b, 10)
			quote := roomQuestion("701")
			quote.LocalID, quote.Kind, quote.Text = 11, "quote", "请看这份原件"
			quote.Quoted = &model.Quoted{MessageID: "315", Kind: "file", Available: true}
			quote.QuotedMedia = true
			if mode == "private-legacy" || mode == "private-missing-proof" {
				quote.Conversation = model.Target{Type: "contact", ID: "friend"}
				quote.NativeMentions, quote.MentionsSelf, quote.MentionsVerified = nil, false, false
				quote.QuotedMedia = mode == "private-legacy"
			} else if mode == "unknown" {
				quote.Quoted.Kind, quote.Quoted.Available = "unknown", false
			} else if mode == "voice" {
				quote.Quoted.Kind = "voice"
			} else if mode == "unmentioned-owner" {
				quote.NativeMentions, quote.MentionsSelf, quote.MentionsVerified = nil, false, false
				quote.OwnerBotQuote = quote.Quoted.MessageID
			} else if mode == "missing-original-proof" {
				quote.QuotedMedia = false
			}
			var err error
			switch mode {
			case "direct":
				err = s.Incoming(native, b, quote)
			case "unscoped":
				err = s.AcceptInbox(b, 10, gen, 11, []model.Inbound{quote})
			default:
				scan := s.InboxOwner(b, []string{"friend"})
				err = s.AcceptScannedInbox(b, 10, gen, 11, []model.Inbound{quote}, scan, mode != "legacy" && mode != "private-legacy")
			}
			if err != nil {
				t.Fatal(err)
			}
			page, err := s.Events(native, b, 0, 10)
			if err != nil || len(page.Items) != 1 || bytes.Contains(page.Items[0].Data, []byte("quoted_media")) {
				t.Fatal("quote preview should survive without its media flag", page.Items, err)
			}
			cannotRead(t, s, native, b, page.Items[0].EventID, model.ErrNotFound)
		})
	}
}

func TestMediaLocatorsPrivateBoundAndDurable(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 20)
	room := roomQuestion("9223372036854775807")
	room.Kind, room.Text, room.LocalID = "file", "", 23
	text := incomingDM("3004", "friend")
	text.LocalID = 24
	items := []model.Inbound{
		mediaDM("3001", 21, "image"),
		mediaDM("3002", 22, "native_gif"),
		room, text,
		mediaDM("3001", 25, "file"), // Never retarget an existing event.
	}
	if err := s.AcceptInbox(b, 20, g, 25, items); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(native, b, 4); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	page, err := s.Events(native, b, 0, 10)
	if err != nil || len(page.Items) != 4 {
		t.Fatal(len(page.Items), err)
	}
	for i, event := range page.Items {
		if bytes.Contains(event.Data, []byte("local_id")) {
			t.Fatal("private locator leaked")
		}
		if i == 3 {
			cannotRead(t, s, native, b, event.EventID, model.ErrNotFound)
			continue
		}
		got, err := s.InboundMedia(native, b, event.EventID)
		m := items[i]
		if err != nil || !got.MediaUntil.Equal(event.OccurredAt.Add(replyWindow)) ||
			got.LocalID != m.LocalID || got.SenderID != m.SenderID ||
			got.MessageID != m.MessageID || got.Kind != m.Kind || got.Conversation != m.Conversation {
			t.Fatal("lost original identity", got, err)
		}
	}
	id := page.Items[0].EventID
	cannotRead(t, s, owner, b, id, model.ErrForbidden)
	cannotRead(t, s, native, b, "", model.ErrInvalid)
	cannotRead(t, s, native, b, "3001", model.ErrNotFound)
	other := b
	other.InstallationID = "another"
	cannotRead(t, s, native, other, id, model.ErrBinding)
	next, err := s.Rebind(b.InstallationID, b.AccountID)
	if err != nil {
		t.Fatal(err)
	}
	grant(t, s, next, "friend")
	beginMediaInbox(t, s, next, 0)
	cannotRead(t, s, native, b, id, model.ErrBinding)
	cannotRead(t, s, native, next, id, model.ErrNotFound)
}

func TestMediaRevocationAndExpiry(t *testing.T) {
	s, b, _ := setup(t)
	now := time.Now().UTC()
	s.now = func() time.Time { return now }
	grant(t, s, b, "friend", "second")
	g := beginMediaInbox(t, s, b, 0)
	second := mediaDM("32", 2, "file")
	second.SenderID, second.Conversation.ID = "second", "second"
	if err := s.AcceptInbox(b, 0, g, 2, []model.Inbound{mediaDM("31", 1, "image"), second}); err != nil {
		t.Fatal(err)
	}
	page, err := s.Events(native, b, 0, 2)
	if err != nil || len(page.Items) != 2 {
		t.Fatal(err)
	}
	first, kept := page.Items[0].EventID, page.Items[1].EventID
	if _, err := s.InboundMedia(native, b, first); err != nil {
		t.Fatal(err)
	}
	grant(t, s, b, "second")
	cannotRead(t, s, native, b, first, model.ErrNotFound)
	grant(t, s, b, "friend", "second")
	beginMediaInbox(t, s, b, 2)
	cannotRead(t, s, native, b, first, model.ErrNotFound)
	if _, err := s.InboundMedia(native, b, kept); err != nil {
		t.Fatal("unrelated revocation blocked access", err)
	}
	// The original file is accessible beyond the old one-hour limit but
	// never beyond the seven-day event retention boundary.
	now = now.Add(7*24*time.Hour - time.Second)
	if m, err := s.InboundMedia(native, b, kept); err != nil || !m.MediaUntil.Equal(now.Add(time.Second)) {
		t.Fatal("authorized attachment did not survive until event expiry", err)
	}
	now = now.Add(time.Second)
	cannotRead(t, s, native, b, kept, model.ErrNotFound)
	now = now.Add(8 * 24 * time.Hour)
	if err := s.Prune(); err != nil {
		t.Fatal(err)
	}
	var n int
	if err := s.db.QueryRow("SELECT COUNT(*) FROM incoming").Scan(&n); err != nil || n != 0 {
		t.Fatal("expired locator retained", n, err)
	}
}

func TestM3MigrationNeverBackfillsMedia(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 0)
	id := oneMessage(t, s, b, mediaDM("1234", 1, "file"))
	cannotRead(t, s, native, b, id, model.ErrNotFound)
	if _, err := s.db.Exec(`ALTER TABLE incoming DROP COLUMN transcript_claimed; ALTER TABLE incoming DROP COLUMN download_claimed;
		ALTER TABLE incoming DROP COLUMN local_id; PRAGMA user_version=2`); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	batch := []model.Inbound{
		mediaDM("1234", 1, "file"),
		mediaDM("001", 2, "image"),
		mediaDM("9223372036854775808", 3, "image"),
		mediaDM("1235", 4, "image"),
	}
	if err := s.AcceptInbox(b, 0, g, 4, batch); err != nil {
		t.Fatal(err)
	}
	p, err := s.Events(native, b, 0, 10)
	if err != nil || len(p.Items) != 4 || p.Items[0].EventID != id {
		t.Fatal("migration changed the stream", err)
	}
	for _, e := range p.Items[:3] {
		cannotRead(t, s, native, b, e.EventID, model.ErrNotFound)
	}
	if m, err := s.InboundMedia(native, b, p.Items[3].EventID); err != nil || m.LocalID != 4 {
		t.Fatal("new media not readable after migration", err)
	}
}

func TestDownloadClaimSingleIssuer(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 0)
	batch := []model.Inbound{
		mediaDM("501", 1, "image"),
		mediaDM("502", 2, "file"),
		mediaDM("503", 3, "native_gif"),
		mediaDM("504", 4, "file"),
	}
	if err := s.AcceptInbox(b, 0, g, 4, batch); err != nil {
		t.Fatal(err)
	}
	p, err := s.Events(native, b, 0, 10)
	if err != nil || len(p.Items) != 4 {
		t.Fatal(err)
	}
	image, file := p.Items[0].EventID, p.Items[1].EventID
	if _, start, err := s.ClaimDownload(owner, b, image); start || !errors.Is(err, model.ErrForbidden) {
		t.Fatal("foreign claimant", start, err)
	}
	if _, err := s.InboundMedia(native, b, image); err != nil {
		t.Fatal(err)
	}
	// The store must return a grant only after the marker transaction commits.
	if _, err := s.db.Exec(`CREATE TEMP TRIGGER prevent_claim BEFORE UPDATE OF download_claimed
		ON incoming BEGIN SELECT RAISE(ABORT,'injected'); END`); err != nil {
		t.Fatal(err)
	}
	if m, start, err := s.ClaimDownload(native, b, image); start || err == nil || m.LocalID != 0 {
		t.Fatal("failed marker granted a download", m, start, err)
	}
	if _, err := s.db.Exec("DROP TRIGGER prevent_claim"); err != nil {
		t.Fatal(err)
	}
	workers := make(chan bool, 12)
	for i := 0; i < cap(workers); i++ {
		go func() {
			m, start, err := s.ClaimDownload(native, b, image)
			if err != nil || m.LocalID != 1 || m.Kind != "image" {
				t.Error("claim lost locator", m, err)
			}
			workers <- start
		}()
	}
	issued := 0
	for i := 0; i < cap(workers); i++ {
		if <-workers {
			issued++
		}
	}
	if issued != 1 {
		t.Fatal("download grants", issued)
	}
	if m, start, err := s.ClaimDownload(native, b, file); err != nil || !start || m.LocalID != 2 {
		t.Fatal("independent file not granted", m, start, err)
	}
	if m, start, err := s.ClaimDownload(native, b, p.Items[2].EventID); err != nil || !start || m.Kind != "native_gif" {
		t.Fatal("uncached sticker not granted a native load", m, start, err)
	}
	// Interrupted prior downloads must not get a second permit.
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	for i, e := range p.Items[:3] {
		if m, start, err := s.ClaimDownload(native, b, e.EventID); err != nil || start || m.LocalID != batch[i].LocalID {
			t.Fatal("unexpected download after reopen", m, start, err)
		}
	}
	grant(t, s, b)
	if _, start, err := s.ClaimDownload(native, b, p.Items[3].EventID); start || !errors.Is(err, model.ErrNotFound) {
		t.Fatal("revoked download granted", start, err)
	}
}

func TestM4MigrationPreservesReadNotDownload(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 0)
	if err := s.AcceptInbox(b, 0, g, 1, []model.Inbound{mediaDM("787", 1, "file")}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.db.Exec("ALTER TABLE incoming DROP COLUMN transcript_claimed; ALTER TABLE incoming DROP COLUMN download_claimed; PRAGMA user_version=3"); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	p, err := s.Events(native, b, 0, 1)
	if err != nil || len(p.Items) != 1 {
		t.Fatal(err)
	}
	m, start, err := s.ClaimDownload(native, b, p.Items[0].EventID)
	if err != nil || start || m.LocalID != 1 {
		t.Fatal("legacy read opened a native download", m, start, err)
	}
}

func TestNativeTranscriptMigrationPreservesItsOwnClaim(t *testing.T) {
	s, b, path := setup(t)
	grant(t, s, b, "friend")
	g := beginMediaInbox(t, s, b, 0)
	items := []model.Inbound{mediaDM("787", 1, "voice"), mediaDM("788", 2, "file")}
	if err := s.AcceptInbox(b, 0, g, 2, items); err != nil {
		t.Fatal(err)
	}
	p, err := s.Events(native, b, 0, 2)
	if err != nil || len(p.Items) != 2 {
		t.Fatal(err)
	}
	id, file := p.Items[0].EventID, p.Items[1].EventID
	if _, err := s.db.Exec(`ALTER TABLE incoming DROP COLUMN transcript_claimed;
		UPDATE incoming SET download_claimed=1 WHERE event_id=?; PRAGMA user_version=4`, id); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	if _, _, err := s.ClaimDownload(native, b, id); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("legacy audio remains fetchable", err)
	}
	if _, _, err := s.ClaimTranscript(native, b, file); !errors.Is(err, model.ErrNotFound) {
		t.Fatal("wrong event kind was transcribed", err)
	}
	if _, start, err := s.ClaimDownload(native, b, file); err != nil || !start {
		t.Fatal("transcript interfered with image/file download grant", err)
	}
	if m, start, err := s.ClaimTranscript(native, b, id); err != nil || !start || m.LocalID != 1 {
		t.Fatal("legacy audio download blocked first conversion", m, start, err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s = openTest(t, path)
	if m, start, err := s.ClaimTranscript(native, b, id); err != nil || start || m.LocalID != 1 {
		t.Fatal("one-time conversion claim lost after reopen", m, start, err)
	}
}
