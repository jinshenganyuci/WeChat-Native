package pairing

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"time"
)

const (
	leafLifetime = 90 * 24 * time.Hour
	renewBefore  = 14 * 24 * time.Hour
	rootLifetime = 10 * 365 * 24 * time.Hour
	clockSkew    = 5 * time.Minute
)

type authority struct {
	cert        *x509.Certificate
	key         *ecdsa.PrivateKey
	pem, keyPEM string
}

func randomBytes(size int) ([]byte, error) {
	buf := make([]byte, size)
	_, err := rand.Read(buf)
	return buf, err
}

func serialNumber() (*big.Int, error) {
	for {
		n, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
		if err != nil || n.Sign() > 0 {
			return n, err
		}
	}
}

func makeAuthority(now time.Time) (*authority, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	number, err := serialNumber()
	if err != nil {
		return nil, err
	}
	template := &x509.Certificate{
		SerialNumber: number, Subject: pkix.Name{CommonName: "WeChat Native Pairing CA"},
		NotBefore: now.Add(-clockSkew), NotAfter: now.Add(rootLifetime),
		BasicConstraintsValid: true, IsCA: true, MaxPathLen: 0, MaxPathLenZero: true,
		KeyUsage: x509.KeyUsageCertSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		return nil, err
	}
	certPEM := encodePEM("CERTIFICATE", der)
	keyPEM, err := encodeKey(key)
	if err != nil {
		return nil, err
	}
	return loadAuthority(certPEM, keyPEM, now)
}

func parsePEM(value, kind string) []byte {
	data := bytes.TrimSpace([]byte(value))
	if !bytes.HasPrefix(data, []byte("-----BEGIN "+kind+"-----\n")) &&
		!bytes.HasPrefix(data, []byte("-----BEGIN "+kind+"-----\r\n")) {
		return nil
	}
	block, rest := pem.Decode(data)
	if block == nil || block.Type != kind || len(block.Headers) != 0 || len(bytes.TrimSpace(rest)) != 0 {
		return nil
	}
	return block.Bytes
}

func encodePEM(kind string, data []byte) string {
	return string(pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: data}))
}

func encodeKey(key *ecdsa.PrivateKey) (string, error) {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return "", err
	}
	return encodePEM("PRIVATE KEY", der), nil
}

func loadAuthority(certPEM, keyPEM string, now time.Time) (*authority, error) {
	cert, err := x509.ParseCertificate(parsePEM(certPEM, "CERTIFICATE"))
	if err != nil || !cert.IsCA || !cert.BasicConstraintsValid || !cert.MaxPathLenZero ||
		cert.KeyUsage != x509.KeyUsageCertSign || len(cert.ExtKeyUsage) != 0 ||
		!bytes.Equal(cert.RawSubject, cert.RawIssuer) || cert.CheckSignatureFrom(cert) != nil ||
		now.Before(cert.NotBefore) || !now.Before(cert.NotAfter) {
		return nil, errState
	}
	v, err := x509.ParsePKCS8PrivateKey(parsePEM(keyPEM, "PRIVATE KEY"))
	key, ok := v.(*ecdsa.PrivateKey)
	if err != nil || !ok || key.Curve != elliptic.P256() || !key.PublicKey.Equal(cert.PublicKey) {
		return nil, errState
	}
	return &authority{cert: cert, key: key, pem: certPEM, keyPEM: keyPEM}, nil
}

func (a *authority) leafTemplate(now time.Time, cn string, usage x509.ExtKeyUsage) (*x509.Certificate, error) {
	number, err := serialNumber()
	if err != nil {
		return nil, err
	}
	end := now.Add(leafLifetime)
	if end.After(a.cert.NotAfter) {
		end = a.cert.NotAfter
	}
	if end.Sub(now) <= renewBefore {
		return nil, errState
	}
	begin := now.Add(-clockSkew)
	if begin.Before(a.cert.NotBefore) {
		begin = a.cert.NotBefore
	}
	return &x509.Certificate{
		SerialNumber: number, Subject: pkix.Name{CommonName: cn},
		NotBefore: begin, NotAfter: end, BasicConstraintsValid: true,
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{usage},
	}, nil
}

func (a *authority) makeServer(host string, now time.Time) (cert *tls.Certificate, certPEM, keyPEM string, err error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, "", "", err
	}
	tpl, err := a.leafTemplate(now, "WeChat Native Phone", x509.ExtKeyUsageServerAuth)
	if err != nil {
		return nil, "", "", err
	}
	if ip := net.ParseIP(host); ip != nil {
		tpl.IPAddresses = []net.IP{ip}
	} else {
		tpl.DNSNames = []string{host}
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, a.cert, &key.PublicKey, a.key)
	if err != nil {
		return nil, "", "", err
	}
	certPEM = encodePEM("CERTIFICATE", der)
	keyPEM, err = encodeKey(key)
	if err != nil {
		return nil, "", "", err
	}
	cert, err = loadServer(certPEM, keyPEM, a.cert, host)
	return cert, certPEM, keyPEM, err
}

func loadServer(certPEM, keyPEM string, ca *x509.Certificate, host string) (*tls.Certificate, error) {
	cert, err := tls.X509KeyPair([]byte(certPEM), []byte(keyPEM))
	if err != nil || len(cert.Certificate) != 1 {
		return nil, errState
	}
	leaf, err := x509.ParseCertificate(cert.Certificate[0])
	if err != nil || leaf.IsCA || len(leaf.ExtKeyUsage) != 1 || leaf.ExtKeyUsage[0] != x509.ExtKeyUsageServerAuth ||
		leaf.VerifyHostname(host) != nil || leaf.CheckSignatureFrom(ca) != nil {
		return nil, errState
	}
	key, ok := cert.PrivateKey.(*ecdsa.PrivateKey)
	if !ok || key.Curve != elliptic.P256() {
		return nil, errState
	}
	cert.Leaf = leaf
	return &cert, nil
}

func (a *authority) makeClient(key *ecdsa.PublicKey, id string, now time.Time) (string, error) {
	tpl, err := a.leafTemplate(now, id, x509.ExtKeyUsageClientAuth)
	if err != nil {
		return "", err
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, a.cert, key, a.key)
	if err != nil {
		return "", err
	}
	return encodePEM("CERTIFICATE", der), nil
}

func parseCSR(raw string) (*ecdsa.PublicKey, error) {
	if len(raw) > 2048 {
		return nil, errInvalid
	}
	csr, err := x509.ParseCertificateRequest(parsePEM(raw, "CERTIFICATE REQUEST"))
	if err != nil || csr.CheckSignature() != nil {
		return nil, errInvalid
	}
	key, ok := csr.PublicKey.(*ecdsa.PublicKey)
	if !ok || key.Curve != elliptic.P256() {
		return nil, errInvalid
	}
	return key, nil
}
