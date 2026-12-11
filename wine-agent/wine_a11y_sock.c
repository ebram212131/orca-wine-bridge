/*
 * wine_a11y_sock.c — Linux AF_UNIX (.sock) supervisor for the wine-a11y
 * bridge agents (64-bit and 32-bit/WoW64).
 *
 * Enforces a single running instance per .sock file via flock(), listens on
 * an AF_UNIX stream socket, and relays newline-delimited JSON in a poll()
 * loop between ONE extension client and up to two agent links.
 *
 * Two ways for an agent to appear:
 *
 * 1. Spawned (legacy): the supervisor forks `wine wine-a11y-bridge.exe
 *    --stdio` and `wine wine-a11y-bridge32.exe --stdio` over OS pipes.
 *
 * 2. Service mode (--no-spawn): the agent registered itself as a real
 *    Windows service inside the prefix (CreateService, Start=2 — the
 *    rpc-bridge pattern), so the prefix's own services.exe starts it at
 *    wineserver boot, BEFORE any game exists, with the session's own
 *    loader and full environment. The service agent opens its own
 *    AF_UNIX connection and introduces itself with an "AGENT ..." first
 *    line; the supervisor classifies every accepted connection by that
 *    first line and treats agent links exactly like spawned children
 *    (requests fan out to all of them, responses/events route back by id).
 *    If no service agent ever shows up, the supervisor falls back to the
 *    legacy spawn after --spawn-fallback-ms (default 15000).
 *
 * Why two agents: a 64-bit process can neither load a 32-bit hook DLL nor
 * reliably read a 32-bit window's controls under Wine, so each agent serves
 * only the processes of its own bitness. The supervisor fans every request
 * out to both agents and relays the first response per request id — the
 * agent that owns the focused (or addressed) window's bitness answers, the
 * other stays silent. A response that carries only a null node is held
 * briefly so the answering agent's real node can overtake it. Events from
 * all agents stream straight through; whichever agent fails to start (a
 * prefix without WoW64, or a 32-bit-only Wine) simply leaves the other one
 * serving everything.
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

#define MAX_CHILDREN 2
#define MAX_CONNS 8
#define LINEBUF_SZ 32768
#define NULL_HOLD_MS 600
#define DEFAULT_SPAWN_FALLBACK_MS 15000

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

static void set_nonblock(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) {
        fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    }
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

typedef struct {
    pid_t pid;
    int in_fd;  /* supervisor writes request bytes here */
    int out_fd; /* supervisor reads event/response bytes here */
    int alive;
    LineBuf out;
} Child;

static Child g_children[MAX_CHILDREN];
static int g_nchildren = 0;

/* Socket-based connections: the extension client (kind 1) and the
 * service-mode agent links (kind 2). Kind 0 means the first line has not
 * arrived yet, so the peer cannot be classified. */
typedef struct {
    int fd;
    LineBuf in;
    int kind;
    int dead; /* closed; removed by compact_conns() between poll rounds */
} Conn;

static Conn g_conns[MAX_CONNS];
static int g_nconns = 0;
static int g_client_fd = -1;
static int g_had_agent = 0;      /* any AGENT link ever classified */
static int g_no_spawn = 0;       /* --no-spawn: service mode */
static long g_spawn_fallback_ms = DEFAULT_SPAWN_FALLBACK_MS;
static int g_fallback_spawned = 0;
static long long g_no_agent_since = 0;
static int g_ready_sent = 0;

static void emit_ready(void) {
    if (g_ready_sent) return;
    g_ready_sent = 1;
    ssize_t ready = write(STDOUT_FILENO, "READY\n", 6);
    (void)ready;
    log_line("READY emitted");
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

/* Close a connection and mark it dead. Dead conns are compacted away by
 * compact_conns() between poll rounds — never inside the processing loop,
 * so pointers and indices stay valid while iterating. */
static void mark_conn_dead(Conn *c, const char *why) {
    if (c->dead) return;
    c->dead = 1;
    log_line("connection fd=%d closed (kind=%d %s)", c->fd, c->kind, why);
    if (c->fd == g_client_fd) {
        g_client_fd = -1;
    }
    close(c->fd);
    c->fd = -1;
}

static void compact_conns(void) {
    int out = 0;
    for (int i = 0; i < g_nconns; i++) {
        if (!g_conns[i].dead) {
            g_conns[out++] = g_conns[i];
        }
    }
    g_nconns = out;
}

/* Requests fan out to every agent: spawned children (pipes) and every
 * service-mode AGENT link (sockets). */
static void fanout_to_agents(const char *line) {
    size_t len = strlen(line);
    for (int i = 0; i < g_nchildren; i++) {
        if (!g_children[i].alive) continue;
        if (write_all_nonblock(g_children[i].in_fd, line, len) < 0) continue;
        write_all_nonblock(g_children[i].in_fd, "\n", 1);
    }
    for (int i = 0; i < g_nconns; i++) {
        if (g_conns[i].kind != 2 || g_conns[i].dead) continue;
        if (write_all_nonblock(g_conns[i].fd, line, len) < 0) continue;
        write_all_nonblock(g_conns[i].fd, "\n", 1);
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
    fanout_to_agents(line);
}

static void on_child_line(const char *line, void *ctx) {
    (void)ctx;
    /* Same routing rule the client uses: lines carrying an "id" key are
     * responses, everything else is an event. */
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

/* First line of a not-yet-classified connection decides what it is. The
 * service agent introduces itself with "AGENT <bits> <version>"; anything
 * else is the Orca extension client. */
static void classify_conn(Conn *c, const char *first_line) {
    if (strncmp(first_line, "AGENT", 5) == 0) {
        c->kind = 2;
        g_had_agent = 1;
        log_line("agent link fd=%d hello=%s", c->fd, first_line);
        emit_ready();
        return;
    }
    c->kind = 1;
    log_line("client link fd=%d", c->fd);
    if (g_client_fd >= 0 && g_client_fd != c->fd) {
        /* One client at a time: the newest Orca wins, the old one goes. */
        for (int i = 0; i < g_nconns; i++) {
            if (g_conns[i].fd == g_client_fd) {
                mark_conn_dead(&g_conns[i], "replaced by newer client");
                break;
            }
        }
    }
    g_client_fd = c->fd;
}

static void conn_line_sink(const char *line, void *ctx) {
    Conn *c = (Conn *)ctx;
    if (c->kind == 0) {
        classify_conn(c, line);
        if (c->kind == 1) {
            /* The first client line may already carry a request (the
             * extension pings right after connecting) — do not swallow it. */
            on_client_line(line, ctx);
        }
        return;
    }
    if (c->kind == 1) {
        on_client_line(line, ctx);
    } else {
        on_child_line(line, ctx);
    }
}

static void usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s --sock <path> [--wine <wine_bin>] [--agent <agent64.exe>]"
            " [--agent32 <agent32.exe>] [--no-spawn] [--spawn-fallback-ms <ms>]"
            " [--log <file>]\n", prog);
}

static void spawn_child(const char *wine_bin, const char *agent_exe) {
    int to_wine[2], from_wine[2];
    if (pipe2(to_wine, O_CLOEXEC) < 0 || pipe2(from_wine, O_CLOEXEC) < 0) {
        log_errno("pipe2");
        perror("wine-a11y-sock: pipe2");
        return;
    }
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
            (char *)wine_bin,
            (char *)agent_exe,
            "--stdio",
            NULL,
        };
        log_line("spawn wine=%s agent=%s", wine_bin, agent_exe);
        execvp(wine_bin, child_argv);
        /* execvp only returns on failure; the errno explains why. */
        if (g_log_fd >= 0) {
            dprintf(g_log_fd, "exec failed wine=%s: %s\n", wine_bin, strerror(errno));
        }
        _exit(127);
    }
    close(to_wine[0]);
    close(from_wine[1]);

    log_line("child pid=%d wine=%s agent=%s", (int)child, wine_bin, agent_exe);
    Child *c = &g_children[g_nchildren++];
    c->pid = child;
    c->in_fd = to_wine[1];
    c->out_fd = from_wine[0];
    c->alive = 1;
    c->out.len = 0;
    set_nonblock(c->in_fd);
    set_nonblock(c->out_fd);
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
            c->alive = 0;
            close(c->in_fd);
            close(c->out_fd);
            c->in_fd = -1;
            c->out_fd = -1;
        }
    }
}

static int any_child_alive(void) {
    for (int i = 0; i < g_nchildren; i++) {
        if (g_children[i].alive) return 1;
    }
    return 0;
}

static int any_agent_link(void) {
    for (int i = 0; i < g_nconns; i++) {
        if (g_conns[i].kind == 2 && !g_conns[i].dead) return 1;
    }
    return 0;
}

static void kill_children(void) {
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (c->pid <= 0) continue;
        kill(c->pid, SIGTERM);
    }
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (c->pid <= 0) continue;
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
    }
}

int main(int argc, char **argv) {
    const char *sock_path = NULL;
    const char *wine_bin = "wine";
    const char *agent_exe = NULL;
    const char *agent32_exe = NULL;
    const char *log_path = NULL;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--sock") == 0 && i + 1 < argc) {
            sock_path = argv[++i];
        } else if (strcmp(argv[i], "--wine") == 0 && i + 1 < argc) {
            wine_bin = argv[++i];
        } else if (strcmp(argv[i], "--agent") == 0 && i + 1 < argc) {
            agent_exe = argv[++i];
        } else if (strcmp(argv[i], "--agent32") == 0 && i + 1 < argc) {
            agent32_exe = argv[++i];
        } else if (strcmp(argv[i], "--log") == 0 && i + 1 < argc) {
            log_path = argv[++i];
        } else if (strcmp(argv[i], "--no-spawn") == 0) {
            g_no_spawn = 1;
        } else if (strcmp(argv[i], "--spawn-fallback-ms") == 0 && i + 1 < argc) {
            g_spawn_fallback_ms = strtol(argv[++i], NULL, 10);
            if (g_spawn_fallback_ms < 0) g_spawn_fallback_ms = 0;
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

    if (!sock_path || (!g_no_spawn && !agent_exe && !agent32_exe)) {
        usage(argv[0]);
        return 1;
    }
    log_line("supervisor up sock=%s wine=%s agent64=%s agent32=%s no_spawn=%d",
             sock_path, wine_bin, agent_exe ? agent_exe : "-",
             agent32_exe ? agent32_exe : "-", g_no_spawn);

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

    if (!g_no_spawn) {
        if (agent_exe) spawn_child(wine_bin, agent_exe);
        if (agent32_exe) spawn_child(wine_bin, agent32_exe);
        if (g_nchildren == 0) {
            log_line("no agent could be spawned; exiting");
            fprintf(stderr, "wine-a11y-sock: no agent could be spawned\n");
            close(listen_fd);
            unlink(sock_path);
            close(lock_fd);
            return 1;
        }
        /* Legacy mode keeps its old READY semantics: emitted right after the
         * children are spawned. */
        emit_ready();
    } else {
        /* Service mode: READY waits for the first agent link (or the
         * fallback spawn), so the extension's single readline() blocks on a
         * kernel event, never on a timed loop. */
        log_line("no-spawn: waiting for the OrcaWineBridge service agent link");
    }

    g_no_agent_since = now_ms();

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

        reap_children();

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
                    c->kind = 0;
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
                    if (linebuf_feed(&c->out, buf, (size_t)n, on_child_line, NULL) < 0) {
                        c->alive = 0;
                        close(c->in_fd);
                        close(c->out_fd);
                        c->in_fd = -1;
                        c->out_fd = -1;
                    }
                } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                    c->alive = 0;
                    close(c->in_fd);
                    close(c->out_fd);
                    c->in_fd = -1;
                    c->out_fd = -1;
                }
            }
        }

        /* Lifetime rules. Spawned mode: exit when every child is gone.
         * Service (--no-spawn) mode: the OrcaWineBridge service agent owns
         * this socket — when its link disappears, the prefix is closing and
         * the supervisor goes with it. Before any agent ever shows up, a
         * spawn fallback covers prefixes where the service could not run. */
        if (g_no_spawn) {
            int agents = any_agent_link() || any_child_alive();
            if (!agents) {
                if (g_had_agent) {
                    log_line("service agent left; prefix is closing — exiting");
                    break;
                }
                if (now_ms() - g_no_agent_since >= (long long)g_spawn_fallback_ms) {
                    if (!g_fallback_spawned && agent_exe) {
                        log_line("no service agent connected; spawning legacy agents");
                        if (agent_exe) spawn_child(wine_bin, agent_exe);
                        if (agent32_exe) spawn_child(wine_bin, agent32_exe);
                        g_fallback_spawned = 1;
                        emit_ready();
                    } else {
                        log_line("no agent ever appeared; exiting");
                        break;
                    }
                }
            } else {
                g_no_agent_since = now_ms();
            }
        } else {
            if (!any_child_alive()) {
                break; /* nothing left to supervise; the socket dies with us */
            }
        }
    }

    if (g_client_fd >= 0) close(g_client_fd);
    for (int i = 0; i < g_nconns; i++) {
        close(g_conns[i].fd);
    }
    for (int i = 0; i < g_nchildren; i++) {
        Child *c = &g_children[i];
        if (c->in_fd >= 0) close(c->in_fd);
        if (c->out_fd >= 0) close(c->out_fd);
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
