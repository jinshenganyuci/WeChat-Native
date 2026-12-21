package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"strings"
	"syscall"
	"time"

	"mobileprobe/internal/pairing"
)

const appSocket = "@cc.nanci.hermes.pair.v1"

// Android LocalSocket validates the daemon UID. Here the kernel, never an
// intent or an HTTP header, identifies the pinned app in its Android user.
func appPeer(c *net.UnixConn, uid int) bool {
	raw, err := c.SyscallConn()
	if err != nil {
		return false
	}
	var allowed bool
	err = raw.Control(func(fd uintptr) {
		peer, e := syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
		allowed = e == nil && int(peer.Uid) == uid
	})
	return err == nil && allowed
}

type appStatus struct {
	OK        bool   `json:"ok"`
	Address   string `json:"address"`
	Paired    bool   `json:"paired"`
	Connected bool   `json:"connected"`
	Label     string `json:"label"`
	Token     string `json:"token,omitempty"`
	TTL       int    `json:"ttl_seconds,omitempty"`
	External  string `json:"external,omitempty"`
	Marker    string `json:"external_marker,omitempty"`
	Legacy    bool   `json:"external_legacy,omitempty"`
}

func appRequest(c *net.UnixConn, uid int, m *pairing.Manager, address func() string, delivery appDelivery) {
	defer c.Close()
	if !appPeer(c, uid) || c.SetDeadline(time.Now().Add(2*time.Second)) != nil {
		return
	}
	req, err := bufio.NewReaderSize(c, 48).ReadSlice('\n')
	if err != nil {
		return
	}
	var out appStatus
	out.Address = address()
	switch string(req) {
	case "status\n":
	case "issue\n":
		if out.Address == "" {
			return
		}
		out.Token, err = m.Issue()
		if err == nil {
			out.TTL = 300
		}
	case "revoke\n":
		err = m.Revoke()
	case "external_off\n":
		err = delivery.disable()
	default:
		marker, ok := strings.CutPrefix(string(req[:len(req)-1]), "external_on ")
		if !ok || len(marker) != 32 {
			return
		}
		err = delivery.enable(marker)
	}
	out.OK = err == nil
	var visibleLease string
	out.Paired, out.Connected, out.Label, visibleLease = m.LocalSnapshot()
	out.External, out.Marker = delivery.stateFor(visibleLease)
	out.Legacy = delivery.legacy()
	_ = json.NewEncoder(c).Encode(out)
}

func serveApp(ctx context.Context, options lanOptions, m *pairing.Manager, address func() string, delivery appDelivery) error {
	if options.AppID == 0 {
		return nil
	}
	uid, ok := options.appUID()
	if options.User != os.Getuid()/100000 || !ok || m == nil {
		return errors.New("invalid app identity")
	}
	l, err := net.ListenUnix("unix", &net.UnixAddr{Net: "unix", Name: appSocket})
	if err != nil {
		return err
	}
	defer l.Close()
	stop := context.AfterFunc(ctx, func() { _ = l.Close() })
	defer stop()
	for {
		c, err := l.AcceptUnix()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		appRequest(c, uid, m, address, delivery)
	}
}
