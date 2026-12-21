// Manual, foreground M2 supervisor. No boot entry, control socket or shell.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <limits.h>
#include <linux/capability.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define HOME_DIR "/data/local/hermes-m2"
#define TEST_UID 99909041
#define INET_GID 3003
enum { SETUP_FAILED = 125, STABLE_SECONDS = 120, MAX_FAILURES = 8 };

static sigset_t stop_set, wait_set;

static int close_extras(void) {
    DIR *dir = opendir("/proc/self/fd");
    if (!dir) return -1;
    int keep = dirfd(dir);
    int result = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(dir);
        if (!entry) {
            if (errno) result = -1;
            break;
        }
        char *end;
        long fd = strtol(entry->d_name, &end, 10);
        if (*end || fd < 3 || fd > INT_MAX || fd == keep) continue;
        if (close((int)fd) != 0) result = -1;
    }
    if (closedir(dir) != 0) result = -1;
    return result;
}

static bool matches(const struct stat *s, uid_t id, mode_t mode) {
    return s->st_uid == id && s->st_gid == id &&
           (s->st_mode & (S_IFMT | 07777)) == mode;
}

// Keep the same locked inode through every restart. A stale PID is never used.
static int take_lock(int base) {
    int fd = openat(base, "supervisor.pid", O_CREAT | O_RDWR | O_CLOEXEC |
                    O_NOFOLLOW | O_NONBLOCK, 0600);
    struct stat s;
    if (fd < 0 || fstat(fd, &s) || !S_ISREG(s.st_mode) || s.st_nlink != 1 ||
        s.st_uid || s.st_gid || (s.st_mode & 0022) || flock(fd, LOCK_EX | LOCK_NB) ||
        fchmod(fd, 0644) || ftruncate(fd, 0) || dprintf(fd, "%ld\n", (long)getpid()) <= 0) {
        if (fd >= 0) close(fd);
        return -1;
    }
    return fd;
}

static bool valid_tree(int base, int data) {
    struct stat s;
    return !fstat(base, &s) && matches(&s, 0, S_IFDIR | 0711) &&
           !fstat(data, &s) && matches(&s, TEST_UID, S_IFDIR | 0700) &&
           !fstatat(base, "m2d", &s, AT_SYMLINK_NOFOLLOW) &&
           matches(&s, 0, S_IFREG | 0755) && s.st_nlink == 1;
}

static bool drop_privileges(void) {
    const gid_t inet = INET_GID;
    if (prctl(PR_SET_NO_NEW_PRIVS, 1L, 0L, 0L, 0L) ||
        prctl(PR_SET_KEEPCAPS, 0L, 0L, 0L, 0L) ||
        setgroups(1, &inet) ||
        setresgid(TEST_UID, TEST_UID, TEST_UID) ||
        setresuid(TEST_UID, TEST_UID, TEST_UID)) return false;

    struct __user_cap_header_struct h = { .version = _LINUX_CAPABILITY_VERSION_3, .pid = 0 };
    struct __user_cap_data_struct caps[_LINUX_CAPABILITY_U32S_3] = {0};
    if (syscall(SYS_capset, &h, caps) || syscall(SYS_capget, &h, caps)) return false;
    for (size_t i = 0; i < _LINUX_CAPABILITY_U32S_3; ++i) {
        if (caps[i].effective || caps[i].permitted || caps[i].inheritable) return false;
    }
    uid_t r, e, s;
    gid_t gr, ge, gs, group;
    return !getresuid(&r, &e, &s) && !getresgid(&gr, &ge, &gs) &&
           r == TEST_UID && e == TEST_UID && s == TEST_UID &&
           gr == TEST_UID && ge == TEST_UID && gs == TEST_UID &&
           getgroups(1, &group) == 1 && group == inet &&
           prctl(PR_GET_NO_NEW_PRIVS, 0L, 0L, 0L, 0L) == 1;
}

static void run_child(pid_t parent, int base, int data, int lock) {
    char *const args[] = { "m2d", NULL };
    char *const env[] = { NULL };
    sigset_t empty;
    sigemptyset(&empty);
    umask(0077);
    if (close(lock) || close(base) || !drop_privileges() ||
        // Linux clears the parent-death signal on credential changes.
        prctl(PR_SET_PDEATHSIG, (long)SIGTERM, 0L, 0L, 0L) || getppid() != parent ||
        fchdir(data) || close(data) || sigprocmask(SIG_SETMASK, &empty, NULL)) {
        dprintf(STDERR_FILENO, "m2: child setup refused errno=%d\n", errno);
        _exit(SETUP_FAILED);
    }
    // The parent owns both the directory above cwd and the executable.
    execve("../m2d", args, env);
    dprintf(STDERR_FILENO, "m2: exec failed errno=%d\n", errno);
    _exit(SETUP_FAILED);
}

// Signals stay blocked outside sigwait. Only the unreaped direct child is signalled.
static int watch(pid_t pid, int *status) {
    bool stopping = false;
    for (;;) {
        pid_t got = waitpid(pid, status, WNOHANG);
        if (got == pid) return stopping ? 1 : 0;
        if (got < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        int sig;
        if (sigwait(&wait_set, &sig)) return -1;
        if (!stopping && (sig == SIGINT || sig == SIGTERM)) {
            stopping = true;
            if (kill(pid, SIGTERM) && errno != ESRCH) perror("m2: stop");
        }
    }
}

static int supervise(int base, int data, int lock) {
    unsigned failures = 0;
    unsigned delay = 0;
    for (;;) {
        struct timespec pause = { .tv_sec = delay };
        int sig = sigtimedwait(&stop_set, NULL, &pause);
        if (sig == SIGINT || sig == SIGTERM) return 0;
        if (sig < 0 && errno != EAGAIN) return 1;
        if (!valid_tree(base, data)) {
            fprintf(stderr, "m2: invalid directory or executable\n");
            return 1;
        }
        struct timespec start, end;
        if (clock_gettime(CLOCK_MONOTONIC, &start)) return 1;
        pid_t parent = getpid();
        pid_t pid = fork();
        if (pid < 0) return 1;
        if (!pid) run_child(parent, base, data, lock);
        fprintf(stderr, "m2: launched pid=%ld\n", (long)pid);
        int status;
        int result = watch(pid, &status);
        if (result != 0) return result < 0 ? 1 : 0;
        if (WIFEXITED(status) && WEXITSTATUS(status) == 0) return 0;
        if (WIFEXITED(status) && WEXITSTATUS(status) == SETUP_FAILED) return 1;
        if (clock_gettime(CLOCK_MONOTONIC, &end)) return 1;
        if (end.tv_sec - start.tv_sec >= STABLE_SECONDS) failures = 0;
        if (++failures >= MAX_FAILURES) {
            fprintf(stderr, "m2: crash limit reached, exiting\n");
            return 1;
        }
        delay = 1u << (failures - 1);
        if (delay > 60) delay = 60;
        fprintf(stderr, "m2: child status=%d retry_s=%u\n", status, delay);
    }
}

int main(int argc, char **argv) {
    (void)argv;
    if (argc != 1 || getuid() || geteuid()) return 2;
    umask(0077);
    sigemptyset(&stop_set);
    sigaddset(&stop_set, SIGINT);
    sigaddset(&stop_set, SIGTERM);
    wait_set = stop_set;
    sigaddset(&wait_set, SIGCHLD);
    if (sigprocmask(SIG_BLOCK, &wait_set, NULL) ||
        signal(SIGCHLD, SIG_DFL) == SIG_ERR || signal(SIGINT, SIG_DFL) == SIG_ERR ||
        signal(SIGTERM, SIG_DFL) == SIG_ERR || close_extras()) return 1;

    // Reserve fd 0 while opening trusted descriptors even if su started without stdin.
    if (fcntl(STDOUT_FILENO, F_GETFD) < 0 || fcntl(STDERR_FILENO, F_GETFD) < 0) return 1;
    if (fcntl(STDIN_FILENO, F_GETFD) < 0 && open("/dev/null", O_RDONLY) != 0) return 1;
    int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
    int base = open(HOME_DIR, flags);
    int data = openat(base, "data", flags);
    if (!valid_tree(base, data)) {
        fprintf(stderr, "m2: invalid installation\n");
        return 1;
    }
    int lock = take_lock(base);
    if (lock < 0) {
        fprintf(stderr, "m2: supervisor lock unavailable\n");
        return 1;
    }
    close(STDIN_FILENO);
    int result = supervise(base, data, lock);
    if (ftruncate(lock, 0)) result = 1;
    close(lock);
    close(data);
    close(base);
    return result;
}
