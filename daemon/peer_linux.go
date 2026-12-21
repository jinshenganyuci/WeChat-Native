package main

import (
	"net"
	"syscall"
)

// Android uses the Linux socket API. This UID is pinned to the isolated M1
// installation. If the app is reinstalled, verify its UID before changing it.
const cloneUID = 99910355

type peerRole uint8

const (
	roleDenied peerRole = iota
	roleService
	roleClone
	roleTCPProbe
	rolePaired
)

func roleForUID(serviceUID int, peerUID uint32) peerRole {
	if serviceUID <= 0 || serviceUID == cloneUID || peerUID == 0 {
		return roleDenied
	}
	switch peerUID {
	case uint32(serviceUID):
		return roleService
	case cloneUID:
		return roleClone
	default:
		return roleDenied
	}
}

func unixPeerRole(conn net.Conn, serviceUID int) peerRole {
	unixConn, ok := conn.(*net.UnixConn)
	if !ok {
		return roleDenied
	}
	raw, err := unixConn.SyscallConn()
	if err != nil {
		return roleDenied
	}
	var cred *syscall.Ucred
	var sockErr error
	err = raw.Control(func(fd uintptr) {
		cred, sockErr = syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
	})
	if err != nil || sockErr != nil || cred == nil {
		return roleDenied
	}
	return roleForUID(serviceUID, cred.Uid)
}

func tcpRole(local, remote net.Addr, paired bool) peerRole {
	bound, localOK := local.(*net.TCPAddr)
	peer, peerOK := remote.(*net.TCPAddr)
	if !localOK || !peerOK || !bound.IP.IsLoopback() || !peer.IP.IsLoopback() {
		return roleDenied
	}
	if paired {
		if bound.String() == pairedAddr && peer.IP.To4() != nil {
			return rolePaired
		}
		return roleDenied
	}
	if bound.String() == pairedAddr {
		return roleDenied
	}
	return roleTCPProbe
}

func identifyClient(conn net.Conn, serviceUID int, paired bool) peerRole {
	if tcp, ok := conn.(*net.TCPConn); ok {
		return tcpRole(tcp.LocalAddr(), tcp.RemoteAddr(), paired)
	}
	if paired {
		return roleDenied
	}
	return unixPeerRole(conn, serviceUID)
}

func trustedServer(conn net.Conn, serviceUID int) bool {
	return unixPeerRole(conn, serviceUID) == roleService
}
