package media

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"mobileprobe/internal/model"
)

func TestConsoleUsageBoundedByClientBindingAndLifetime(t *testing.T) {
	s, d := newStoreFixture(t)
	now := time.Now()
	s.now = func() time.Time { return now }
	s.freeBytes = func() (int64, error) { return diskReserve + 100, nil }
	for _, client := range []string{model.NativeClient, "other-client"} {
		id, _, err := s.create(client, d)
		if err != nil {
			t.Fatal(err)
		}
		r := httptest.NewRequest("PATCH", "/", strings.NewReader("test"))
		r.Header.Set("Upload-Offset", "0")
		r.Header.Set("Content-Type", "application/octet-stream")
		if _, err := s.appendChunk(r, id, client, d.Binding); err != nil {
			t.Fatal(err)
		}
		if _, err = s.complete(id, client, d.Binding); err != nil {
			t.Fatal(err)
		}
	}
	u, err := s.ConsoleUsage(d.Binding)
	if err != nil || u.Bytes != 4 || u.Limit != 104 || u.VideoLimit != 100 || len(u.Refs) != 1 {
		t.Fatal("unexpected scoped usage", err)
	}
	data, err := json.Marshal(u)
	if err != nil || strings.Contains(string(data), model.NativeClient) || strings.Contains(string(data), d.Filename) {
		t.Fatal("media reference leaked")
	}
	other := d.Binding
	other.Epoch++
	if u, err = s.ConsoleUsage(other); err != nil || u.Bytes != 0 || len(u.Refs) != 0 {
		t.Fatal("cross-epoch usage", err)
	}
	now = now.Add(mediaTTL + time.Second)
	if u, err = s.ConsoleUsage(d.Binding); err != nil || u.Bytes != 0 || len(u.Refs) != 0 {
		t.Fatal("expired usage", err)
	}
}
