#include <stdio.h>
#include <string.h>
#include <unistd.h>

// Deliberately no framework SDK, loader, dlopen, or agent entry point.
int main(void) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    printf("{\"ready\":true,\"pid\":%d}\n", getpid());
    char command[32];
    unsigned count = 0;
    while (fgets(command, sizeof(command), stdin)) {
        if (strcmp(command, "quit\n") == 0) return 0;
        if (strcmp(command, "ping\n") == 0)
            printf("{\"pid\":%d,\"heartbeat\":%u}\n", getpid(), ++count);
    }
    return 0;
}
