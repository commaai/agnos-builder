/*
 * The Wi-Fi firmware runs on the modem subsystem, and needs these services from Linux.
 * They're over the kernel's IPC router, see net/ipc_router and include/uapi/linux/msm_ipc.h.
 *
 * This replaces Qualcomm's blobs:
 *   rmt_storage: reads and writes the modem's storage partitions for it
 *   pdmappersvc: tells the kernel which part of the modem runs Wi-Fi, so it can watch for restarts
 *   tftp_server: sends the modem the Wi-Fi firmware, wlanmdsp.mbn
 *   cnss_daemon: sends the Wi-Fi firmware the board data for this device's antennas
 */
#include <arpa/inet.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define AF_MSM_IPC 27
#define IPC_LOOKUP_SERVER _IOWR(0xC3, 2, struct ipc_addr)
#define IPC_BIND_CONTROL_PORT _IOR(0xC3, 4, unsigned int)
#define IPC_CONFIG_SEC_RULES _IOR(0xC3, 5, uint32_t[4])

// a service and instance (type 1), or a node and port (type 2)
struct ipc_addr { uint32_t family, type, a, b, reserved; };

static int ipc_socket(void) {
  int fd = socket(AF_MSM_IPC, SOCK_DGRAM, 0);
  if (fd < 0) err(1, "socket");
  // A modem that crashes may never take what we send. 5 seconds: the router takes this in jiffies as ms, and those are 10 ms
  setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &(struct timeval){.tv_sec = 50}, sizeof(struct timeval));
  return fd;
}

static int ipc_serve(uint32_t service, uint32_t instance) {
  int fd = ipc_socket();
  if (bind(fd, (void *)&(struct ipc_addr){AF_MSM_IPC, 1, service, instance, 0}, sizeof(struct ipc_addr)) < 0) err(1, "bind");
  return fd;
}

// The timeout is in ms, or -1 for none. Only poll() notices that the other end is gone.
static ssize_t ipc_recv(int fd, void *buf, size_t size, struct ipc_addr *from, int timeout) {
  ssize_t n;
  do {
    struct pollfd p = {.fd = fd, .events = POLLIN};
    errno = ETIMEDOUT;
    if (poll(&p, 1, timeout) <= 0) return -1;
    errno = ECONNRESET;
    if (!(p.revents & POLLIN)) return -1;
    // the router's notice that a slow client can take more comes out empty, if the address is asked for
    n = recvfrom(fd, buf, size, 0, (void *)from, &(socklen_t){sizeof(*from)});
  } while (n == 0);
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
    struct ipc_addr from;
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

static uint64_t uio_read(const char *file) {
  char path[64], buf[32] = "";
  snprintf(path, sizeof(path), "/sys/class/uio/uio0/%s", file);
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
  mem_addr = uio_read("maps/map0/addr");
  mem_size = uio_read("maps/map0/size");
  int uio = open("/dev/uio0", O_RDWR | O_SYNC);
  mem = mmap(NULL, mem_size, PROT_READ | PROT_WRITE, MAP_SHARED, uio, 0);
  if (mem == MAP_FAILED) err(1, "/dev/uio0");
  for (int i = 0; i < 4; i++) {
    char path[64];
    snprintf(path, sizeof(path), "/dev/block/bootdevice/by-name/%s", parts[i][1]);
    part_fds[i] = open(path, O_RDWR | O_SYNC);  // a write has to be on disk before the modem is told it's done
    if (part_fds[i] < 0) err(1, "%s", path);
  }
  qmi_serve(rmtfs_fd, rmtfs_handle);
}

// *** service locator: which protection domain to watch for restarts. From https://github.com/linux-msm/pd-mapper ***

static const struct { const char *service, *domain; uint32_t instance; } domains[] = {
  {"avs/audio", "msm/adsp/audio_pd", 74},
  {"kernel/elf_loader", "msm/modem/wlan_pd", 180},
  {"wlan/fw", "msm/modem/wlan_pd", 180},
};

static bool locator_handle(struct qmi *req, struct qmi *resp) {
  size_t len;
  char *name = qmi_get(req, 1, 1, &len);
  if (req->id != 0x21 || !name) return false;
  uint16_t count = 0;
  uint8_t list[64] = {0};  // a count, then a length prefixed name, the instance, and 5 unused bytes
  size_t size = 1;
  for (int i = 0; i < 3; i++) {
    if (strlen(domains[i].service) != len || memcmp(domains[i].service, name, len) != 0) continue;
    list[0] = count = 1;
    list[1] = strlen(domains[i].domain);
    memcpy(&list[2], domains[i].domain, list[1]);
    memcpy(&list[2 + list[1]], &domains[i].instance, 4);
    size = 2 + list[1] + 4 + 5;
  }
  qmi_put(resp, 0x10, &count, 2);
  qmi_put(resp, 0x11, &(uint16_t){1}, 2);
  qmi_put(resp, 0x12, list, size);
  return true;
}

static void locator(void) { qmi_serve(ipc_serve(0x40, 0x101), locator_handle); }

// *** TFTP: the modem loads the Wi-Fi firmware with this. From https://github.com/linux-msm/tqftpserv ***

#define WLAN_FW "/firmware/image/wlanmdsp.mbn"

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
  send(fd, &p, out - (char *)&p, 0);
  if (seek > st.st_size) seek = st.st_size;
  if (rsize > st.st_size - seek) rsize = st.st_size - seek;

  struct ipc_addr from;
  // it writes a file to see if we work, but never reads it
  for (ssize_t n = 4 + blksize; is_write && n == 4 + blksize;) {
    if ((n = ipc_recv(fd, &p, sizeof(p), &from, 5000)) < 4) return false;
    p.op = htons(ACK);
    send(fd, &p, 4, 0);
  }

  // the last block is the one that isn't full
  long last = rsize / blksize + 1, acked = 0;
  while (!is_write && acked < last) {
    if (ipc_recv(fd, &p, sizeof(p), &from, 5000) < 4) return false;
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
    struct ipc_addr from;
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

// *** WLFW: the Wi-Fi board data. From the kernel's drivers/soc/qcom/wlan_firmware_service_v01.h ***

enum { RESTART_MODEM = 2 };  // exit code
static bool wlfw_ready;  // the driver has given the firmware memory

static void wlfw_recv(int fd, struct qmi *m) {
  struct ipc_addr from;
  ssize_t n = ipc_recv(fd, m, sizeof(*m), &from, 10000);
  if (n < 7 || n != 7 + m->len) err(1, "wlfw");
  if (m->id == 0x2b) wlfw_ready = true;
}

static uint16_t wlfw_request(int fd, struct qmi *m) {
  static uint16_t txn;
  uint16_t want = m->txn = ++txn;
  if (send(fd, m, 7 + m->len, 0) < 0) err(1, "wlfw");
  do {
    wlfw_recv(fd, m);
  } while (m->type != RESPONSE || m->txn != want);
  uint16_t *result = qmi_get(m, 2, 4, NULL);
  return result ? result[1] : 1;
}

static void wlfw_setup(uint32_t node, uint32_t port) {
  // comma 3X and four have different antennas
  int som_id;
  char path[64];
  static uint8_t bdf[256 * 1024];
  FILE *f = fopen("/sys/devices/platform/vendor/vendor:gpio-som-id/som_id", "r");
  if (!f || fscanf(f, "%d", &som_id) != 1) err(1, "som_id");
  fclose(f);
  snprintf(path, sizeof(path), "/usr/comma/wlan/bdwlan.b%02x", som_id);
  if (!(f = fopen(path, "r"))) err(1, "%s", path);
  uint32_t size = fread(bdf, 1, sizeof(bdf), f);
  if (size == 0 || ferror(f)) errx(1, "can't read %s", path);
  fclose(f);

  int fd = ipc_socket();
  if (connect(fd, (void *)&(struct ipc_addr){AF_MSM_IPC, 2, node, port, 0}, sizeof(struct ipc_addr)) < 0) err(1, "wlfw");

  // wait until the driver has given it memory, or our requests make it reject the driver's
  wlfw_ready = false;
  struct qmi m = {.id = 0x20};  // register for indications
  qmi_put(&m, 0x13, &(uint8_t){1}, 1);
  qmi_put(&m, 0x15, &(uint32_t){0x434d4d41}, 4);  // any client ID but the driver's
  wlfw_request(fd, &m);
  uint8_t *status = qmi_get(&m, 0x10, 8, NULL);
  if (status && (*status & 4)) wlfw_ready = true;
  while (!wlfw_ready) wlfw_recv(fd, &m);

  m = (struct qmi){.id = 0x24};  // capabilities, it answers once it's ready for the file
  uint16_t ret = wlfw_request(fd, &m);
  if (ret == 0x77) {  // the chip's clock didn't start. It needs a power cycle, and its driver does the first half at this error
    printf("no clock, restarting the modem\n");
    struct timespec up;
    clock_gettime(CLOCK_BOOTTIME, &up);
    // Not at once: the driver leaves the power on if the modem is already down.
    // And less and less often, the chip can be broken
    sleep(up.tv_sec < 480 ? 1 + up.tv_sec / 8 : 60);
    exit(RESTART_MODEM);
  }
  for (uint32_t seg = 0, pos = 0; ret == 0 && pos < size; seg++) {
    struct { uint16_t len; uint8_t data[6144]; } d = {.len = size - pos < 6144 ? size - pos : 6144};
    memcpy(d.data, bdf + pos, d.len);
    pos += d.len;
    m = (struct qmi){.id = 0x25};
    qmi_put(&m, 0x01, &(uint8_t){1}, 1);
    qmi_put(&m, 0x10, &(uint32_t){0}, 4);
    qmi_put(&m, 0x11, &size, 4);
    qmi_put(&m, 0x12, &seg, 4);
    qmi_put(&m, 0x13, &d, 2 + d.len);
    qmi_put(&m, 0x14, &(uint8_t){pos == size}, 1);
    ret = wlfw_request(fd, &m);
  }
  if (ret == 0) {  // calibrate, there are no earlier results
    m = (struct qmi){.id = 0x26};
    qmi_put(&m, 0x01, &(uint8_t){0}, 1);
    ret = wlfw_request(fd, &m);
  }
  if (ret != 0 && ret != 90) errx(1, "%s: error %d", path, ret);  // 90: it already has the file
  close(fd);
  printf("sent %s\n", path);
}

static void wlfw(void) {
  // this gets a message for every service that comes and goes
  int ctrl = ipc_socket();
  if (ioctl(ctrl, IPC_BIND_CONTROL_PORT, 0) < 0) err(1, "control port");
  for (uint32_t last = 0;;) {
    struct { uint32_t service, instance, size, found, mask, node, port, srv[2]; } s = {.service = 0x45, .size = 1};
    int fd = ipc_socket();
    ioctl(fd, IPC_LOOKUP_SERVER, &s);
    close(fd);
    if (s.port != 0 && s.port != last) wlfw_setup(s.node, s.port);
    last = s.port;
    uint32_t msg[5];
    struct ipc_addr from;
    if (ipc_recv(ctrl, msg, sizeof(msg), &from, -1) < 0) err(1, "control port");
    if (msg[0] == 5 && msg[1] == 0x45) last = 0;  // it went down, and can come back on the same port
  }
}

// *** main ***

static void (*const jobs[])(void) = {rmtfs, locator, tftp, wlfw};
static int modem_fd = -1;

static pid_t start(int i) {
  pid_t parent = getpid(), pid = fork();
  if (pid < 0) err(1, "fork");
  if (pid > 0) return pid;
  prctl(PR_SET_PDEATHSIG, SIGKILL);
  if (getppid() != parent) exit(1);  // it died before that
  close(modem_fd);
  jobs[i]();
  exit(1);
}

int main(void) {
  setlinebuf(stdout);
  // Nothing can be sent until security rules are set. We have none, but closing the socket still counts.
  int fd = ipc_socket();
  ioctl(fd, IPC_CONFIG_SEC_RULES, (uint32_t[4]){0});
  close(fd);
  rmtfs_fd = ipc_serve(14, 1);
  tftp_fd = ipc_serve(4096, 1);

  pid_t pids[4];
  for (int i = 0; i < 4; i++) pids[i] = start(i);
  // This boots the modem, and closing it shuts it down. That needs the jobs: if they're gone it takes 10 s, not 0.5.
  // When we end, the kernel closes our files before it kills them.
  // https://github.com/commaai/agnos-kernel-sdm845/blob/8b0e4d289b246a5cc1b0484b25a3f9f8d4772544/drivers/soc/qcom/subsystem_restart.c#L1215-L1251
  if ((modem_fd = open("/dev/subsys_modem", O_RDONLY)) < 0) err(1, "/dev/subsys_modem");
  int status;
  for (pid_t pid; (pid = wait(&status)) > 0;) {
    if (WIFEXITED(status) && WEXITSTATUS(status) == RESTART_MODEM) return 1;  // runit starts us again
    for (int i = 0; i < 4; i++) {
      if (pids[i] != pid) continue;
      sleep(1);
      pids[i] = start(i);
    }
  }
}
