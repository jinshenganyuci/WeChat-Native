package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"os/signal"
	"runtime"
	"strconv"
	"sync"
	"syscall"
	"time"
)

const (
	defaultAddr        = "@cc.nanci.hermes.m1.999.v1"
	tcpControlAddr     = "127.0.0.1:38671"
	pairedAddr         = "127.0.0.1:38672"
	operationTimeout   = 3 * time.Second
	maxConnections     = 8
	exitFailure        = 1
	exitUsage          = 2
	requestPing        = "PING"
	requestCloneReady  = "READY 999 3240"
	requestPairedReady = "PAIR_READY 999 3240"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := run(ctx, os.Args[1:], os.Stdout, os.Stderr)
	stop()
	os.Exit(code)
}

func run(ctx context.Context, args []string, out, errOut io.Writer) int {
	if len(args) == 1 && (args[0] == "-h" || args[0] == "--help") {
		usage(out)
		return 0
	}
	if len(args) == 0 || (args[0] != "serve" && args[0] != "probe" && args[0] != "supervisor") {
		usage(errOut)
		return exitUsage
	}
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	keyPath := flags.String("key", "", "path to a raw 32-byte key file with mode 0600")
	addr := defaultAddr
	var paired bool
	if args[0] != "probe" {
		flags.BoolVar(&paired, "paired", false, "fixed loopback readiness diagnostic")
	}
	if args[0] != "supervisor" {
		flags.StringVar(&addr, "addr", defaultAddr, "fixed abstract socket or numeric loopback address and port")
	}
	if err := flags.Parse(args[1:]); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			usage(out)
			return 0
		}
		usage(errOut)
		return exitUsage
	}
	var addrSet, pairedSet bool
	flags.Visit(func(f *flag.Flag) {
		addrSet = addrSet || f.Name == "addr"
		pairedSet = pairedSet || f.Name == "paired"
	})
	if flags.NArg() != 0 || *keyPath == "" || !validAddr(addr) || (addrSet && pairedSet) {
		usage(errOut)
		return exitUsage
	}
	uid := os.Geteuid()
	if !validServiceUID(runtime.GOOS, os.Getuid(), uid) {
		fmt.Fprintln(errOut, "error=invalid_service_uid")
		return exitFailure
	}
	key, err := loadKey(*keyPath, uid)
	if err != nil {
		fmt.Fprintln(errOut, "error=key_unavailable")
		return exitFailure
	}
	if args[0] == "supervisor" {
		return supervise(ctx, *keyPath, paired, out, errOut)
	}
	if args[0] == "probe" {
		if err := probe(ctx, addr, &key, operationTimeout); err != nil {
			fmt.Fprintln(errOut, "error=probe_failed")
			return exitFailure
		}
		fmt.Fprintln(out, "event=pong")
		return 0
	}
	network := networkFor(addr)
	if paired {
		network, addr = "tcp4", pairedAddr
	}
	listener, err := net.Listen(network, addr)
	if err != nil {
		fmt.Fprintln(errOut, "error=listen_failed")
		return exitFailure
	}
	fmt.Fprintln(out, "event=listening")
	if err := serve(ctx, listener, &key, operationTimeout, maxConnections, paired, func(event string) {
		fmt.Fprintf(out, "event=%s\n", event)
	}); err != nil {
		fmt.Fprintln(errOut, "error=accept_failed")
		return exitFailure
	}
	return 0
}

func usage(out io.Writer) {
	fmt.Fprintln(out, "Usage: mobileprobe {serve|probe} --key PATH [--addr "+defaultAddr+"]")
	fmt.Fprintln(out, "       mobileprobe {serve|supervisor} --key PATH --paired")
	fmt.Fprintln(out, "       mobileprobe supervisor --key PATH")
	fmt.Fprintln(out, "TCP probe only: --addr "+tcpControlAddr)
}

const androidServiceUID = 99910048

func validServiceUID(platform string, real, effective int) bool {
	if real != effective || real <= 0 || real == cloneUID {
		return false
	}
	switch platform {
	case "android":
		return real == androidServiceUID
	case "linux":
		return true
	default:
		return false
	}
}

func networkFor(addr string) string {
	if addr == defaultAddr {
		return "unix"
	}
	return "tcp"
}

func validAddr(addr string) bool {
	if addr == defaultAddr {
		return true
	}
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return false
	}
	for _, r := range port {
		if r < '0' || r > '9' {
			return false
		}
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 {
		return false
	}
	ip, err := netip.ParseAddr(host)
	return err == nil && ip.Zone() == "" && ip.Unmap().IsLoopback() &&
		netip.AddrPortFrom(ip.Unmap(), uint16(n)).String() != pairedAddr
}

func loadKey(path string, uid int) (secret, error) {
	var key secret
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return key, err
	}
	file := os.NewFile(uintptr(fd), path)
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return key, err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || int(stat.Uid) != uid || stat.Nlink != 1 || info.Mode() != 0600 || info.Size() != secretSize {
		return key, errors.New("invalid key metadata")
	}
	var contents [secretSize + 1]byte
	n, err := io.ReadFull(file, contents[:])
	if n != secretSize || !errors.Is(err, io.ErrUnexpectedEOF) {
		return key, errors.New("invalid key length")
	}
	copy(key[:], contents[:secretSize])
	return key, nil
}

func serve(ctx context.Context, listener net.Listener, key *secret, timeout time.Duration, maxConcurrent int, paired bool, onEvent func(string)) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stopListener := context.AfterFunc(ctx, func() { _ = listener.Close() })
	defer stopListener()
	defer listener.Close()
	var workers sync.WaitGroup
	slots := make(chan struct{}, maxConcurrent)
	var eventMu sync.Mutex
	emit := func(event string) {
		eventMu.Lock()
		defer eventMu.Unlock()
		onEvent(event)
	}
	for {
		conn, err := listener.Accept()
		if err != nil {
			shutdown := ctx.Err() != nil
			cancel()
			workers.Wait()
			if shutdown {
				return nil
			}
			return err
		}
		select {
		case slots <- struct{}{}:
			workers.Add(1)
			go func() {
				defer workers.Done()
				defer func() { <-slots }()
				handleConn(ctx, conn, key, timeout, paired, emit)
			}()
		default:
			_ = conn.Close()
		}
	}
}

func handleConn(ctx context.Context, conn net.Conn, key *secret, timeout time.Duration, paired bool, onEvent func(string)) {
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	if err := conn.SetDeadline(time.Now().Add(timeout)); err != nil {
		return
	}
	role := identifyClient(conn, os.Geteuid(), paired)
	if role == roleDenied {
		return
	}
	exchange(conn, key, role, onEvent)
}

func exchange(conn io.ReadWriter, key *secret, role peerRole, onEvent func(string)) {
	s, err := serverHandshake(conn, key)
	if err != nil {
		return
	}
	payload, err := s.readFrame(conn, requestLabel)
	if err != nil {
		return
	}
	var reply, event string
	switch {
	case (role == roleService || role == roleTCPProbe) && string(payload) == requestPing:
		reply, event = "PONG", "ping"
	case role == roleClone && string(payload) == requestCloneReady:
		reply, event = "ACK", "ready"
	case role == rolePaired && string(payload) == requestPairedReady:
		// Only possession of the designated key is verified. TCP cannot
		// attest the caller's Android UID, user, app or build.
		reply, event = "PAIR_ACK", "paired_ready"
	default:
		return
	}
	if err := s.writeFrame(conn, responseLabel, []byte(reply)); err == nil {
		onEvent(event)
	}
}

func probe(ctx context.Context, addr string, key *secret, timeout time.Duration) error {
	if !validAddr(addr) {
		return errProtocol
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	var dialer net.Dialer
	conn, err := dialer.DialContext(ctx, networkFor(addr), addr)
	if err != nil {
		return err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	deadline, _ := ctx.Deadline()
	if err := conn.SetDeadline(deadline); err != nil {
		return err
	}
	if addr == defaultAddr && !trustedServer(conn, os.Geteuid()) {
		return errProtocol
	}
	s, err := clientHandshake(conn, key)
	if err != nil {
		return err
	}
	if err := s.writeFrame(conn, requestLabel, []byte(requestPing)); err != nil {
		return err
	}
	reply, err := s.readFrame(conn, responseLabel)
	if err != nil {
		return err
	}
	if string(reply) != "PONG" {
		return errProtocol
	}
	return nil
}
