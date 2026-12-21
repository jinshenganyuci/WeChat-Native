package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"mobileprobe/internal/model"
)

type deliveryFixture struct {
	appDelivery
	pin, key, lease string
}

func newDeliveryFixture(t *testing.T) *deliveryFixture {
	t.Helper()
	state := &deliveryFixture{pin: strings.Repeat("a", 64), key: strings.Repeat("b", 64), lease: "test-lease"}
	state.appDelivery = appDelivery{
		path: filepath.Join(t.TempDir(), "delivery.proactive"),
		read: func(name string, limit int64) ([]byte, bool) {
			return privateFileAs(name, limit, uint32(os.Getuid()), uint32(os.Getgid()))
		},
		snapshot: func() string { return state.lease },
		active: func(apply func(model.Binding, string) error) error {
			if state.lease == "" {
				return model.ErrBinding
			}
			return apply(model.Binding{Epoch: 1}, state.lease)
		},
		eligible: func(model.Binding) (string, string) { return state.pin, state.key },
	}
	return state
}

func (d *deliveryFixture) state() string {
	state, _ := d.stateFor(d.lease)
	return state
}

func TestLocalDeliveryRejectsStalePanelApproval(t *testing.T) {
	d := newDeliveryFixture(t)
	state, marker := d.stateFor(d.lease)
	if state != "off" || len(marker) != 32 || d.enable("") == nil {
		t.Fatal("expected a required opaque marker")
	}
	old := d.lease
	d.lease = "new-lease"
	if state, supplied := d.stateFor(old); state != "unavailable" || supplied != "" {
		t.Fatal("displayed the old lease but offered consent for its replacement")
	}
	if d.enable(marker) == nil || d.state() != "off" {
		t.Fatal("accepted the original dialog after another pairing took over")
	}
	d.lease = old
	d.key = strings.Repeat("f", 64)
	if d.enable(marker) == nil || d.state() != "off" {
		t.Fatal("accepted an outdated marker after rotating the key")
	}
}

func TestLocalDeliveryDefaultOffAndBindingFences(t *testing.T) {
	d := newDeliveryFixture(t)
	state, marker := d.stateFor(d.lease)
	if state != "off" || d.permits(d.pin, d.key) {
		t.Fatal("default consent must be off")
	}
	if err := d.enable(marker); err != nil || d.state() != "on" || !d.permits(d.pin, d.key) {
		t.Fatalf("panel consent was not registered: %v", err)
	}
	if err := d.enable(marker); err != nil {
		t.Fatal("enabling matching consent should be idempotent", err)
	}
	if d.permits(strings.Repeat("c", 64), d.key) || d.permits(d.pin, strings.Repeat("d", 64)) {
		t.Fatal("accepted a different owner or key")
	}
	contents, err := os.ReadFile(d.path)
	if err != nil || strings.Contains(string(contents), d.pin) || strings.Contains(string(contents), d.key) {
		t.Fatal("persisted a credential in the consent file")
	}
	d.lease = "replacement-lease"
	if d.state() != "inactive" || d.permits(d.pin, d.key) || d.enable(marker) == nil {
		t.Fatal("replacement pairing inherited consent or bypassed explicit removal")
	}
	d.lease = ""
	if d.permits(d.pin, d.key) || d.disable() != nil || d.state() != "unavailable" || d.enable(marker) == nil {
		t.Fatal("inactive pairing must be denied but revocation must remain available")
	}
	d.lease = "replacement-lease"
	d.key = ""
	if d.state() != "unavailable" || d.enable(marker) == nil {
		t.Fatal("missing delivery key must prevent opt in")
	}
	d.key, d.pin = strings.Repeat("d", 64), ""
	if d.state() != "unavailable" || d.enable(marker) == nil {
		t.Fatal("no current owner grant must prevent opt in")
	}
}

func TestLocalDeliveryRejectsUnsafeExistingFileWithoutReplacingIt(t *testing.T) {
	for _, kind := range []string{"malformed", "symlink", "hardlink", "mode", "directory"} {
		t.Run(kind, func(t *testing.T) {
			d := newDeliveryFixture(t)
			created := d.path + ".existing"
			value := deliveryGrant(d.pin, d.key, d.lease)
			if err := os.WriteFile(created, []byte(value), 0600); err != nil {
				t.Fatal(err)
			}
			var err error
			switch kind {
			case "malformed":
				err = os.WriteFile(d.path, []byte("someone else's settings\n"), 0600)
			case "symlink":
				err = os.Symlink(created, d.path)
			case "hardlink":
				err = os.Link(created, d.path)
			case "mode":
				err = os.WriteFile(d.path, []byte(value), 0644)
				if err == nil {
					err = os.Chmod(d.path, 0644)
				}
			case "directory":
				err = os.Mkdir(d.path, 0700)
			}
			before, statErr := os.Lstat(d.path)
			if err != nil || statErr != nil {
				t.Fatal(err, statErr)
			}
			if d.state() != "blocked" || d.permits(d.pin, d.key) || !errors.Is(d.enable(deliveryMarker(value)), errAppDelivery) ||
				!errors.Is(d.disable(), errAppDelivery) {
				t.Fatal("unexpected path must block both use and mutation")
			}
			after, err := os.Lstat(d.path)
			if err != nil || !os.SameFile(before, after) {
				t.Fatal("unexpected path was changed", err)
			}
			contents, err := os.ReadFile(created)
			if err != nil || string(contents) != value {
				t.Fatal("unexpected file was changed", err)
			}
		})
	}
}
