/*
 * wine_a11y_sock.c — Linux AF_UNIX (.sock) supervisor for the wine-a11y
 * bridge agents (64-bit and 32-bit/WoW64).
 *
 * THE SOCKET IS LINUX-SIDE ONLY. The Orca extension connects to this
 * AF_UNIX socket as the one and only socket peer; nothing inside any Wine
 * prefix ever touches it. The agents reach this supervisor the way the
 * proven v0.9 design did — over plain stdio pipes: the supervisor spawns
 * `wine <agent>.exe --stdio` itself (fork + pipe2 + dup2 + execvp), so the
 * agent's stdin carries requests and its stdout carries responses and
 * events. No AF_UNIX in ws2_32, no raw syscalls from a PE process, no
 * transport probing inside Wine, and NO WINDOWS SERVICE ANYWHERE.
 *
 * Race-free by construction (user requirement): there is exactly ONE
 * starter — this supervisor's spawn. Older versions registered the agent
 * as a Windows service and waited for services.exe to announce it with a
 * flag file; Wine's services.exe does not reliably auto-start it on every
 * wineserver boot (Proton sometimes ran it, sometimes not), so the bridge
 * could come up late or never — a race the service could never win. The
 * extension launches this supervisor the moment a prefix window gets
 * focus, and the agents are spawned immediately: before the game's UIA
 * clients exist, every single time, with nothing else able to start an
 * agent (the agent itself exits at once unless stdin is a pipe).
 *
 * Event-driven lifetime, no timeouts (user requirement):
 *
 *   1. The supervisor binds the socket, spawns the agents IMMEDIATELY
 *      (nothing to wait for — no flag, no service), and emits READY. The
 *      extension's reader blocks on a kernel event and connects right
 *      after.
 *
 *   2. Exits are real events only: all children died (wineserver shut the
 *      prefix down — the agents' own prefix-idle watcher fires when the
 *      last game is gone and closes the prefix) or SIGTERM/SIGINT. A
 *      client connecting or leaving never ends it: Orca may reconnect or
 *      probe, and the extension explicitly terminates the supervisor it
 *      owns when it replaces an outdated bridge.
 *
 * Routing: requests from the client fan out to every live child's stdin;
 * responses come back by request id (the client is strictly sequential),
 * and events stream straight through. A response that carries only a
 * null node is held briefly so the answering agent's real node can
 * overtake it. One exception: `listAgents` is answered BY THE SUPERVISOR
 * from its own child table — it spawned every agent itself, so it is the
 * authority on what is alive, and the request never reaches the agents'
 * pipes. Whichever agent fails to start (a prefix without WoW64, or a
 * 32-bit-only Wine) simply leaves the other one serving everything.
 */

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_CONNS 8
#define MAX_CHILDREN 4
#define LINEBUF_SZ 32768
#define NULL_HOLD_MS 600

static volatile sig_atomic_t g_stop = 0;
static FILE *g_log = NULL;
static int g_log_fd = -1;

/* Append a timestamped line to the --log file (if any). Never fatal: a
 * broken log must not take the supervisor down. */
static void log_line(const char *fmt, ...) {
    if (!g_log) return;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    struct tm tm;
    localtime_r(&ts.tv_sec, &tm);
    char stamp[32];
    strftime(stamp, sizeof(stamp), "%H:%M:%S", &tm);
    fprintf(g_log, "[%s.%03ld] sock: ", stamp, ts.tv_nsec / 1000000L);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(g_log, fmt, ap);
    va_end(ap);
    fputc('\n', g_log);
    fflush(g_log);
}

static void log_errno(const char *what) {
    log_line("%s failed: %s", what, strerror(errno));
}

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static int write_all_nonblock(int fd, const char *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n < 0 && (errno == EINTR)) {
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd pfd = { .fd = fd, .events = POLLOUT };
            if (poll(&pfd, 1, 2000) <= 0) {
                return -1;
            }
            continue;
        }
        return -1;
    }
    return 0;
}

static long long now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void set_nonblock(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

/* Pulls the request id out of a JSON line the way both the client and the
 * agents serialize it: everything else about the line stays opaque here. */
static long parse_id(const char *line) {
    const char *p = strstr(line, "\"id\":");
    if (!p) return -1;
    return strtol(p + 5, NULL, 10);
}

/* Whitespace-tolerant check for a `"node": null` value (the agents emit
 * compact JSON, but the routing must not depend on that). */
static int has_null_node(const char *line) {
    const char *p = strstr(line, "\"node\"");
    if (!p) return 0;
    p += 6;
    while (*p == ' ') p++;
    if (*p != ':') return 0;
    p++;
    while (*p == ' ') p++;
    return strncmp(p, "null", 4) == 0;
}

/* Whitespace-tolerant check for a `"cmd": "<name>"` value — the same
 * compact-JSON caveat as has_null_node above. */
static int is_cmd(const char *line, const char *name) {
    const char *p = strstr(line, "\"cmd\"");
    if (!p) return 0;
    p += 5;
    while (*p == ' ') p++;
    if (*p != ':') return 0;
    p++;
    while (*p == ' ') p++;
    if (*p != '"') return 0;
    p++;
    size_t n = strlen(name);
    if (strncmp(p, name, n) != 0) return 0;
    return p[n] == '"';
}

typedef struct {
    char buf[LINEBUF_SZ];
    size_t len;
} LineBuf;

/* Append bytes and hand every complete newline-terminated line to `sink`.
 * Returns -1 when a single line would not fit (the connection is dropped by
 * the caller); oversized residue is discarded to resynchronize. */
static int linebuf_feed(LineBuf *lb, const char *data, size_t n,
                        void (*sink)(const char *line, void *ctx), void *ctx) {
    size_t start = 0;
    for (size_t i = 0; i < n; i++) {
        if (data[i] != '\n') continue;
        size_t seg = i - start;
        /* strip an optional CR before LF */
        if (seg && data[i - 1] == '\r') seg--;
        if (lb->len + seg >= LINEBUF_SZ) {
            lb->len = 0; /* resynchronize on absurd lines */
        } else {
            memcpy(lb->buf + lb->len, data + start, seg);
            lb->len += seg;
            lb->buf[lb->len] = '\0';
            if (lb->len > 0) sink(lb->buf, ctx);
        }
        lb->len = 0;
        start = i + 1;
    }
    size_t rest = n - start;
    if (rest) {
        if (lb->len + rest >= LINEBUF_SZ) {
            lb->len = 0;
            return -1;
        }
        memcpy(lb->buf + lb->len, data + start, rest);
        lb->len += rest;
    }
    return 0;
}

/* --- stdio pipe children (the v0.9 transport) -----------------------------
 *
 * The supervisor spawns the agents itself — `wine <agent>.exe --stdio` —
 * with OS pipes as the agent's stdin/stdout (fork + pipe2 + dup2 + execvp,
 * exactly the v0.9 mechanism that worked on every Wine and Proton). The
 * agent stderr is dup2'd into the supervisor log so a wine/agent crash is
 * never invisible. Requests travel to the agent's stdin; responses and
 * events come back from its stdout. */

typedef struct {
    pid_t pid;
    int in_fd;     /* we write requests here (the agent's stdin) */
    int out_fd;    /* we read responses/events here (the agent's stdout) */
    int alive;
    int bitness;   /* 64 or 32 — fixed at spawn, reported by listAgents */
    LineBuf out;
} Child;

static Child g_children[MAX_CHILDREN];
static int g_nchildren = 0;

static char g_wine_bin[4096] = "wine";
static char g_agent_exe[2048] = "";    /* Windows path, resolved by wine */
static char g_agent32_exe[2048] = "";  /* Windows path, resolved by wine */

/* The child's dup2 bookkeeping breaks if a pipe end sits on fd 0/1/2:
 * dup2(fd, fd) is a NO-OP that keeps FD_CLOEXEC set (POSIX), so the agent
 * would exec with that fd closed, and the matching close() would close the
 * just-installed stdin/stdout. Move any low pipe fd above 2 first — the
 * duplicate keeps O_CLOEXEC, so nothing leaks across execvp. */
static void move_off_std(int *fd) {
    if (*fd >= 0 && *fd <= 2) {
        int nfd = fcntl(*fd, F_DUPFD_CLOEXEC, 3);
        if (nfd >= 0) {
            close(*fd);
            *fd = nfd;
        }
    }
}

static void spawn_child(const char *agent_exe, int bitness) {
    int to_wine[2], from_wine[2];
    if (pipe2(to_wine, O_CLOEXEC) < 0 || pipe2(from_wine, O_CLOEXEC) < 0) {
        log_errno("pipe2");
        perror("wine-a11y-sock: pipe2");
        return;
    }
    move_off_std(&to_wine[0]);
    move_off_std(&to_wine[1]);
    move_off_std(&from_wine[0]);
    move_off_std(&from_wine[1]);
    /* Log the spawn from the PARENT, BEFORE the fork: a post-fork child
     * write races with the parent's next lines and the caller's log reads
     * (and with execvp), so it could land late or never. */
    log_line("spawn wine=%s agent=%s (%d-bit)", g_wine_bin, agent_exe, bitness);
    pid_t child = fork();
    if (child < 0) {
        log_errno("fork");
        perror("wine-a11y-sock: fork");
        close(to_wine[0]); close(to_wine[1]);
        close(from_wine[0]); close(from_wine[1]);
        return;
    }
    if (child == 0) {
        dup2(to_wine[0], STDIN_FILENO);
        dup2(from_wine[1], STDOUT_FILENO);
        /* Agent stderr goes to the bridge log instead of /dev/null — a
         * wine/agent crash is otherwise invisible on a real desktop. */
        if (g_log_fd >= 0) {
            dup2(g_log_fd, STDERR_FILENO);
        } else {
            int devnull = open("/dev/null", O_WRONLY);
            if (devnull >= 0) {
                dup2(devnull, STDERR_FILENO);
                close(devnull);
            }
        }
        close(to_wine[0]);
        close(to_wine[1]);
        close(from_wine[0]);
        close(from_wine[1]);
        char *const child_argv[] = {
            (char *)g_wine_bin,
            (char *)agent_exe,
            (char *)"--stdio",
            NULL,
        };
        execvp(g_wine_bin, child_argv);
        /* execvp only returns on failure; the errno explains why. */
        if (g_log_fd >= 0) {
            dprintf(g_log_fd, "exec failed wine=%s: %s\n", g_wine_bin, strerror(errno));
        }
        _exit(127);
    }
    close(to_wine[0]);
    close(from_wine[1]);

    log_line("child pid=%d wine=%s agent=%s (%d-bit)", (int)child, g_wine_bin, agent_exe, bitness);
    Child *c = &g_children[g_nchildren++];
    c->pid = child;
    c->in_fd = to_wine[1];
    c->out_fd = from_wine[0];
    c->alive = 1;
    c->bitness = bitness;
    c->out.len = 0;
    set_nonblock(c->in_fd);
    set_nonblock(c->out_fd);
    /* The supervisor's first words over the child's stdin — the hello that
     * lets the agent verify its starter BY PROTOCOL. Written here, before
     * any client exists, so it is always the first line in the pipe and no
     * forwarded request can overtake it. The agent exits unless this line
     * arrives, which is what keeps every hand launch, services.exe
     * leftover and double-click from ever running (and what lets the agent
     * accept this spawn even when a wine build maps the spawn pipes to an
     * exotic handle type — the "stdin type=2" release blocker). */
    if (dprintf(c->in_fd, "{\"cmd\":\"hello\",\"bitness\":%d}\n", bitness) < 0) {
        log_errno("hello write");
    }
}

static void child_dead(Child *c) {
    if (!c->alive) return;
    c->alive = 0;
    if (c->in_fd >= 0) { close(c->in_fd); c->in_fd = -1; }
    if (c->out_fd >= 0) { close(c->out_fd); c->out_fd = -1; }
}

static void reap_children(void) {
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (!c->alive) continue;
        int st = 0;
        if (waitpid(c->pid, &st, WNOHANG) == c->pid) {
            if (WIFEXITED(st)) {
                log_line("child pid=%d exited rc=%d", (int)c->pid, WEXITSTATUS(st));
            } else if (WIFSIGNALED(st)) {
                log_line("child pid=%d killed by signal %d", (int)c->pid, WTERMSIG(st));
            }
            child_dead(c);
        }
    }
}

static int any_child_alive(void) {
    for (int i = 0; i < g_nchildren; i++) {
        if (g_children[i].alive) return 1;
    }
    return 0;
}

static void kill_children(void) {
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (c->pid <= 0 || !c->alive) continue;
        kill(c->pid, SIGTERM);
    }
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (c->pid <= 0 || !c->alive) continue;
        for (int k = 0; k < 15; k++) {
            int st = 0;
            if (waitpid(c->pid, &st, WNOHANG) == c->pid) {
                c->pid = -1;
                break;
            }
            usleep(50000);
        }
        if (c->pid > 0) {
            kill(c->pid, SIGKILL);
            waitpid(c->pid, NULL, 0);
            c->pid = -1;
        }
        child_dead(c);
    }
}

/* --- socket clients --------------------------------------------------------
 *
 * The ONLY socket peers are Orca extension clients (the AF_UNIX socket is
 * Linux-side by design; agents are pipe children and never touch it). One
 * client at a time: the newest Orca wins, the old one goes. */

typedef struct {
    int fd;
    LineBuf in;
} Conn;

static Conn g_conns[MAX_CONNS];
static int g_nconns = 0;
static int g_client_fd = -1;
static int g_ready_sent = 0;

static void emit_ready(void) {
    if (g_ready_sent) return;
    g_ready_sent = 1;
    ssize_t ready = write(STDOUT_FILENO, "READY\n", 6);
    (void)ready;
    log_line("READY emitted (agents spawned)");
}

/* Request routing state: the client is strictly sequential, so one pending
 * id plus a held null-node fallback is all the bookkeeping needed. */
static long g_pending_id = -1;
static int g_answered = 0;
static char g_fallback[LINEBUF_SZ];
static size_t g_fallback_len = 0;
static long long g_fallback_deadline = 0;

static void forward_to_client(const char *line) {
    if (g_client_fd < 0) return;
    if (write_all_nonblock(g_client_fd, line, strlen(line)) < 0) {
        close(g_client_fd);
        g_client_fd = -1;
        return;
    }
    write_all_nonblock(g_client_fd, "\n", 1);
}

static void flush_fallback(void) {
    if (g_fallback_len == 0) return;
    forward_to_client(g_fallback);
    g_fallback_len = 0;
    g_answered = 1;
}

/* Close a connection and mark it dead (fd = -1). Dead conns are compacted
 * away by compact_conns() between poll rounds — never inside the
 * processing loop, so pointers and indices stay valid while iterating. */
static void mark_conn_dead(Conn *c, const char *why) {
    if (c->fd < 0) return;
    log_line("connection fd=%d closed (%s)", c->fd, why);
    if (c->fd == g_client_fd) {
        g_client_fd = -1;
    }
    close(c->fd);
    c->fd = -1;
}

static void compact_conns(void) {
    int out = 0;
    for (int i = 0; i < g_nconns; i++) {
        if (g_conns[i].fd >= 0) {
            g_conns[out++] = g_conns[i];
        }
    }
    g_nconns = out;
}

/* "listAgents" is answered HERE, not by the agents: the supervisor spawned
 * every agent itself, so it — not the agents — owns the live inventory
 * (bitness + pid). The request never reaches the agents' pipes, so the
 * answer is exact even when an agent is wedged and cannot answer for
 * itself. This is the live view behind the Agent Manager. */
static void answer_list_agents(long id) {
    char buf[512];
    int alive = 0, first = 1;
    for (int i = 0; i < g_nchildren; i++) {
        if (g_children[i].alive) alive++;
    }
    size_t off = (size_t)snprintf(buf, sizeof(buf),
                                  "{\"id\":%ld,\"ok\":true,\"agents\":[", id);
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (!c->alive) continue;
        off += (size_t)snprintf(buf + off, sizeof(buf) - off,
                                "%s{\"bitness\":%d,\"pid\":%lu}",
                                first ? "" : ",", c->bitness,
                                (unsigned long)c->pid);
        first = 0;
        if (off >= sizeof(buf) - 32) break; /* cannot happen at MAX_CHILDREN */
    }
    snprintf(buf + off, sizeof(buf) - off, "]}");
    forward_to_client(buf);
    g_answered = 1;
    log_line("answered listAgents id=%ld from child table (%d alive)", id, alive);
}

/* Requests fan out to every live child's stdin (the stdio pipe agents). */
static void fanout_to_children(const char *line) {
    size_t len = strlen(line);
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (!c->alive || c->in_fd < 0) continue;
        if (write_all_nonblock(c->in_fd, line, len) < 0) {
            child_dead(c);
            continue;
        }
        write_all_nonblock(c->in_fd, "\n", 1);
    }
}

static void on_client_line(const char *line, void *ctx) {
    (void)ctx;
    /* A new request retires anything still held for the previous one. */
    flush_fallback();
    long id = parse_id(line);
    if (id < 0) return; /* not a request; nothing to route */
    g_pending_id = id;
    g_answered = 0;
    if (is_cmd(line, "listAgents")) {
        answer_list_agents(id);
        return;
    }
    fanout_to_children(line);
}

static void on_child_line(Child *c, const char *line) {
    (void)c;
    /* Lines carrying an "id" key are responses, everything else is an
     * event — the same rule the client uses. */
    if (strstr(line, "\"id\"") == NULL) {
        forward_to_client(line);
        return;
    }
    long id = parse_id(line);
    if (id < 0 || id != g_pending_id || g_answered) return;
    if (has_null_node(line)) {
        /* getFocus with nothing to show (or the other agent bowing out):
         * hold it briefly so the agent that owns the focused window can
         * still deliver a real node. */
        memcpy(g_fallback, line, strlen(line));
        g_fallback_len = strlen(line);
        g_fallback_deadline = now_ms() + NULL_HOLD_MS;
        return;
    }
    forward_to_client(line);
    g_fallback_len = 0;
    g_answered = 1;
}

static void conn_line_sink(const char *line, void *ctx) {
    Conn *c = (Conn *)ctx;
    (void)c;
    on_client_line(line, ctx);
}

static void child_line_sink(const char *line, void *ctx) {
    Child *c = (Child *)ctx;
    on_child_line(c, line);
}

static void usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s --sock <path> --wine <wine_bin>"
            " --agent <agent64.exe> [--agent32 <agent32.exe>] [--log <file>]\n"
            "  The AF_UNIX socket is Linux-side only (the Orca extension is its\n"
            "  only peer). The agents are spawned by this supervisor as stdio\n"
            "  pipe children (`wine <agent> --stdio` — the v0.9 transport)\n"
            "  IMMEDIATELY after the socket is bound — no service, no flag,\n"
            "  nothing to wait for. listAgents is answered from the supervisor's\n"
            "  own child table. Exits are events only: all children dead\n"
            "  (wineserver shut the prefix down) or a signal.\n", prog);
}

/* fd 0/1/2 must be OPEN: a closed std fd (an Orca session, an e2e harness
 * or a hand launch may start this supervisor with fd 0 closed) hands out
 * low fds to pipe2()/socket()/open() and corrupts the child spawn
 * bookkeeping — the agent would then exec with stdin closed or stolen,
 * wine would reuse fd 0 for its own first open, and the agent's
 * spawned-over-stdio-pipes check would see anything but a pipe
 * (the user-visible "stdin type=2" failure). Fill the gap from /dev/null. */
static void ensure_std_fds_open(void) {
    for (int i = 0; i < 8; i++) {
        if (fcntl(STDIN_FILENO, F_GETFD) >= 0 &&
            fcntl(STDOUT_FILENO, F_GETFD) >= 0 &&
            fcntl(STDERR_FILENO, F_GETFD) >= 0) {
            return;
        }
        int fd = open("/dev/null", O_RDWR);
        if (fd < 0 || fd > 2) {
            if (fd >= 0) close(fd);
            return;
        }
    }
}

int main(int argc, char **argv) {
    ensure_std_fds_open();
    const char *sock_path = NULL;
    const char *log_path = NULL;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--sock") == 0 && i + 1 < argc) {
            sock_path = argv[++i];
        } else if (strcmp(argv[i], "--log") == 0 && i + 1 < argc) {
            log_path = argv[++i];
        } else if (strcmp(argv[i], "--wine") == 0 && i + 1 < argc) {
            snprintf(g_wine_bin, sizeof(g_wine_bin), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--agent") == 0 && i + 1 < argc) {
            snprintf(g_agent_exe, sizeof(g_agent_exe), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--agent32") == 0 && i + 1 < argc) {
            snprintf(g_agent32_exe, sizeof(g_agent32_exe), "%s", argv[++i]);
        }
    }

    if (log_path) {
        g_log = fopen(log_path, "a");
        if (g_log) {
            g_log_fd = fileno(g_log);
        } else {
            fprintf(stderr, "wine-a11y-sock: cannot open log %s: %s\n",
                    log_path, strerror(errno));
        }
    }

    if (!sock_path || (g_agent_exe[0] == 0 && g_agent32_exe[0] == 0)) {
        usage(argv[0]);
        return 1;
    }
    log_line("supervisor up sock=%s (stdio-pipe agents, v0.9 transport; spawning "
             "immediately — no service, no flag, no wait; nothing links into the "
             "socket)",
             sock_path);

    struct sockaddr_un addr;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "wine-a11y-sock: socket path too long: %s\n", sock_path);
        return 1;
    }

    signal(SIGPIPE, SIG_IGN);
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    char lock_path[4096];
    snprintf(lock_path, sizeof(lock_path), "%s.lock", sock_path);
    int lock_fd = open(lock_path, O_CREAT | O_RDWR | O_CLOEXEC, 0600);
    if (lock_fd < 0) {
        log_errno("open lock");
        perror("wine-a11y-sock: open lock");
        return 1;
    }
    if (flock(lock_fd, LOCK_EX | LOCK_NB) < 0) {
        /* Another instance is already running for this socket path. */
        log_line("another supervisor holds %s.lock; exiting", sock_path);
        close(lock_fd);
        return 2;
    }

    unlink(sock_path);

    int listen_fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (listen_fd < 0) {
        log_errno("socket");
        perror("wine-a11y-sock: socket");
        close(lock_fd);
        return 1;
    }

    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", sock_path);

    mode_t old_umask = umask(0077);
    int bind_res = bind(listen_fd, (struct sockaddr *)&addr, sizeof(addr));
    umask(old_umask);
    if (bind_res < 0 || listen(listen_fd, 4) < 0) {
        log_errno("bind/listen");
        perror("wine-a11y-sock: bind/listen");
        close(listen_fd);
        unlink(sock_path);
        close(lock_fd);
        return 1;
    }
    chmod(sock_path, 0600);

    /* Spawn the agents IMMEDIATELY — the v0.9 order, race-free by
     * construction: the extension launched this supervisor on prefix focus
     * (BEFORE the game's UIA clients exist), so the agents are up before
     * the game, every single time. No service, no flag, nothing to wait
     * for; READY tells the extension's event-driven reader to connect. */
    log_line("spawning agents over stdio pipes (no service anywhere)");
    if (g_agent_exe[0] != 0) spawn_child(g_agent_exe, 64);
    if (g_agent32_exe[0] != 0) spawn_child(g_agent32_exe, 32);
    if (g_nchildren == 0 || !any_child_alive()) {
        log_line("no agent could be spawned; exiting");
        fprintf(stderr, "wine-a11y-sock: no agent could be spawned\n");
        close(listen_fd);
        unlink(sock_path);
        close(lock_fd);
        return 1;
    }
    emit_ready();

    while (!g_stop) {
        struct pollfd pfds[MAX_CONNS + MAX_CHILDREN + 1];
        nfds_t nfds = 0;

        int idx_listen = (int)nfds;
        pfds[nfds++] = (struct pollfd){ .fd = listen_fd, .events = POLLIN };

        compact_conns();
        int idx_conn[MAX_CONNS];
        for (int i = 0; i < MAX_CONNS; i++) idx_conn[i] = -1;
        for (int i = 0; i < g_nconns; i++) {
            idx_conn[i] = (int)nfds;
            pfds[nfds++] = (struct pollfd){ .fd = g_conns[i].fd, .events = POLLIN };
        }

        int idx_child[MAX_CHILDREN];
        for (int i = 0; i < MAX_CHILDREN; i++) idx_child[i] = -1;
        for (int i = 0; i < g_nchildren; i++) {
            if (!g_children[i].alive) continue;
            idx_child[i] = (int)nfds;
            pfds[nfds++] = (struct pollfd){ .fd = g_children[i].out_fd, .events = POLLIN };
        }

        int rc = poll(pfds, nfds, 100);
        if (rc < 0) {
            if (errno == EINTR) continue;
            break;
        }

        /* Retire the held null-node answer once its grace window closes. */
        if (g_fallback_len > 0 && now_ms() >= g_fallback_deadline) {
            flush_fallback();
        }

        if (pfds[idx_listen].revents & POLLIN) {
            int cli = accept4(listen_fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (cli >= 0) {
                if (g_nconns >= MAX_CONNS) {
                    log_line("connection limit reached; dropping fd=%d", cli);
                    close(cli);
                } else {
                    Conn *c = &g_conns[g_nconns++];
                    c->fd = cli;
                    c->in.len = 0;
                    log_line("client link fd=%d", cli);
                    if (g_client_fd >= 0 && g_client_fd != c->fd) {
                        /* One client at a time: the newest Orca wins. */
                        for (int i = 0; i < g_nconns; i++) {
                            if (g_conns[i].fd == g_client_fd) {
                                mark_conn_dead(&g_conns[i], "replaced by newer client");
                                break;
                            }
                        }
                    }
                    g_client_fd = c->fd;
                }
            }
        }

        for (int i = g_nconns - 1; i >= 0; i--) {
            Conn *c = &g_conns[i];
            if (idx_conn[i] < 0) continue;
            if (!(pfds[idx_conn[i]].revents & (POLLIN | POLLHUP | POLLERR))) continue;
            char buf[16384];
            ssize_t n = read(c->fd, buf, sizeof(buf));
            int dead = 0;
            if (n > 0) {
                if (linebuf_feed(&c->in, buf, (size_t)n, conn_line_sink, c) < 0) {
                    dead = 1;
                }
            } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                dead = 1;
            }
            if (dead) {
                mark_conn_dead(c, n < 0 ? strerror(errno) : "peer closed");
            }
        }

        for (int i = 0; i < g_nchildren; i++) {
            Child *c = &g_children[i];
            if (!c->alive || idx_child[i] < 0) continue;
            if (pfds[idx_child[i]].revents & (POLLIN | POLLHUP | POLLERR)) {
                char buf[16384];
                ssize_t n = read(c->out_fd, buf, sizeof(buf));
                if (n > 0) {
                    if (linebuf_feed(&c->out, buf, (size_t)n, child_line_sink, c) < 0) {
                        log_line("child pid=%d produced an absurd line; dropping", (int)c->pid);
                        child_dead(c);
                    }
                } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                    log_line("child pid=%d stdout closed", (int)c->pid);
                    child_dead(c);
                }
            }
        }

        reap_children();

        /* Lifetime rules (all event-driven — there is deliberately no
         * grace timeout): all children dead means the prefix is closing
         * (wineserver shut it down, or the agents' own prefix-idle watcher
         * fired after the last game went away). A client connecting or
         * leaving NEVER ends the supervisor: Orca may reconnect or probe,
         * and the extension terminates the supervisor it owns explicitly
         * when it replaces an outdated bridge. */
        if (!any_child_alive()) {
            log_line("all agents gone; nothing left to supervise — exiting");
            break;
        }
    }

    if (g_client_fd >= 0) close(g_client_fd);
    for (int i = 0; i < g_nconns; i++) {
        if (g_conns[i].fd >= 0) close(g_conns[i].fd);
    }
    for (int i = 0; i < g_nchildren; i++) {
        if (g_children[i].in_fd >= 0) close(g_children[i].in_fd);
        if (g_children[i].out_fd >= 0) close(g_children[i].out_fd);
    }
    close(listen_fd);

    kill_children();

    unlink(sock_path);
    unlink(lock_path);
    close(lock_fd);
    log_line("supervisor exiting");
    if (g_log) fclose(g_log);
    return 0;
}
