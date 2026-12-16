// MPL-2.0. CLI control paths shared with the platform-independent branch tests.
#pragma once
#include <cstdio>
#include <cstring>
#include <optional>

namespace observer_cli {
inline constexpr char usage[] =
    "Usage: space-observer [--bundle BUNDLE_ID] | --check-accessibility | --request-accessibility | --help\n"
    "  --check-accessibility    Report current AX permission without prompting.\n"
    "  --request-accessibility Explicit user action: request the standard macOS AX permission prompt.\n"
    "                          Never used by the background observer. Requesting is not a grant.\n"
    "  Permission commands exit 0 if authorized, 3 if not authorized, or 2 for root/invalid arguments.\n";

template <typename Query>
std::optional<int> control(int argc, const char *const argv[], bool ordinaryUser, Query query,
                           FILE *output = stdout, FILE *error = stderr) {
    if (argc == 1 || (argc == 3 && !std::strcmp(argv[1], "--bundle") && *argv[2])) return std::nullopt;
    if (argc == 2 && !std::strcmp(argv[1], "--help")) {
        std::fputs(usage, output);
        return 0;
    }
    if (argc == 2) {
        const bool request = !std::strcmp(argv[1], "--request-accessibility");
        if (request || !std::strcmp(argv[1], "--check-accessibility")) {
            if (!ordinaryUser) return 2;
            return query(request) ? 0 : 3;
        }
    }
    std::fputs(usage, error);
    return 2;
}
} // namespace observer_cli
