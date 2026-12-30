//go:build cgo

// Command screenferry-password-1password resolves one locally selected profile for the viewer.
package main

import (
	"context"
	"encoding/json/v2"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"

	"github.com/1password/onepassword-sdk-go"
	"golang.org/x/sys/unix"
)

const (
	viewerFD    = 3
	maxConfig   = 64 << 10
	maxPassword = 256
)

var (
	profileName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9 _.-]{0,23}$`)
	vaultName   = regexp.MustCompile(`^[A-Za-z0-9 ._-]+$`)
	itemID      = regexp.MustCompile(`^[a-z0-9]{26}$`)
)

// The viewer owns target matching. Only the local file can supply a reference.
func profile(label string) (account, reference string) {
	root, err := os.UserConfigDir()
	if err != nil || !filepath.IsAbs(root) || !profileName.MatchString(label) {
		return "", ""
	}
	path := filepath.Join(root, "screenferry", "1password.json")
	f, err := os.OpenFile(path, os.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK, 0)
	if err != nil {
		return "", ""
	}
	defer f.Close()
	var st unix.Stat_t
	if unix.Fstat(int(f.Fd()), &st) != nil || st.Mode != unix.S_IFREG|0600 || st.Uid != uint32(os.Getuid()) || st.Size > maxConfig {
		return "", ""
	}
	data, err := io.ReadAll(io.LimitReader(f, maxConfig+1))
	var config struct {
		Account  string `json:"account"`
		Profiles map[string]struct {
			Vault string `json:"vault"`
			Item  string `json:"item"`
		} `json:"profiles"`
	}
	// json/v2 rejects duplicate keys and matches field names case-sensitively.
	if err != nil || len(data) > maxConfig || json.Unmarshal(data, &config, json.RejectUnknownMembers(true)) != nil ||
		strings.TrimSpace(config.Account) == "" {
		return "", ""
	}
	p := config.Profiles[label]
	if strings.TrimSpace(p.Vault) == "" || !vaultName.MatchString(p.Vault) || !itemID.MatchString(p.Item) {
		return "", ""
	}
	return config.Account, "op://" + p.Vault + "/" + p.Item + "/password"
}

// Disable ordinary core files and discard native SDK diagnostics before making
// any authorization request. Keep PR_SET_DUMPABLE enabled until desktop IPC
// finishes because 1Password Desktop reads /proc/<pid>/exe to identify the
// caller and aborts with EACCES when dumpable is 0.
func protect() error {
	if err := unix.Setrlimit(unix.RLIMIT_CORE, &unix.Rlimit{}); err != nil {
		return err
	}
	null, err := unix.Open(os.DevNull, unix.O_WRONLY|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	if null > 2 {
		defer unix.Close(null)
	}
	for _, fd := range []int{1, 2} {
		if fd != null {
			if err := unix.Dup3(null, fd, 0); err != nil {
				return err
			}
		}
	}
	return nil
}

// Disable crash-handler dumps once a resolved secret enters process memory.
func hardenSecret() error {
	return unix.Prctl(unix.PR_SET_DUMPABLE, 0, 0, 0, 0)
}

// Native desktop IPC can block in an approval prompt without honoring context
// cancellation. The viewer owns this one-shot process's lifetime via its socket.
func exitOnDisconnect() {
	fds := []unix.PollFd{{Fd: viewerFD, Events: unix.POLLRDHUP}}
	for {
		if _, err := unix.Poll(fds, -1); err != unix.EINTR {
			os.Exit(1)
		}
	}
}

// Never send SDK error text: it can include account or item details.
var lookupFailed = errors.New("password lookup failed")

func desktopPassword(account, reference string) (string, error) {
	if err := protect(); err != nil {
		return "", err
	}
	go exitOnDisconnect()
	ctx := context.Background()
	client, err := onepassword.NewClient(ctx,
		onepassword.WithDesktopAppIntegration(account),
		onepassword.WithIntegrationInfo("Screenferry", "v1.0.0"))
	if err != nil {
		return "", err
	}
	password, err := client.Secrets().Resolve(ctx, reference)
	runtime.KeepAlive(client) // The SDK finalizer releases the desktop client.
	if err != nil {
		return "", lookupFailed
	}
	if err := hardenSecret(); err != nil {
		return "", lookupFailed
	}
	return password, nil
}

type resolver func(account, reference string) (string, error)

func request(args []string, resolve resolver) (byte, string) {
	if len(args) != 1 {
		return 'C', ""
	}
	account, reference := profile(args[0])
	if reference == "" {
		return 'C', ""
	}
	password, err := resolve(account, reference)
	if err == lookupFailed {
		return 'L', ""
	}
	if err != nil {
		return 'A', ""
	}
	if len(password) == 0 || len(password) > maxPassword {
		return 'U', ""
	}
	for i := range len(password) {
		if password[i] < ' ' || password[i] > '~' {
			return 'U', ""
		}
	}
	return 'P', password
}

func serve(fd int, args []string, resolve resolver) bool {
	defer unix.Close(fd)
	unix.CloseOnExec(fd)
	kind, err := unix.GetsockoptInt(fd, unix.SOL_SOCKET, unix.SO_TYPE)
	if err != nil || kind != unix.SOCK_SEQPACKET {
		return false
	}
	peer, err := unix.Getpeername(fd)
	if _, ok := peer.(*unix.SockaddrUnix); err != nil || !ok {
		return false
	}
	cred, err := unix.GetsockoptUcred(fd, unix.SOL_SOCKET, unix.SO_PEERCRED)
	if err != nil || cred.Uid != uint32(os.Getuid()) {
		return false
	}
	// getpeername can still succeed after the viewer has closed its end.
	if n, err := unix.Poll([]unix.PollFd{{Fd: int32(fd), Events: unix.POLLRDHUP}}, 0); err != nil || n != 0 {
		return false
	}
	var packet [1 + maxPassword]byte
	status, password := request(args, resolve)
	packet[0] = status
	n := 1 + copy(packet[1:], password)
	err = unix.Sendmsg(fd, packet[:n], nil, nil, unix.MSG_NOSIGNAL|unix.MSG_DONTWAIT)
	clear(packet[:n])
	return err == nil
}

func main() {
	if !serve(viewerFD, os.Args[1:], desktopPassword) {
		os.Exit(1)
	}
}
