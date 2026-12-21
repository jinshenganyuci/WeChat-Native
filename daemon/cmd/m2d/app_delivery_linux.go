package main

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"mobileprobe/internal/model"
)

const appDeliveryFormat = "wn-proactive-v1:"

var errAppDelivery = errors.New("local delivery authorization unavailable")

// The only writer runs after the local pairing socket has verified the panel
// UID. Persist this consent separately from the legacy external setting, which
// also governs native replies. The directory is private to the daemon.
type appDelivery struct {
	path     string
	read     func(string, int64) ([]byte, bool)
	snapshot func() string
	active   func(func(model.Binding, string) error) error
	eligible func(model.Binding) (string, string)
	legacy   func() bool
}

func deliveryGrant(pin, key, lease string) string {
	digest := sha256.Sum256([]byte(appDeliveryFormat + "\n" + pin + "\n" + key + "\n" + lease))
	return appDeliveryFormat + hex.EncodeToString(digest[:]) + "\n"
}

// Send only a separate, opaque comparison value to the UID-checked panel.
// Neither the grant itself nor the pairing ID is part of the wire format.
func deliveryMarker(grant string) string {
	digest := sha256.Sum256([]byte("wn-panel-confirm-v1\n" + grant))
	return hex.EncodeToString(digest[:16])
}

// An unexpected object at the configured path is neither read as consent nor
// replaced. No caller can supply paths or consent contents over the socket.
func (a appDelivery) load() (string, os.FileInfo, error) {
	info, err := os.Lstat(a.path)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil, nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 {
		return "", nil, errAppDelivery
	}
	data, ok := a.read(a.path, int64(len(appDeliveryFormat)+65))
	value := string(data)
	if !ok || len(value) != len(appDeliveryFormat)+65 ||
		!strings.HasPrefix(value, appDeliveryFormat) || !strings.HasSuffix(value, "\n") {
		return "", nil, errAppDelivery
	}
	digest := value[len(appDeliveryFormat) : len(value)-1]
	if _, err := hex.DecodeString(digest); err != nil || strings.ToLower(digest) != digest {
		return "", nil, errAppDelivery
	}
	if current, err := os.Lstat(a.path); err != nil || !os.SameFile(info, current) {
		return "", nil, errAppDelivery
	}
	return value, info, nil
}

func (a appDelivery) permits(pin, key string) bool {
	if pin == "" || key == "" {
		return false
	}
	value, _, err := a.load()
	if err != nil || value == "" {
		return false
	}
	lease := a.snapshot()
	return lease != "" && value == deliveryGrant(pin, key, lease)
}

func (a appDelivery) stateFor(visibleLease string) (status, marker string) {
	value, _, err := a.load()
	if err != nil {
		return "blocked", ""
	}
	status = "unavailable"
	if value != "" {
		status = "inactive"
	}
	_ = a.active(func(binding model.Binding, lease string) error {
		if lease != visibleLease {
			return errAppDelivery
		}
		pin, key := a.eligible(binding)
		if pin == "" || key == "" {
			return errAppDelivery
		}
		grant := deliveryGrant(pin, key, lease)
		if value == "" {
			status, marker = "off", deliveryMarker(grant)
		} else if value == grant {
			status = "on"
		}
		return nil
	})
	return status, marker
}

func (a appDelivery) enable(expected string) error {
	return a.active(func(binding model.Binding, lease string) error {
		pin, key := a.eligible(binding)
		if pin == "" || key == "" {
			return errAppDelivery
		}
		value, _, err := a.load()
		if err != nil {
			return err
		}
		grant := deliveryGrant(pin, key, lease)
		if expected != deliveryMarker(grant) {
			return errAppDelivery
		}
		if value == grant {
			return nil
		}
		if value != "" {
			return errAppDelivery
		}
		f, err := os.OpenFile(a.path, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
		if err != nil {
			return err
		}
		created, statErr := f.Stat()
		n, err := f.WriteString(grant)
		if err == nil && n != len(grant) {
			err = io.ErrShortWrite
		}
		if err == nil {
			err = f.Sync()
		}
		if closeErr := f.Close(); err == nil {
			err = closeErr
		}
		if err != nil && statErr == nil {
			// Only clean up the exact private inode this operation created.
			_ = a.remove(created)
		}
		if err == nil {
			err = a.syncDirectory()
		}
		return err
	})
}

func (a appDelivery) remove(expected os.FileInfo) error {
	info, err := os.Lstat(a.path)
	if err != nil || !os.SameFile(info, expected) {
		return errAppDelivery
	}
	if err := os.Remove(a.path); err != nil {
		return err
	}
	return a.syncDirectory()
}

func (a appDelivery) syncDirectory() error {
	dir, err := os.Open(filepath.Dir(a.path))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (a appDelivery) disable() error {
	_, info, err := a.load()
	if err != nil || info == nil {
		return err
	}
	return a.remove(info)
}
