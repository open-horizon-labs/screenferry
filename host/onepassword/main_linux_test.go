//go:build cgo

package main

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

const fixture = `{
	"account":"Test Account",
	"profiles":{
		"Other":{"vault":"Other","item":"aaaaaaaaaaaaaaaaaaaaaaaaaa"},
		"Test 2":{"vault":"Test Vault","item":"abcdefghijklmnopqrstuvwxyz"}
	}
}`

func configFile(t *testing.T, data string) string {
	t.Helper()
	root := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", root)
	dir := filepath.Join(root, "screenferry")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "1password.json")
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func expectPacket(t *testing.T, args []string, resolve resolver, want string) {
	t.Helper()
	pair, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_SEQPACKET|unix.SOCK_NONBLOCK, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer unix.Close(pair[0])
	if !serve(pair[1], args, resolve) {
		t.Fatal("packet not delivered")
	}
	var buf [258]byte
	n, err := unix.Read(pair[0], buf[:])
	if err != nil || string(buf[:n]) != want {
		t.Fatal("wrong response packet")
	}
	if n, err := unix.Read(pair[0], buf[:]); err != nil || n != 0 {
		t.Fatal("expected EOF after one packet")
	}
}

func TestSelectedPassword(t *testing.T) {
	configFile(t, fixture)
	for _, tc := range []struct {
		name, value, packet string
		err                 error
	}{
		{"one", "!", "P!", nil},
		{"spaces", " a~ ", "P a~ ", nil},
		{"limit", strings.Repeat("x", 256), "P" + strings.Repeat("x", 256), nil},
		{"oversized", strings.Repeat("x", 257), "U", nil},
		{"empty", "", "U", nil},
		{"control", "x\n", "U", nil},
		{"delete", "x\x7f", "U", nil},
		{"unicode", "xé", "U", nil},
		{"denied", "discard", "A", errors.New("not authorized")},
		{"lookup", "discard", "L", lookupFailed},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			expectPacket(t, []string{"Test 2"}, func(account, ref string) (string, error) {
				calls++
				if account != "Test Account" || ref != "op://Test Vault/abcdefghijklmnopqrstuvwxyz/password" {
					t.Fatal("wrong account or reference")
				}
				return tc.value, tc.err
			}, tc.packet)
			if calls != 1 {
				t.Fatal("expected one lookup")
			}
		})
	}
}

func forbidden(string, string) (string, error) {
	panic("authorization attempted")
}

func TestRefuseConfigurationBeforeAuthorization(t *testing.T) {
	args := []string{"Test 2"}
	path := configFile(t, fixture)
	for _, invalid := range [][]string{nil, {"Test 2", "Other"}, {"test 2"}, {"Unknown"}} {
		expectPacket(t, invalid, forbidden, "C")
	}
	if err := os.Chmod(path, 0640); err != nil {
		t.Fatal(err)
	}
	expectPacket(t, args, forbidden, "C")
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(path, path+".original"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(path+".original", path); err != nil {
		t.Fatal(err)
	}
	expectPacket(t, args, forbidden, "C")
	for _, replacement := range [][2]string{
		{"Test Account", " "}, {"Test Vault", "bad/path"}, {"Test Vault", "bad?query"},
		{"abcdefghijklmnopqrstuvwxyz", "name"}, {"Other\":", "Test 2\":"},
		{`"account":`, `"account":"ignored","account":`},
	} {
		configFile(t, strings.Replace(fixture, replacement[0], replacement[1], 1))
		expectPacket(t, args, forbidden, "C")
	}
	configFile(t, fixture+strings.Repeat(" ", 64<<10))
	expectPacket(t, args, forbidden, "C")
	for _, label := range []string{"-unsafe", "bad/path", strings.Repeat("a", 25)} {
		configFile(t, strings.Replace(fixture, "Test 2", label, 1))
		expectPacket(t, []string{label}, forbidden, "C")
	}
}

func TestRefuseInvalidChannelBeforeAuthorization(t *testing.T) {
	configFile(t, fixture)
	for _, kind := range []int{unix.SOCK_STREAM, unix.SOCK_DGRAM, unix.SOCK_SEQPACKET} {
		pair, err := unix.Socketpair(unix.AF_UNIX, kind, 0)
		if err != nil {
			t.Fatal(err)
		}
		if kind == unix.SOCK_SEQPACKET {
			unix.Close(pair[0])
		} else {
			defer unix.Close(pair[0])
		}
		if serve(pair[1], []string{"Test 2"}, forbidden) {
			t.Fatal("accepted an invalid channel")
		}
	}
}

func TestViewerDisconnect(t *testing.T) {
	if os.Getenv("TEST_WATCH_CHILD") == "1" {
		go exitOnDisconnect()
		if _, err := unix.Write(viewerFD, []byte("ready")); err != nil {
			os.Exit(2)
		}
		time.Sleep(time.Minute) // Stand in for a blocked approval.
		return
	}
	pair, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_SEQPACKET|unix.SOCK_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	viewer := os.NewFile(uintptr(pair[0]), "viewer")
	helper := os.NewFile(uintptr(pair[1]), "helper")
	defer viewer.Close()
	defer helper.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestViewerDisconnect$")
	cmd.Env = []string{"TEST_WATCH_CHILD=1"}
	cmd.ExtraFiles = []*os.File{helper}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	helper.Close()
	var buf [5]byte
	n, err := viewer.Read(buf[:])
	viewer.Close()
	waitErr := cmd.Wait()
	if err != nil || string(buf[:n]) != "ready" || ctx.Err() != nil || waitErr == nil || cmd.ProcessState.ExitCode() != 1 {
		t.Fatal("viewer disconnect did not interrupt the helper")
	}
}

func TestProtect(t *testing.T) {
	if os.Getenv("TEST_PROTECT_CHILD") == "1" {
		var limit unix.Rlimit
		if protect() != nil || unix.Getrlimit(unix.RLIMIT_CORE, &limit) != nil || limit.Max != 0 {
			os.Exit(2)
		}
		if dumpable, err := unix.PrctlRetInt(unix.PR_GET_DUMPABLE, 0, 0, 0, 0); err != nil || dumpable == 0 {
			os.Exit(3)
		}
		if hardenSecret() != nil {
			os.Exit(4)
		}
		if dumpable, err := unix.PrctlRetInt(unix.PR_GET_DUMPABLE, 0, 0, 0, 0); err != nil || dumpable != 0 {
			os.Exit(5)
		}
		os.Stdout.WriteString("stdout probe")
		os.Stderr.WriteString("stderr probe")
		return
	}
	cmd := exec.Command(os.Args[0], "-test.run=^TestProtect$")
	cmd.Env = []string{"TEST_PROTECT_CHILD=1"}
	if out, err := cmd.CombinedOutput(); err != nil || len(out) != 0 {
		t.Fatalf("isolation failed: %v, %d output bytes", err, len(out))
	}
}
