package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestSupervisorCommandCannotSelectExternalPrograms(t *testing.T) {
	const keyPath = "/tmp/key with spaces; /bin/sh"
	cmd := childCommand(context.Background(), keyPath, false, io.Discard, io.Discard)
	want := []string{"/proc/self/exe", "serve", "--key", keyPath}
	if cmd.Path != want[0] || !reflect.DeepEqual(cmd.Args, want) || cmd.Env == nil || len(cmd.Env) != 0 {
		t.Fatal("unexpected executable, arguments or inherited environment")
	}
	if cmd.SysProcAttr.Pdeathsig != syscall.SIGTERM || cmd.Cancel == nil || cmd.WaitDelay != 2*time.Second {
		t.Fatal("missing bounded signal handling")
	}
	paired := childCommand(context.Background(), keyPath, true, io.Discard, io.Discard)
	if !reflect.DeepEqual(paired.Args, append(want, "--paired")) {
		t.Fatal("paired mode not propagated")
	}
	for _, args := range [][]string{
		{"supervisor", "--key", keyPath, "--paired", "--addr", pairedAddr},
		{"serve", "--key", keyPath, "--paired", "--addr", defaultAddr},
		{"serve", "--key", keyPath, "--addr", tcpControlAddr, "--paired"},
		{"serve", "--key", keyPath, "--addr", pairedAddr},
		{"probe", "--key", keyPath, "--paired"},
		{"supervisor", "--key", keyPath, "--addr", tcpControlAddr},
		{"supervisor", "--key", keyPath, "--addr", defaultAddr},
		{"supervisor", "--key", keyPath, "--exec", "/bin/sh"},
		{"supervisor", "--key", keyPath, "/bin/sh"},
		{"supervisor"},
	} {
		if code := run(context.Background(), args, io.Discard, io.Discard); code != exitUsage {
			t.Fatalf("unexpected exit code %d for invalid supervisor command", code)
		}
	}
}

func TestSupervisorExclusiveLock(t *testing.T) {
	lock, err := acquireSupervisorLock()
	if err != nil {
		t.Fatal(err)
	}
	if other, err := acquireSupervisorLock(); err == nil {
		_ = other.Close()
		_ = lock.Close()
		t.Fatal("concurrent supervisor lock succeeded")
	}
	if err := lock.Close(); err != nil {
		t.Fatal(err)
	}
	again, err := acquireSupervisorLock()
	if err != nil {
		t.Fatal(err)
	}
	_ = again.Close()
}

func TestSupervisorRetryBudget(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		failures, attempts, code int
	}{
		{"normal exit", 0, 1, 0},
		{"successful retry", 2, 3, 0},
		{"permanent failure", 50, 4, exitFailure},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var log bytes.Buffer
			attempts := 0
			code := superviseCycles(context.Background(), func(ctx context.Context) error {
				attempts++
				if attempts <= tc.failures {
					return errors.New("sensitive error")
				}
				return nil
			}, []time.Duration{0, 0, 0}, &log, &log)
			if attempts != tc.attempts || code != tc.code {
				t.Fatalf("attempts %d, exit %d", attempts, code)
			}
			if strings.Count(log.String(), "event=supervisor_backoff") != attempts-1 || strings.Contains(log.String(), "sensitive") {
				t.Fatal("incorrect or unsafe event log")
			}
		})
	}
}

func TestSupervisorCancellationAndDeadline(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	attempts := 0
	code := superviseCycles(ctx, func(childCtx context.Context) error {
		attempts++
		cancel()
		return childCtx.Err()
	}, []time.Duration{time.Minute}, io.Discard, io.Discard)
	if code != 0 || attempts != 1 {
		t.Fatal("cancelled child restarted")
	}
	ctx, stop := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer stop()
	var log bytes.Buffer
	attempts = 0
	code = superviseCycles(ctx, func(ctx context.Context) error {
		attempts++
		return errors.New("child failed")
	}, []time.Duration{testLimit}, &log, &log)
	if code != 0 || attempts != 1 || !strings.Contains(log.String(), "event=supervisor_session_limit") {
		t.Fatal("deadline during backoff ignored")
	}
}
