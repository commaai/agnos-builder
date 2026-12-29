// rsyslog_hangs: exits with 0 if rsyslogd hangs, see services.sh
// The probe is an empty message, rsyslog ignores those. A busy one takes and reads it in time, a hung one doesn't.
#include <errno.h>
#include <linux/sockios.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

int main(void) {
  struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = "/dev/log"};
  struct timeval timeout = {.tv_sec = 10};
  int fd = socket(AF_UNIX, SOCK_DGRAM, 0);
  setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
  if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) return 1;
  if (send(fd, "", 0, 0) != 0) return errno != EAGAIN;

  for (int i = 0; i < 300; i++) {
    int unread;  // what's sent and not read yet
    if (ioctl(fd, SIOCOUTQ, &unread) != 0 || unread == 0) return 1;
    usleep(100000);
  }
  return 0;
}
