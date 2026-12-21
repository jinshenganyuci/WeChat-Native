package main

import (
	"net"
	"reflect"
	"testing"
)

func TestLANOptionsDefaults(t *testing.T) {
	tests := map[string]lanOptions{
		`{}`:               {APIPort: 38443, ConsolePort: 38444, PairPort: 38445, User: 999, AppUser: 999},
		`{"app_id":10048}`: {APIPort: 38443, ConsolePort: 38444, PairPort: 38445, User: 999, AppUser: 999, AppID: 10048},
		`{"host":"172.16.8.50","api_port":8443,"console_port":9443,"pair_port":8445,"user":0,"app_id":10042}`: {Host: "172.16.8.50", APIPort: 8443, ConsolePort: 9443, PairPort: 8445, User: 0, AppID: 10042},
	}
	for source, want := range tests {
		got, err := decodeLANOptions([]byte(source))
		if err != nil || got != want {
			t.Errorf("decode %s = %+v, %v; want %+v", source, got, err, want)
		}
	}
	if got := (lanOptions{Host: "10.23.45.67"}).address(); got != "10.23.45.67" {
		t.Fatalf("explicit address changed to %q", got)
	}
}

func TestLANAppUserSelectsExactlyOneUID(t *testing.T) {
	for source, want := range map[string]int{
		`{"app_id":10048}`:                           99910048,
		`{"app_id":10048,"app_user":0}`:              10048,
		`{"app_user":999,"user":999,"app_id":10048}`: 99910048,
		`{"app_user":0,"user":999,"app_id":10048}`:   10048,
		`{"user":0,"app_id":10048}`:                  10048,
		`{"user":0,"app_user":0,"app_id":10048}`:     10048,
	} {
		opts, err := decodeLANOptions([]byte(source))
		if got, ok := opts.appUID(); err != nil || !ok || got != want {
			t.Errorf("decode %s = %d, %t, %v; want UID %d", source, got, ok, err, want)
		}
	}
	if uid, ok := defaultLANOptions().appUID(); ok || uid != 0 {
		t.Fatal("app access enabled with default config")
	}
}

func TestLANOptionsRejectUnsafeConfig(t *testing.T) {
	for _, source := range []string{
		`null`, `[]`, `{"host":"0.0.0.0"}`, `{"host":"100.64.0.1"}`, `{"host":"8.8.8.8"}`, `{"host":"127.0.0.1"}`, `{"host":"fd42::42"}`, `{"host":"::ffff:192.168.42.2"}`, `{"host":"192.168.42.2:443"}`, `{"host":"192.168.42.2 "}`, `{"host":null}`, `{"app_id":-1}`, `{"app_id":99910048}`, `{"app_id":9999}`, `{"app_id":20000}`, `{"user":10}`, `{"user":null}`, `{"pair_port":99999}`, `{"api_port":0}`, `{"api_port":80}`, `{"pair_port":38444}`, `{"pair_port":1.2}`, `{"pair_port":"38445"}`, `{"app_id":10048,"app_id":10049}`, `{"APP_ID":10048}`, `{"pairing_key":"x"}`, `{} {}`,
		`{"app_user":0}`, `{"app_user":999,"app_id":0}`, `{"app_user":0,"app_id":1000000}`,
		`{"app_user":null,"app_id":10048}`, `{"app_user":"0","app_id":10048}`, `{"app_user":10,"app_id":10048}`,
		`{"app_user":-1,"app_id":10048}`, `{"app_user":999,"user":0,"app_id":10048}`, `{"app_user":0,"app_user":999,"app_id":10048}`,
	} {
		if got, err := decodeLANOptions([]byte(source)); err != errNetworkConfig || got != (lanOptions{}) {
			t.Errorf("accepted %s as %+v with error %v", source, got, err)
		}
	}
}

func TestLANInterfaceFilterAndOrder(t *testing.T) {
	input := []string{"wlan1", "eth0", "vpn0", "rmnet_data0", "wlan0", "wlan1", "eth10", "eth2", "lo", "rndis0", "eth", "wlan-p2p", "wlan000000000001"}
	want := []string{"wlan0", "wlan1", "eth0", "eth2", "eth10"}
	if got := orderedLANInterfaces(input); !reflect.DeepEqual(got, want) {
		t.Fatalf("interfaces = %v; want %v", got, want)
	}
	for _, invalid := range []string{"lo", "rmnet_data0", "tun0", "rndis0"} {
		if interfaceIPv4(invalid) != "" || routeIPv4(invalid) != "" {
			t.Fatalf("fallback unexpectedly considered %s", invalid)
		}
	}
}

func TestFirstPrivateIPv4(t *testing.T) {
	address := func(ip string, bits int, width int) net.Addr {
		return &net.IPNet{IP: net.ParseIP(ip), Mask: net.CIDRMask(bits, width)}
	}
	public := []net.Addr{
		address("8.8.8.8", 24, 32), address("100.64.0.4", 24, 32),
		address("169.254.2.3", 24, 32), address("127.0.0.1", 8, 32),
		address("::1", 64, 128), address("fd42::1", 64, 128),
	}
	if got := firstPrivateAddress(public); got != "" {
		t.Fatalf("accepted non-LAN address %s", got)
	}
	private := append(public, address("192.168.4.42", 24, 32), address("192.168.4.8", 24, 32))
	if got := firstPrivateAddress(private); got != "192.168.4.8" {
		t.Fatalf("deterministic address = %s; want 192.168.4.8", got)
	}
}
