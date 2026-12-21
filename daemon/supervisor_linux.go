package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"os/exec"
	"runtime"
	"syscall"
	"time"
)

const (
	supervisorLock = defaultAddr + ".supervisor"
	sessionLimit   = 10 * time.Minute
	terminateGrace = 2 * time.Second
)

// An abstract datagram bind is an in-kernel singleton lock. No files are
// created, no data is read and the lock is released on process exit.
func acquireSupervisorLock() (io.Closer, error) {
	return net.ListenUnixgram("unixgram", &net.UnixAddr{Name: supervisorLock, Net: "unixgram"})
}

func childCommand(ctx context.Context, keyPath string, paired bool, out, errOut io.Writer) *exec.Cmd {
	cmd := exec.CommandContext(ctx, "/proc/self/exe", "serve", "--key", keyPath)
	if paired {
		cmd.Args = append(cmd.Args, "--paired")
	}
	cmd.Stdout = out
	cmd.Stderr = errOut
	cmd.Env = []string{}
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGTERM}
	cmd.Cancel = func() error { return cmd.Process.Signal(syscall.SIGTERM) }
	cmd.WaitDelay = terminateGrace
	return cmd
}

func supervise(ctx context.Context, keyPath string, paired bool, out, errOut io.Writer) int {
	lock, err := acquireSupervisorLock()
	if err != nil {
		fmt.Fprintln(errOut, "error=supervisor_lock_unavailable")
		return exitFailure
	}
	defer lock.Close()
	ctx, cancel := context.WithTimeout(ctx, sessionLimit)
	defer cancel()
	fmt.Fprintln(out, "event=supervisor_start")
	delays := []time.Duration{250 * time.Millisecond, 500 * time.Millisecond, time.Second}
	return superviseCycles(ctx, func(ctx context.Context) error {
		// Linux associates the parent-death signal with the spawning thread.
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		return childCommand(ctx, keyPath, paired, out, errOut).Run()
	}, delays, out, errOut)
}

func superviseCycles(ctx context.Context, start func(context.Context) error, delays []time.Duration, out, errOut io.Writer) int {
	for attempt := 0; ctx.Err() == nil; attempt++ {
		err := start(ctx)
		if err == nil || ctx.Err() != nil {
			break
		}
		if attempt >= len(delays) {
			fmt.Fprintln(errOut, "error=supervisor_retry_limit")
			return exitFailure
		}
		fmt.Fprintln(out, "event=supervisor_backoff")
		timer := time.NewTimer(delays[attempt])
		select {
		case <-ctx.Done():
			timer.Stop()
		case <-timer.C:
		}
	}
	if ctx.Err() == context.DeadlineExceeded {
		fmt.Fprintln(out, "event=supervisor_session_limit")
	} else {
		fmt.Fprintln(out, "event=supervisor_stop")
	}
	return 0
}
