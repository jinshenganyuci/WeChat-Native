package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"os"
	"sort"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

type lanOptions struct {
	Host                           string
	APIPort, ConsolePort, PairPort int
	User, AppUser, AppID           int
}

const networkConfig = "network.json"

var errNetworkConfig = errors.New("invalid network configuration")

func defaultLANOptions() lanOptions {
	return lanOptions{APIPort: 38443, ConsolePort: 38444, PairPort: 38445, User: 999, AppUser: 999}
}

func validAppID(id int) bool { return id >= 10000 && id < 20000 }

func (o lanOptions) appUID() (int, bool) {
	if (o.User != 0 && o.User != 999) || (o.AppUser != 0 && o.AppUser != o.User) || !validAppID(o.AppID) {
		return 0, false
	}
	return o.AppUser*100000 + o.AppID, true
}

// network.json is optional. An invalid file must not silently revert to defaults.
func readLANOptions() (lanOptions, error) {
	data, ok := privateFile(networkConfig, 4096)
	if !ok {
		if _, err := os.Lstat(networkConfig); errors.Is(err, os.ErrNotExist) {
			return defaultLANOptions(), nil
		}
		return lanOptions{}, errNetworkConfig
	}
	return decodeLANOptions(data)
}

func decodeLANOptions(data []byte) (lanOptions, error) {
	opts := defaultLANOptions()
	dec := json.NewDecoder(bytes.NewReader(data))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return lanOptions{}, errNetworkConfig
	}
	seen := make(map[string]bool, 7)
	for dec.More() {
		tok, err := dec.Token()
		key, ok := tok.(string)
		if err != nil || !ok || seen[key] {
			return lanOptions{}, errNetworkConfig
		}
		seen[key] = true
		var dst any
		switch key {
		case "host":
			dst = &opts.Host
		case "api_port":
			dst = &opts.APIPort
		case "console_port":
			dst = &opts.ConsolePort
		case "pair_port":
			dst = &opts.PairPort
		case "user":
			dst = &opts.User
		case "app_user":
			dst = &opts.AppUser
		case "app_id":
			dst = &opts.AppID
		default:
			return lanOptions{}, errNetworkConfig
		}
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil || bytes.Equal(bytes.TrimSpace(raw), []byte("null")) || json.Unmarshal(raw, dst) != nil {
			return lanOptions{}, errNetworkConfig
		}
	}
	if tok, err := dec.Token(); err != nil || tok != json.Delim('}') || dec.Decode(new(any)) != io.EOF {
		return lanOptions{}, errNetworkConfig
	}
	if !seen["app_user"] {
		opts.AppUser = opts.User
	}
	if (opts.Host != "" && !privateIPv4(opts.Host)) || (opts.User != 0 && opts.User != 999) {
		return lanOptions{}, errNetworkConfig
	}
	if seen["app_user"] || opts.AppID != 0 {
		if _, ok := opts.appUID(); !ok {
			return lanOptions{}, errNetworkConfig
		}
	}
	ports := []int{opts.APIPort, opts.ConsolePort, opts.PairPort}
	for i, port := range ports {
		if port < 1024 || port > 65535 {
			return lanOptions{}, errNetworkConfig
		}
		for _, prior := range ports[:i] {
			if prior == port {
				return lanOptions{}, errNetworkConfig
			}
		}
	}
	return opts, nil
}

func privateIPv4(s string) bool {
	a, err := netip.ParseAddr(s)
	return err == nil && a.Is4() && a.IsPrivate()
}

func (o lanOptions) address() string {
	if o.Host != "" {
		return o.Host
	}
	return discoverLANIPv4()
}

func validLANInterface(name string) bool {
	const maxInterfaceName = 15 // Linux IFNAMSIZ includes the terminator.
	if len(name) > maxInterfaceName {
		return false
	}
	parts := ""
	if strings.HasPrefix(name, "wlan") {
		parts = name[len("wlan"):]
	} else if strings.HasPrefix(name, "eth") {
		parts = name[len("eth"):]
	}
	if parts == "" {
		return false
	}
	for _, b := range parts {
		if b < '0' || b > '9' {
			return false
		}
	}
	return true
}

// A regular netlink query may be blocked on Android for the daemon's UID.
// For each candidate we also try the direct Linux interface ioctl and then a
// UDP source-address probe scoped to that exact interface. Never probe an
// unbound default route: it may be cellular, a VPN or USB tethering.
func discoverLANIPv4() string {
	devices, _ := net.Interfaces()
	var names []string
	known := map[string]net.Interface{}
	for _, dev := range devices {
		if validLANInterface(dev.Name) {
			known[dev.Name] = dev
			names = append(names, dev.Name)
		}
	}
	if sys, err := os.ReadDir("/sys/class/net"); err == nil {
		for _, f := range sys {
			if validLANInterface(f.Name()) {
				names = append(names, f.Name())
			}
		}
	}
	// Even sysfs enumeration can be unavailable. These are interface names
	// only. All probes still have to prove that the interface exists and is up.
	names = append(names, "wlan0", "wlan1", "eth0", "eth1")
	for _, name := range orderedLANInterfaces(names) {
		if dev, ok := known[name]; ok {
			if dev.Flags&net.FlagUp == 0 || dev.Flags&net.FlagLoopback != 0 {
				continue
			}
			addrs, _ := dev.Addrs()
			if addr := firstPrivateAddress(addrs); addr != "" {
				return addr
			}
		}
		if addr := interfaceIPv4(name); addr != "" {
			return addr
		}
		if addr := routeIPv4(name); addr != "" {
			return addr
		}
	}
	return ""
}

func orderedLANInterfaces(names []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, name := range names {
		if validLANInterface(name) && !seen[name] {
			out = append(out, name)
			seen[name] = true
		}
	}
	sort.Slice(out, func(i, j int) bool {
		a, b := out[i], out[j]
		wifiA, wifiB := strings.HasPrefix(a, "wlan"), strings.HasPrefix(b, "wlan")
		if wifiA != wifiB {
			return wifiA
		}
		if len(a) != len(b) {
			return len(a) < len(b)
		}
		return a < b
	})
	return out
}

func firstPrivateAddress(addrs []net.Addr) string {
	var best netip.Addr
	for _, a := range addrs {
		candidate, err := netip.ParsePrefix(a.String())
		ip := candidate.Addr()
		if err == nil && ip.Is4() && ip.IsPrivate() && (!best.IsValid() || ip.Less(best)) {
			best = ip
		}
	}
	if !best.IsValid() {
		return ""
	}
	return best.String()
}

// The Linux ifreq union is 40 bytes on 64-bit and 32 bytes on 32-bit.
// Both place the name first, then 16 bytes of sockaddr or two flag bytes.
func interfaceIPv4(name string) string {
	if !validLANInterface(name) {
		return ""
	}
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return ""
	}
	defer syscall.Close(fd)
	var ifr [40]byte
	copy(ifr[:16], name)
	_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), syscall.SIOCGIFFLAGS, uintptr(unsafe.Pointer(&ifr[0])))
	if flags := binary.NativeEndian.Uint16(ifr[16:18]); errno != 0 || flags&syscall.IFF_UP == 0 || flags&syscall.IFF_LOOPBACK != 0 {
		return ""
	}
	_, _, errno = syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), syscall.SIOCGIFADDR, uintptr(unsafe.Pointer(&ifr[0])))
	if errno != 0 || binary.NativeEndian.Uint16(ifr[16:18]) != syscall.AF_INET {
		return ""
	}
	ip := netip.AddrFrom4([4]byte(ifr[20:24]))
	if !ip.IsPrivate() {
		return ""
	}
	return ip.String()
}

func routeIPv4(name string) string {
	if !validLANInterface(name) {
		return ""
	}
	dialer := net.Dialer{Timeout: 200 * time.Millisecond, Control: func(_, _ string, c syscall.RawConn) error {
		var bindErr error
		if err := c.Control(func(fd uintptr) {
			bindErr = syscall.SetsockoptString(int(fd), syscall.SOL_SOCKET, syscall.SO_BINDTODEVICE, name)
		}); err != nil {
			return err
		}
		return bindErr
	}}
	// No DNS lookup or packet transmission is needed for a UDP connect.
	// Use only numeric RFC1918 destinations and never write to the socket.
	for _, target := range []string{"192.168.0.1", "10.0.0.1", "172.16.0.1"} {
		c, err := dialer.Dial("udp4", net.JoinHostPort(target, "9"))
		if err != nil {
			continue
		}
		local, ok := c.LocalAddr().(*net.UDPAddr)
		_ = c.Close()
		if ok && privateIPv4(local.IP.String()) {
			return local.IP.String()
		}
	}
	return ""
}
