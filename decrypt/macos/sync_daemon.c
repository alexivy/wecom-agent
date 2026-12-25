/*
 * WeComSyncHelper — 极简最小权限 macOS 本地同步守护进程。
 *
 * 安全设计：
 * - 仅监听当前用户私有的 Unix Domain Socket (权限 0600，目录 0700)；
 * - 只接受固定动词：SYNC / SYNC FORCE / STATUS，绝不接受客户端传入的任何路径或参数；
 * - 父进程常驻并以独立 .app Bundle 身份持有 macOS TCC 权限，按需通过 posix_spawn
 *   调用固定路径的 Python + sync_helper.py 执行单次同步；
 * - 单线程串行 accept()，天然防止多 MCP 客户端并发重复同步，且在内存中记录冷却时间戳，
 *   冷却期内无需拉起 Python 即可在亚毫秒级返回 skipped。
 */

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

static volatile sig_atomic_t g_stop = 0;

static void handle_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static void write_all(int fd, const char *buf, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = write(fd, buf + sent, len - sent);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        sent += (size_t)n;
    }
}

static int ensure_parent_dir(const char *path) {
    char tmp[1024];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof(tmp)) return -1;
    memcpy(tmp, path, len + 1);
    char *slash = strrchr(tmp, '/');
    if (!slash || slash == tmp) return 0;
    *slash = '\0';

    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            mkdir(tmp, 0700);
            *p = '/';
        }
    }
    if (mkdir(tmp, 0700) != 0 && errno != EEXIST) {
        return -1;
    }
    chmod(tmp, 0700);
    return 0;
}

static int run_sync_script(
    const char *python_path,
    const char *script_path,
    int ttl_sec,
    int force,
    char *out_buf,
    size_t out_cap
) {
    int pipefd[2];
    if (pipe(pipefd) != 0) {
        snprintf(out_buf, out_cap, "{\"ok\":false,\"action\":\"error\",\"error\":\"pipe_failed\"}\n");
        return -1;
    }

    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addclose(&actions, pipefd[0]);
    posix_spawn_file_actions_adddup2(&actions, pipefd[1], STDOUT_FILENO);
    posix_spawn_file_actions_addclose(&actions, pipefd[1]);

    char ttl_buf[32];
    snprintf(ttl_buf, sizeof(ttl_buf), "%d", ttl_sec);

    char *argv_normal[] = {
        (char *)python_path,
        (char *)script_path,
        "--ttl",
        ttl_buf,
        NULL
    };
    char *argv_force[] = {
        (char *)python_path,
        (char *)script_path,
        "--ttl",
        ttl_buf,
        "--force",
        NULL
    };

    pid_t pid = 0;
    int rc = posix_spawn(
        &pid,
        python_path,
        &actions,
        NULL,
        force ? argv_force : argv_normal,
        environ
    );
    posix_spawn_file_actions_destroy(&actions);
    close(pipefd[1]);

    if (rc != 0) {
        close(pipefd[0]);
        snprintf(out_buf, out_cap, "{\"ok\":false,\"action\":\"error\",\"error\":\"spawn_failed\",\"errno\":%d}\n", rc);
        return -1;
    }

    char raw[8192];
    size_t used = 0;
    for (;;) {
        if (used + 1 >= sizeof(raw)) break;
        ssize_t n = read(pipefd[0], raw + used, sizeof(raw) - 1 - used);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        used += (size_t)n;
    }
    raw[used] = '\0';
    close(pipefd[0]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}

    /* 取最后一行非空输出（应为 sync_helper.py 打印的 JSON） */
    while (used > 0 && (raw[used - 1] == '\n' || raw[used - 1] == '\r')) {
        raw[--used] = '\0';
    }
    char *last_line = strrchr(raw, '\n');
    const char *line = last_line ? (last_line + 1) : raw;

    if (line[0] == '{') {
        snprintf(out_buf, out_cap, "%s\n", line);
    } else {
        snprintf(out_buf, out_cap, "{\"ok\":false,\"action\":\"error\",\"error\":\"helper_exit_%d\"}\n",
                 WIFEXITED(status) ? WEXITSTATUS(status) : -1);
    }
    return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : 1;
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, handle_signal);
    signal(SIGINT, handle_signal);

    const char *home = getenv("HOME");
    if (!home || !home[0]) {
        fprintf(stderr, "HOME is not set\n");
        return 1;
    }

    char default_sock[512];
    snprintf(default_sock, sizeof(default_sock), "%s/.cache/wecom-agent/sync.sock", home);
    const char *sock_path = getenv("WECOM_SYNC_SOCKET");
    if (!sock_path || !sock_path[0]) sock_path = default_sock;

    const char *python_path = getenv("WECOM_SYNC_PYTHON");
    const char *script_path = getenv("WECOM_SYNC_SCRIPT");
    if (!python_path || !python_path[0] || !script_path || !script_path[0]) {
        fprintf(stderr, "WECOM_SYNC_PYTHON and WECOM_SYNC_SCRIPT must be set\n");
        return 1;
    }

    int ttl_sec = 180;
    const char *ttl_env = getenv("WECOM_SYNC_TTL");
    if (ttl_env && ttl_env[0]) {
        int parsed = atoi(ttl_env);
        if (parsed >= 0) ttl_sec = parsed;
    }

    if (ensure_parent_dir(sock_path) != 0) {
        perror("ensure_parent_dir");
        return 1;
    }
    unlink(sock_path);

    int srv = socket(AF_UNIX, SOCK_STREAM, 0);
    if (srv < 0) {
        perror("socket");
        return 1;
    }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "socket path too long: %s\n", sock_path);
        close(srv);
        return 1;
    }
    strncpy(addr.sun_path, sock_path, sizeof(addr.sun_path) - 1);

    umask(0177);
    if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(srv);
        return 1;
    }
    /* Restore standard private umask immediately so spawned helpers keep +x on new directories. */
    umask(0077);
    chmod(sock_path, 0600);

    struct stat bound_st;
    int has_bound_st = (lstat(sock_path, &bound_st) == 0);

    if (listen(srv, 16) < 0) {
        perror("listen");
        close(srv);
        unlink(sock_path);
        return 1;
    }

    fprintf(stderr, "[WeComSyncHelper] pid=%d listening=%s ttl=%ds\n", (int)getpid(), sock_path, ttl_sec);
    fflush(stderr);

    time_t last_ok_ts = 0;

    while (!g_stop) {
        int client = accept(srv, NULL, NULL);
        if (client < 0) {
            if (errno == EINTR) continue;
            perror("accept");
            break;
        }

        struct timeval tv;
        tv.tv_sec = 5;
        tv.tv_usec = 0;
        setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        char req[128];
        ssize_t n = read(client, req, sizeof(req) - 1);
        if (n <= 0) {
            close(client);
            continue;
        }
        req[n] = '\0';
        while (n > 0 && (req[n - 1] == '\n' || req[n - 1] == '\r' || req[n - 1] == ' ')) {
            req[--n] = '\0';
        }

        char resp[8192];
        time_t now = time(NULL);

        if (strcmp(req, "STATUS") == 0) {
            snprintf(
                resp, sizeof(resp),
                "{\"ok\":true,\"action\":\"status\",\"pid\":%d,\"ttl_sec\":%d,\"last_ok_ts\":%ld}\n",
                (int)getpid(), ttl_sec, (long)last_ok_ts
            );
            write_all(client, resp, strlen(resp));
        } else if (strcmp(req, "SYNC") == 0 || strcmp(req, "SYNC FORCE") == 0) {
            int force = (strcmp(req, "SYNC FORCE") == 0);
            if (!force && ttl_sec > 0 && last_ok_ts > 0 && now >= last_ok_ts && (now - last_ok_ts) < ttl_sec) {
                snprintf(
                    resp, sizeof(resp),
                    "{\"ok\":true,\"action\":\"skipped\",\"reason\":\"cooldown\",\"age_sec\":%ld,\"ttl_sec\":%d,\"last_sync_ts\":%ld}\n",
                    (long)(now - last_ok_ts), ttl_sec, (long)last_ok_ts
                );
                write_all(client, resp, strlen(resp));
            } else {
                int rc = run_sync_script(python_path, script_path, ttl_sec, force, resp, sizeof(resp));
                if (rc == 0) {
                    const char *ts_key = strstr(resp, "\"last_sync_ts\":");
                    if (ts_key) {
                        ts_key += strlen("\"last_sync_ts\":");
                        while (*ts_key == ' ') ts_key++;
                        long parsed_ts = strtol(ts_key, NULL, 10);
                        last_ok_ts = (parsed_ts > 0) ? (time_t)parsed_ts : time(NULL);
                    } else {
                        last_ok_ts = time(NULL);
                    }
                }
                write_all(client, resp, strlen(resp));
            }
        } else {
            snprintf(resp, sizeof(resp), "{\"ok\":false,\"action\":\"error\",\"error\":\"invalid_command\"}\n");
            write_all(client, resp, strlen(resp));
        }

        close(client);
    }

    close(srv);
    if (has_bound_st) {
        struct stat cur_st;
        if (lstat(sock_path, &cur_st) == 0 && cur_st.st_ino == bound_st.st_ino && cur_st.st_dev == bound_st.st_dev) {
            unlink(sock_path);
        }
    }
    return 0;
}
