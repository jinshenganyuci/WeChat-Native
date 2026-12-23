// Command m2d runs in the foreground under the Android M2 supervisor.
// The supervisor owns privilege dropping, process restart and the PID lock.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"

	"mobileprobe/internal/bridge"
	"mobileprobe/internal/console"
	"mobileprobe/internal/httpapi"
	"mobileprobe/internal/ledger"
	"mobileprobe/internal/media"
	"mobileprobe/internal/model"
	"mobileprobe/internal/pairing"
)

const (
	serviceID   = 99909041
	inetGroup   = 3003
	dataDir     = "/data/local/hermes-m2/data"
	ipcAddress  = "127.0.0.1:38673"
	setupFailed = 125
)

var events = log.New(os.Stderr, "m2d ", log.Ldate|log.Ltime|log.LUTC)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	code := run(ctx)
	stop()
	os.Exit(code)
}

func validProcess() bool {
	if runtime.GOOS != "android" || len(os.Args) != 1 ||
		os.Getuid() != serviceID || os.Geteuid() != serviceID ||
		os.Getgid() != serviceID || os.Getegid() != serviceID {
		return false
	}
	groups, err := os.Getgroups()
	if err != nil || len(groups) != 1 || groups[0] != inetGroup {
		return false
	}
	dir, err := os.Lstat(dataDir)
	if err != nil || !dir.IsDir() || dir.Mode().Perm() != 0700 {
		return false
	}
	stat, ok := dir.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != serviceID || stat.Gid != serviceID {
		return false
	}
	cwd, err := os.Stat(".")
	return err == nil && os.SameFile(dir, cwd)
}

// Check the opened descriptor, not the name. Never follow links or block on
// a FIFO. Restrict the amount read even if the file grows after fstat.
func privateFile(name string, limit int64) ([]byte, bool) {
	return privateFileAs(name, limit, serviceID, serviceID)
}

func privateFileAs(name string, limit int64, uid, gid uint32) ([]byte, bool) {
	f, err := os.OpenFile(name, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 ||
		info.Size() <= 0 || info.Size() > limit {
		return nil, false
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != uid || stat.Gid != gid || stat.Nlink != 1 {
		return nil, false
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	return data, err == nil && int64(len(data)) == info.Size()
}

func hexFile(name string, length int) (string, bool) {
	raw, ok := privateFile(name, int64(length+1))
	value := strings.TrimSuffix(string(raw), "\n")
	if !ok || len(value) != length {
		return "", false
	}
	for _, c := range value {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return "", false
		}
	}
	return value, true
}

type credentials struct {
	server    tls.Certificate
	config    *tls.Config
	pin       string
	pluginPin string
	installID string
	secret    []byte
}

func loadCredentials() (credentials, bool) {
	var c credentials
	cert, ok := privateFile("server.pem", 64<<10)
	if !ok {
		return c, false
	}
	key, ok := privateFile("server.key", 64<<10)
	defer clear(key)
	if !ok {
		return c, false
	}
	server, err := tls.X509KeyPair(cert, key)
	if err != nil {
		return c, false
	}
	ca, ok := privateFile("ca.pem", 64<<10)
	pool := x509.NewCertPool()
	if !ok || !pool.AppendCertsFromPEM(ca) {
		return c, false
	}
	// A different trust anchor and pin for the isolated plugin. Do not export
	// the Mac client key, IPC secret, or phone server key to the container.
	pluginCA, hasPlugin := privateFile("plugin-ca.pem", 64<<10)
	if hasPlugin {
		if !pool.AppendCertsFromPEM(pluginCA) {
			return c, false
		}
		if c.pluginPin, ok = hexFile("plugin.sha256", 64); !ok {
			return c, false
		}
	} else if _, err := os.Lstat("plugin-ca.pem"); !os.IsNotExist(err) {
		return c, false
	}
	config, err := httpapi.TLSConfig(server, pool)
	if err != nil {
		return c, false
	}
	c.server, c.config = server, config
	if c.pin, ok = hexFile("client.sha256", 64); !ok || c.pin == c.pluginPin {
		return c, false
	}
	if c.installID, ok = hexFile("install.id", 32); !ok {
		return c, false
	}
	c.secret, ok = privateFile("ipc.key", 32)
	return c, ok && len(c.secret) == 32
}

func run(parent context.Context) int {
	if !validProcess() {
		events.Print("event=invalid_runtime")
		return setupFailed
	}
	syscall.Umask(0077)
	options, err := readLANOptions()
	if err != nil || options.User != os.Getuid()/100000 {
		events.Print("event=invalid_network_configuration")
		return setupFailed
	}
	creds, ok := loadCredentials()
	defer clear(creds.secret)
	if !ok {
		events.Print("event=invalid_credentials")
		return setupFailed
	}
	store, err := ledger.Open("ledger.db")
	if err != nil {
		events.Print("event=ledger_open_failed")
		return 1
	}
	defer func() {
		if store.Close() != nil {
			events.Print("event=ledger_close_failed")
		}
	}()
	files, err := media.Open("media")
	if err != nil {
		events.Print("event=media_open_failed")
		return 1
	}
	service, err := bridge.New(store, files, creds.installID)
	if err != nil {
		events.Print("event=bridge_init_failed")
		return 1
	}
	ownerPin := func() string {
		pin, _ := hexFile("favorites.owner", 64)
		return pin
	}
	deliveryKey := func() string {
		key, _ := hexFile("delivery.key", 64)
		return key
	}
	legacyExternal := func(pin string) bool {
		value, ok := hexFile("delivery.external", 64)
		return ok && pin == value
	}
	var enrollment *pairing.Manager
	proactive := appDelivery{
		path: "delivery.proactive", read: privateFile,
		snapshot: func() string { return enrollment.ActiveLocalLease() },
		active: func(apply func(model.Binding, string) error) error {
			return enrollment.WithActiveLocalBinding(apply)
		},
		eligible: func(binding model.Binding) (string, string) {
			pin, key := ownerPin(), deliveryKey()
			if pin == "" || key == "" {
				return "", ""
			}
			people, err := store.People(model.NativeClient, binding)
			if err == nil {
				for _, person := range people {
					if ledger.FavoriteOwner(binding, person) == pin {
						return pin, key
					}
				}
			}
			return "", ""
		},
		legacy: func() bool { return legacyExternal(ownerPin()) },
	}
	service.ConfigureFavorites(ownerPin)
	store.ConfigureDelivery(func() ledger.DeliveryPolicy {
		pin := ownerPin()
		secret := deliveryKey()
		// Independent, binding-specific opt-ins. A room reply must never
		// enable a proactive delivery or a reply to another sender.
		room, roomOK := hexFile("reply.owner-room", 64)
		return ledger.DeliveryPolicy{
			ActivePair: enrollment.ActiveLocalLease(),
			OwnerPin:   pin, KeyHex: secret, AllowExternal: legacyExternal(pin),
			AllowProactiveExternal: proactive.permits(pin, secret),
			AllowOwnerRoomReplies:  roomOK && pin == room,
		}
	})
	// On a phone already using enrollment, never restore the old Hermes
	// certificate merely because the enrollment state has become unreadable.
	const pairingDir = "pairing"
	_, pairingDirErr := os.Lstat(pairingDir)
	pairingRequested := options.AppID != 0 || !errors.Is(pairingDirErr, os.ErrNotExist)
	if pairingRequested {
		host := options.address()
		if host == "" {
			// The manager can serve local status and revoke without a network.
			// The LAN worker replaces this name before offering a connection.
			host = "not-connected.invalid"
		}
		readyBinding := func(binding model.Binding) bool {
			status := service.Status()
			return status.Binding != nil && *status.Binding == binding && status.Hook == "ready" && status.Service == "ready"
		}
		enrollment, err = pairing.New(pairingDir, host, options.PairPort, store.Current,
			deliveryKey, func(binding model.Binding) (int64, error) {
				if !readyBinding(binding) {
					return 0, model.ErrOffline
				}
				bounds, err := store.Range(model.NativeClient, binding)
				return bounds.Latest, err
			}, func(binding model.Binding) (int64, error) {
				if !readyBinding(binding) {
					return 0, model.ErrOffline
				}
				return store.Acked(model.NativeClient, binding)
			})
		if err != nil {
			events.Print("event=pairing_state_unavailable")
		}
	}
	nativeClient := httpapi.Client{ID: model.NativeClient, Scopes: []string{
		"status.read", "actions.read", "actions.send", "events.read", "media.read", "media.write", "contacts.read", "people.manage", "favorites.read", "favorites.write", "delivery.send",
	}}
	clients := map[string]httpapi.Client{creds.pin: {ID: "mac-lab", Scopes: []string{
		"status.read", "diagnostics.read", "actions.read", "actions.send", "events.read", "media.read", "media.write",
	}}}
	if creds.pluginPin != "" {
		clients[creds.pluginPin] = nativeClient
	}
	legacy, err := httpapi.New(httpapi.Config{
		Backend: service, Clients: clients,
		ClientAllowed: func(client httpapi.Client) bool {
			return client.ID != model.NativeClient || !pairingRequested || (enrollment != nil && !enrollment.Superseded())
		},
		Media: files.Serve, EventMedia: files.WithEvents(service),
	})
	if err != nil {
		events.Print("event=invalid_api_configuration")
		return setupFailed
	}
	var paired http.Handler
	if enrollment != nil {
		paired, err = httpapi.New(httpapi.Config{
			Backend: service, Paired: &httpapi.PairedClient{Client: nativeClient, Certificate: enrollment.Authorized},
			Media: files.Serve, EventMedia: files.WithEvents(service),
		})
		if err != nil {
			events.Print("event=invalid_paired_api_configuration")
			return setupFailed
		}
		paired = enrollment.Handler(paired)
	}
	ipc, err := net.Listen("tcp4", ipcAddress)
	if err != nil {
		events.Print("event=ipc_bind_failed")
		return 1
	}
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	var active endpoint
	var workers sync.WaitGroup
	if enrollment != nil && options.AppID != 0 {
		workers.Add(1)
		go func() {
			defer workers.Done()
			if err := serveApp(ctx, options, enrollment, active.address, proactive); err != nil && ctx.Err() == nil {
				events.Print("event=pairing_app_listener_stopped")
			}
		}()
	}
	stopped := make(chan struct{}, 1)
	workers.Add(3)
	go func() {
		defer workers.Done()
		_ = service.Run(ctx, ipc, creds.server, creds.secret)
		stopped <- struct{}{}
	}()
	go func() {
		defer workers.Done()
		listeners := []lanService{
			{name: "legacy_api", port: options.APIPort, server: func(ctx context.Context, _ string) (*http.Server, error) {
				return newServer(ctx, legacy, creds.config), nil
			}},
			{name: "console", port: options.ConsolePort, server: func(ctx context.Context, address string) (*http.Server, error) {
				// Each interface address has its own Host/Origin checks and a
				// separate browser listener. It cannot authorize /v1 calls.
				panel, err := console.New(service, console.Config{Host: address, DataDir: dataDir,
					NativePaired: creds.pluginPin != "", Version: "0.15.0", Media: files})
				if err != nil {
					return nil, err
				}
				ui := newServer(ctx, panel, browserTLS(creds.server))
				ui.ReadTimeout, ui.WriteTimeout = 15*time.Second, 25*time.Second
				ui.IdleTimeout = 30 * time.Second
				return ui, nil
			}},
		}
		if paired != nil {
			listeners = append(listeners, lanService{name: "pairing", port: options.PairPort, advertise: active.set,
				server: func(ctx context.Context, address string) (*http.Server, error) {
					host, _, err := net.SplitHostPort(address)
					if err != nil {
						return nil, err
					}
					if err := enrollment.SetHost(host); err != nil {
						return nil, err
					}
					return newServer(ctx, paired, enrollment.TLSConfig()), nil
				}})
		}
		runLAN(ctx, options.address, listeners, 6*time.Second)
	}()
	go func() {
		defer workers.Done()
		maintain(ctx, store, files)
	}()
	result := 0
	select {
	case <-parent.Done():
	case <-stopped:
		if parent.Err() == nil {
			events.Print("event=worker_stopped worker=ipc")
			result = 1
		}
	}
	// Cancel BaseContext first so long-lived SSE streams can drain normally.
	cancel()
	_ = ipc.Close()
	workers.Wait()
	events.Print("event=stopped")
	return result
}

func maintain(ctx context.Context, store *ledger.Store, files *media.Store) {
	sweep := time.NewTicker(5 * time.Second)
	prune := time.NewTicker(time.Hour)
	mediaPrune := time.NewTicker(5 * time.Minute)
	defer sweep.Stop()
	defer prune.Stop()
	defer mediaPrune.Stop()
	var sweepFailed, pruneFailed, mediaFailed bool
	for {
		select {
		case <-ctx.Done():
			return
		case <-sweep.C:
			failed := store.Sweep() != nil
			if failed != sweepFailed {
				events.Printf("event=sweep failed=%t", failed)
				sweepFailed = failed
			}
		case <-prune.C:
			failed := store.Prune() != nil
			if failed != pruneFailed {
				events.Printf("event=prune failed=%t", failed)
				pruneFailed = failed
			}
		case <-mediaPrune.C:
			failed := files.Prune() != nil
			if failed != mediaFailed {
				events.Printf("event=media_prune failed=%t", failed)
				mediaFailed = failed
			}
		}
	}
}

func newServer(ctx context.Context, api http.Handler, config *tls.Config) *http.Server {
	// Bound HTTP/2 streams as well as TCP connections. The API independently
	// caps SSE streams so long-lived subscriptions cannot occupy all slots.
	active := make(chan struct{}, 16)
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case active <- struct{}{}:
			defer func() { <-active }()
			api.ServeHTTP(w, r)
		default:
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("X-Error-Code", "rate_limited")
			w.Header().Set("X-Retryable", "true")
			w.Header().Set("Retry-After", "1")
			w.WriteHeader(http.StatusTooManyRequests)
			if r.Method != http.MethodHead {
				_, _ = io.WriteString(w, `{"code":"rate_limited","retryable":true,"retry_after_ms":1000}`)
			}
		}
	})
	return &http.Server{
		Handler: handler, TLSConfig: config,
		BaseContext:       func(net.Listener) context.Context { return ctx },
		ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 2 * time.Minute,
		WriteTimeout: 2 * time.Minute, IdleTimeout: 45 * time.Second,
		MaxHeaderBytes: 16 << 10,
		// net/http may include remote addresses or request details in logs.
		ErrorLog: log.New(io.Discard, "", 0),
	}
}

func browserTLS(cert tls.Certificate) *tls.Config {
	return &tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{cert},
		SessionTicketsDisabled: true}
}

func serveTLS(server *http.Server, listener net.Listener) error {
	limited := &connectionLimit{
		Listener: listener, slots: make(chan struct{}, 24), closed: make(chan struct{}),
	}
	return server.ServeTLS(limited, "", "")
}

type connectionLimit struct {
	net.Listener
	slots  chan struct{}
	closed chan struct{}
	once   sync.Once
}

func (l *connectionLimit) Accept() (net.Conn, error) {
	select {
	case <-l.closed:
		return nil, net.ErrClosed
	case l.slots <- struct{}{}:
	}
	c, err := l.Listener.Accept()
	if err != nil {
		<-l.slots
		return nil, err
	}
	return &limitedConn{Conn: c, release: func() { <-l.slots }}, nil
}

func (l *connectionLimit) Close() error {
	l.once.Do(func() { close(l.closed) })
	return l.Listener.Close()
}

type limitedConn struct {
	net.Conn
	once    sync.Once
	release func()
}

func (c *limitedConn) Close() error {
	defer c.once.Do(c.release)
	return c.Conn.Close()
}
