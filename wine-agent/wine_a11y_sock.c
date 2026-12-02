/*
 * wine_a11y_sock.c — Linux AF_UNIX (.sock) supervisor for wine-a11y-bridge.exe.
 *
 * Enforces a single running instance per .sock file via flock(), listens on an
 * AF_UNIX stream socket, spawns `wine wine-a11y-bridge.exe --stdio` over OS
 * pipes (zero TCP/UDP ports), and relays newline-delimited JSON in a poll() loop.
 */

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop = 0;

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

static void usage(const char *prog) {
    fprintf(stderr, "Usage: %s --sock <path> --wine <wine_bin> --agent <agent.exe>\n", prog);
}

int main(int argc, char **argv) {
    const char *sock_path = NULL;
    const char *wine_bin = "wine";
    const char *agent_exe = NULL;

    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], "--sock") == 0) {
            sock_path = argv[++i];
        } else if (strcmp(argv[i], "--wine") == 0) {
            wine_bin = argv[++i];
        } else if (strcmp(argv[i], "--agent") == 0) {
            agent_exe = argv[++i];
        }
    }

    if (!sock_path || !agent_exe) {
        usage(argv[0]);
        return 1;
    }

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
        perror("wine-a11y-sock: open lock");
        return 1;
    }
    if (flock(lock_fd, LOCK_EX | LOCK_NB) < 0) {
        /* Another instance is already running for this socket path. */
        close(lock_fd);
        return 2;
    }

    unlink(sock_path);

    int listen_fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (listen_fd < 0) {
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
        perror("wine-a11y-sock: bind/listen");
        close(listen_fd);
        unlink(sock_path);
        close(lock_fd);
        return 1;
    }
    chmod(sock_path, 0600);

    int to_wine[2] = {-1, -1};
    int from_wine[2] = {-1, -1};
    if (pipe2(to_wine, O_CLOEXEC) < 0 || pipe2(from_wine, O_CLOEXEC) < 0) {
        perror("wine-a11y-sock: pipe2");
        close(listen_fd);
        unlink(sock_path);
        close(lock_fd);
        return 1;
    }

    pid_t child = fork();
    if (child < 0) {
        perror("wine-a11y-sock: fork");
        close(listen_fd);
        unlink(sock_path);
        close(lock_fd);
        return 1;
    }

    if (child == 0) {
        dup2(to_wine[0], STDIN_FILENO);
        dup2(from_wine[1], STDOUT_FILENO);
        int devnull = open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            dup2(devnull, STDERR_FILENO);
            close(devnull);
        }
        close(to_wine[0]);
        close(to_wine[1]);
        close(from_wine[0]);
        close(from_wine[1]);
        close(listen_fd);
        close(lock_fd);

        char *const child_argv[] = {
            (char *)wine_bin,
            (char *)agent_exe,
            "--stdio",
            NULL,
        };
        execvp(wine_bin, child_argv);
        _exit(127);
    }

    close(to_wine[0]);
    close(from_wine[1]);
    int wine_in_fd = to_wine[1];
    int wine_out_fd = from_wine[0];
    set_nonblock(wine_in_fd);
    set_nonblock(wine_out_fd);

    int client_fd = -1;
    char buf[16384];

    while (!g_stop) {
        struct pollfd pfds[3];
        nfds_t nfds = 0;

        int idx_listen = (int)nfds;
        pfds[nfds++] = (struct pollfd){ .fd = listen_fd, .events = POLLIN };

        int idx_wine = (int)nfds;
        pfds[nfds++] = (struct pollfd){ .fd = wine_out_fd, .events = POLLIN };

        int idx_client = -1;
        if (client_fd >= 0) {
            idx_client = (int)nfds;
            pfds[nfds++] = (struct pollfd){ .fd = client_fd, .events = POLLIN };
        }

        int rc = poll(pfds, nfds, 500);
        if (rc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (rc == 0) {
            int st = 0;
            if (waitpid(child, &st, WNOHANG) == child) {
                break;
            }
            continue;
        }

        if (pfds[idx_listen].revents & POLLIN) {
            int cli = accept4(listen_fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (cli >= 0) {
                if (client_fd >= 0) {
                    close(client_fd);
                }
                client_fd = cli;
            }
        }

        if (pfds[idx_wine].revents & (POLLIN | POLLHUP | POLLERR)) {
            ssize_t n = read(wine_out_fd, buf, sizeof(buf));
            if (n > 0) {
                if (client_fd >= 0) {
                    if (write_all_nonblock(client_fd, buf, (size_t)n) < 0) {
                        close(client_fd);
                        client_fd = -1;
                    }
                }
            } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                break;
            }
        }

        if (idx_client >= 0 && (pfds[idx_client].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t n = read(client_fd, buf, sizeof(buf));
            if (n > 0) {
                if (write_all_nonblock(wine_in_fd, buf, (size_t)n) < 0) {
                    break;
                }
            } else if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                close(client_fd);
                client_fd = -1;
            }
        }
    }

    if (client_fd >= 0) close(client_fd);
    close(wine_in_fd);
    close(wine_out_fd);
    close(listen_fd);

    if (child > 0) {
        kill(child, SIGTERM);
        for (int i = 0; i < 15; i++) {
            int st = 0;
            if (waitpid(child, &st, WNOHANG) == child) {
                child = -1;
                break;
            }
            usleep(50000);
        }
        if (child > 0) {
            kill(child, SIGKILL);
            waitpid(child, NULL, 0);
        }
    }

    unlink(sock_path);
    unlink(lock_path);
    close(lock_fd);
    return 0;
}
