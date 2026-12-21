package main

import (
	"net"
	"os"
	"path/filepath"
	"testing"
)

func TestPairSocketRequiresExactKernelUID(t *testing.T) {
	addr := &net.UnixAddr{Net: "unix", Name: filepath.Join(t.TempDir(), "peer.sock")}
	listener, err := net.ListenUnix("unix", addr)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	client, err := net.DialUnix("unix", nil, addr)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	conn, err := listener.AcceptUnix()
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()

	uid := os.Geteuid()
	if !appPeer(conn, uid) {
		t.Fatal("did not accept the exact kernel-reported UID")
	}
	if appPeer(conn, uid+1) || appPeer(conn, uid+100000) {
		t.Fatal("accepted a neighboring UID or the same app ID in another Android user")
	}
	if _, err := client.Write([]byte("external_on 0123456789abcdef0123456789abcdef\n")); err != nil {
		t.Fatal(err)
	}
	appRequest(conn, uid+100000, nil, func() string {
		t.Fatal("unauthorized request reached the command handler")
		return ""
	}, appDelivery{})
}
