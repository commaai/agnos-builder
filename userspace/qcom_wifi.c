/*
 * The Wi-Fi firmware runs on the modem subsystem, and needs these services from Linux.
 * They're over the kernel's IPC router, see net/qrtr and include/uapi/linux/qrtr.h.
 *
 * This replaces Qualcomm's blobs:
 *   rmt_storage: reads and writes the modem's storage partitions for it
 *   tftp_server: sends the modem the Wi-Fi firmware, wlanmdsp.mbn
 */
#include <arpa/inet.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <glob.h>
#include <linux/qrtr.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

static int ipc_socket(void) {
  int fd = socket(AF_QIPCRTR, SOCK_DGRAM, 0);
  if (fd < 0) err(1, "socket");
  return fd;
}

static int ipc_serve(uint32_t service, uint32_t instance) {
  int fd = ipc_socket();
  struct sockaddr_qrtr ns;  // the kernel's name service, on our node
  if (getsockname(fd, (void *)&ns, &(socklen_t){sizeof(ns)}) < 0) err(1, "getsockname");
  ns.sq_port = QRTR_PORT_CTRL;
  struct qrtr_ctrl_pkt pkt = {.cmd = QRTR_TYPE_NEW_SERVER, .server = {.service = service, .instance = instance}};
  if (sendto(fd, &pkt, sizeof(pkt), 0, (void *)&ns, sizeof(ns)) < 0) err(1, "publish");
  return fd;
}

// The timeout is in ms, or -1 for none
static ssize_t ipc_recv(int fd, void *buf, size_t size, struct sockaddr_qrtr *from, int timeout) {
  ssize_t n;
  do {
    errno = ETIMEDOUT;
    if (poll(&(struct pollfd){.fd = fd, .events = POLLIN}, 1, timeout) <= 0) return -1;
    n = recvfrom(fd, buf, size, 0, (void *)from, &(socklen_t){sizeof(*from)});
  } while (n >= 0 && from->sq_port == QRTR_PORT_CTRL);  // the name service tells servers about clients that left
  return n;
}

// *** QMI: a header, then a list of TLVs with a type byte and a 16 bit length ***

enum { REQUEST = 0, RESPONSE = 2 };

struct qmi { uint8_t type; uint16_t txn, id, len; uint8_t data[8192]; } __attribute__((packed));

static void *qmi_get(struct qmi *m, uint8_t type, size_t min, size_t *len) {
  for (size_t i = 0, l; i + 3 <= m->len; i += 3 + l) {
    l = m->data[i + 1] | m->data[i + 2] << 8;
    if (i + 3 + l > m->len) break;
    if (len) *len = l;
    if (m->data[i] == type && l >= min) return &m->data[i + 3];
  }
  return NULL;
}

static void qmi_put(struct qmi *m, uint8_t type, const void *val, uint16_t len) {
  memcpy(&m->data[m->len], &(struct { uint8_t t; uint16_t l; } __attribute__((packed))){type, len}, 3);
  memcpy(&m->data[m->len + 3], val, len);
  m->len += 3 + len;
}

// Answer requests forever. The handler adds to the response, and returns if it worked.
__attribute__((noreturn)) static void qmi_serve(int fd, bool (*handle)(struct qmi *, struct qmi *)) {
  while (true) {
    struct qmi req, resp = {.type = RESPONSE};
    struct sockaddr_qrtr from;
    ssize_t n = ipc_recv(fd, &req, sizeof(req), &from, -1);
    if (n < 0) err(1, "recv");
    if (n < 7 || n != 7 + req.len || req.type != REQUEST) continue;
    resp.txn = req.txn;
    resp.id = req.id;
    qmi_put(&resp, 2, (uint16_t[]){0, 0}, 4);
    if (!handle(&req, &resp)) memcpy(&resp.data[3], (uint16_t[]){1, 3}, 4);
    if (sendto(fd, &resp, 7 + resp.len, 0, (void *)&from, sizeof(from)) < 0) warn("send");
  }
}

// *** rmtfs: the modem's storage, through shared memory. From https://github.com/linux-msm/rmtfs ***

static const char *const parts[][2] = {
  {"/boot/modem_fs1", "modemst1"}, {"/boot/modem_fs2", "modemst2"}, {"/boot/modem_fsc", "fsc"}, {"/boot/modem_fsg", "fsg"},
};
static int part_fds[4];
static int rmtfs_fd;  // the parent has this too, so it's there before the modem boots and when we start again
static uint8_t *mem;
static uint64_t mem_addr, mem_size;

static uint64_t mem_read(const char *file) {
  char path[64], buf[32] = "";
  snprintf(path, sizeof(path), "/sys/class/rmtfs/qcom_rmtfs_mem1/%s", file);
  int fd = open(path, O_RDONLY);
  if (fd < 0 || read(fd, buf, sizeof(buf) - 1) <= 0) err(1, "%s", path);
  close(fd);
  return strtoull(buf, NULL, 16);
}

static bool rmtfs_handle(struct qmi *req, struct qmi *resp) {
  size_t len;
  uint8_t *arg = qmi_get(req, 1, 1, &len);
  if (!arg) return false;
  if (req->id == 1) {  // open
    for (uint32_t i = 0; i < 4; i++) {
      if (strlen(parts[i][0]) != len || memcmp(parts[i][0], arg, len) != 0) continue;
      qmi_put(resp, 0x10, &i, sizeof(i));
      return true;
    }
    return false;
  }
  if (req->id == 4) qmi_put(resp, 0x10, &mem_addr, sizeof(mem_addr));  // everyone shares the whole buffer
  if (req->id == 5) qmi_put(resp, 0x10, &(uint8_t){0}, 1);             // no errors
  if (req->id != 3) return true;

  // read or write: the direction, then a count and that many of these
  struct { uint32_t sector, offset, sectors; } e;
  uint8_t *is_write = qmi_get(req, 2, 1, NULL), *iov = qmi_get(req, 3, 1, &len);
  if (arg[0] >= 4 || !is_write || !iov || len < 1 + iov[0] * sizeof(e)) return false;
  for (int i = 0; i < iov[0]; i++) {
    memcpy(&e, &iov[1 + i * sizeof(e)], sizeof(e));
    uint64_t size = e.sectors * 512ULL, pos = e.sector * 512ULL;
    // it's from the start of the memory, but could be a physical address
    uint64_t offset = e.offset >= mem_addr ? e.offset - mem_addr : e.offset;
    if (offset > mem_size || size > mem_size - offset) return false;
    int fd = part_fds[arg[0]];
    ssize_t n = *is_write ? pwrite(fd, mem + offset, size, pos) : pread(fd, mem + offset, size, pos);
    if (n != (ssize_t)size) return false;
  }
  return true;
}

static void rmtfs(void) {
  mem_addr = mem_read("phys_addr");
  mem_size = mem_read("size");
  int fd = open("/dev/qcom_rmtfs_mem1", O_RDWR);
  mem = mmap(NULL, mem_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  if (mem == MAP_FAILED) err(1, "/dev/qcom_rmtfs_mem1");
  for (int i = 0; i < 4; i++) {
    char path[64];
    snprintf(path, sizeof(path), "/dev/disk/by-partlabel/%s", parts[i][1]);
    part_fds[i] = open(path, O_RDWR | O_SYNC);  // a write has to be on disk before the modem is told it's done
    if (part_fds[i] < 0) err(1, "%s", path);
  }
  qmi_serve(rmtfs_fd, rmtfs_handle);
}

// *** TFTP: the modem loads the Wi-Fi firmware with this. From https://github.com/linux-msm/tqftpserv ***

#define WLAN_FW "/firmware/image/wlanmdsp.mbn"

// ms. The modem answers within 20. If something got lost it starts over when we give up
#define TFTP_TIMEOUT 1000

enum { WRQ = 2, DATA = 3, ACK = 4, ERROR = 5, OACK = 6 };

// Returns if it worked, or the other end has to be told
static bool tftp_send(int fd, int file, char *req, char *end) {
  static struct { uint16_t op, block; char data[65464]; } p;
  char *name = req + 2 + strlen(req + 2) + 1, *out = (char *)&p.block;
  name += strlen(name) + 1;  // the mode

  struct stat st;
  bool is_write = req[1] == WRQ;
  if (fstat(file, &st) < 0 || (!is_write && !strstr(req + 2, "/wlanmdsp.mbn"))) return false;

  // reply with the options we use
  long blksize = 512, wsize = 1, rsize = st.st_size, seek = 0;
  for (char *val; name < end && (val = name + strlen(name) + 1) < end; name = val + strlen(val) + 1) {
    long v = atol(val);
    if (v < 0 || v > INT32_MAX) continue;
    if (!strcmp(name, "blksize") && v > 0 && v <= (long)sizeof(p.data)) blksize = v;
    else if (!strcmp(name, "wsize") && v > 0) wsize = v;
    else if (!strcmp(name, "rsize")) rsize = v;
    else if (!strcmp(name, "seek")) seek = v;
    else if (!strcmp(name, "tsize")) v = st.st_size;
    else if (strcmp(name, "timeoutms")) continue;
    out += sprintf(out, "%s%c%ld", name, 0, v) + 1;
  }
  p.op = htons(OACK);
  if (send(fd, &p, out - (char *)&p, 0) < 0) return false;
  if (seek > st.st_size) seek = st.st_size;
  if (rsize > st.st_size - seek) rsize = st.st_size - seek;

  struct sockaddr_qrtr from;
  // it writes a file to see if we work, but never reads it
  for (ssize_t n = 4 + blksize; is_write && n == 4 + blksize;) {
    if ((n = ipc_recv(fd, &p, sizeof(p), &from, TFTP_TIMEOUT)) < 4) return false;
    p.op = htons(ACK);
    if (send(fd, &p, 4, 0) < 0) return false;
  }

  // the last block is the one that isn't full
  long last = rsize / blksize + 1, acked = 0;
  while (!is_write && acked < last) {
    if (ipc_recv(fd, &p, sizeof(p), &from, TFTP_TIMEOUT) < 4) return false;
    if (p.op != htons(ACK)) break;  // it only wanted the size
    uint16_t more = ntohs(p.block) - acked;
    if (more > wsize) continue;  // an old one
    acked += more;
    for (long i = acked; i < last && i < acked + wsize; i++) {
      long len = rsize - i * blksize < blksize ? rsize - i * blksize : blksize;
      p.op = htons(DATA);
      p.block = htons(i + 1);
      if (pread(file, p.data, len, seek + i * blksize) != len || send(fd, &p, 4 + len, 0) < 0) return false;
    }
  }
  return true;
}

// The parent has this too. If we die, the modem only tries again if the service never went away.
static int tftp_fd;

static void tftp(void) {
  while (true) {
    char req[1024] = {0};  // zeros after it, to end the strings
    struct sockaddr_qrtr from;
    ssize_t n = ipc_recv(tftp_fd, req, sizeof(req) - 2, &from, -1);
    if (n < 0) err(1, "tftp");
    int conn = ipc_socket(), file = open(WLAN_FW, O_RDONLY);
    if (connect(conn, (void *)&from, sizeof(from)) == 0 && !tftp_send(conn, file, req, req + n)) {
      printf("failed: %s\n", req + 2);
      send(conn, "\0\5\0\1", 5, MSG_DONTWAIT);
    }
    close(file);
    close(conn);
  }
}

// *** main ***

static void (*const jobs[])(void) = {rmtfs, tftp};
static int modem_fd = -1;

static pid_t start(int i) {
  pid_t parent = getpid(), pid = fork();
  if (pid < 0) err(1, "fork");
  if (pid > 0) return pid;
  signal(SIGTERM, SIG_IGN);  // the modem needs us until the parent has stopped it
  prctl(PR_SET_PDEATHSIG, SIGKILL);
  if (getppid() != parent) exit(1);  // it died before that
  jobs[i]();
  exit(1);
}

static void stop(int sig) {
  (void)sig;
  // The kernel counts starts, and there's one more for each time we crashed. This fails once the modem is off
  while (write(modem_fd, "stop", 4) > 0);
  _exit(0);
}

int main(void) {
  setlinebuf(stdout);
  glob_t g;
  if (glob("/sys/devices/platform/soc@0/4080000.remoteproc/remoteproc/*/state", 0, NULL, &g) != 0) errx(1, "no modem");
  if ((modem_fd = open(g.gl_pathv[0], O_WRONLY)) < 0) err(1, "%s", g.gl_pathv[0]);
  rmtfs_fd = ipc_serve(14, 1);
  tftp_fd = ipc_serve(4096, 1);

  pid_t pids[2];
  for (int i = 0; i < 2; i++) pids[i] = start(i);
  // Without the jobs, a stop of the modem can freeze the device
  signal(SIGTERM, stop);
  if (write(modem_fd, "start", 5) < 0) err(1, "can't start the modem");
  for (pid_t pid; (pid = wait(NULL)) > 0;) {
    for (int i = 0; i < 2; i++) {
      if (pids[i] != pid) continue;
      pids[i] = start(i);
      sleep(1);
    }
  }
}
