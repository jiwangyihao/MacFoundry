#include "AccessibilityCLI.hpp"
#include <cstdlib>
#include <initializer_list>
#include <iostream>
#include <string>
#include <vector>

namespace {
unsigned checks;
void check(bool ok, const char *label) {
    ++checks;
    if (!ok) { std::cerr << "accessibility CLI: failed: " << label << '\n'; std::exit(1); }
}
std::string contents(FILE *stream) {
    std::rewind(stream);
    char buffer[2048];
    return std::string(buffer, std::fread(buffer, 1, sizeof(buffer), stream));
}
struct Result {
    std::optional<int> code;
    std::vector<bool> requests;
    std::string output, error;
};
Result run(std::initializer_list<const char *> args, bool ordinaryUser = true, bool granted = false) {
    std::vector<const char *> argv(args);
    FILE *out = std::tmpfile(), *err = std::tmpfile();
    if (!out || !err) std::exit(1);
    Result result;
    result.code = observer_cli::control(static_cast<int>(argv.size()), argv.data(), ordinaryUser,
        [&](bool request) { result.requests.push_back(request); return granted; }, out, err);
    result.output = contents(out); result.error = contents(err);
    std::fclose(out); std::fclose(err);
    return result;
}
}

int main(int argc, char **argv) {
    // Expose the production help renderer, never a synthetic permission result.
    if (argc != 1) return observer_cli::control(argc, argv, true, [](bool) -> bool { std::abort(); }).value_or(2);
    for (const auto& args : {std::vector<const char *>{"space-observer"},
                             std::vector<const char *>{"space-observer", "--bundle", "com.macfoundry.p0.fixture"}}) {
        FILE *out = std::tmpfile(), *err = std::tmpfile();
        unsigned calls = 0;
        auto code = observer_cli::control(static_cast<int>(args.size()), args.data(), true,
                                         [&](bool) { ++calls; return false; }, out, err);
        check(!code, "ordinary observation remains in the background path");
        check(calls == 0, "background launch never invokes the explicit permission API");
        check(contents(out).empty() && contents(err).empty(), "background protocol has no control-command output");
        std::fclose(out); std::fclose(err);
    }
    for (bool request : {false, true}) {
        const char *flag = request ? "--request-accessibility" : "--check-accessibility";
        for (bool granted : {false, true}) {
            auto result = run({"space-observer", flag}, true, granted);
            check(result.code == (granted ? 0 : 3), "a request is not itself permission success");
            check(result.requests.size() == 1 && result.requests[0] == request, "only explicit request opts into a system prompt");
            check(result.error.empty(), "valid permission commands do not print argument errors");
        }
        auto root = run({"space-observer", flag}, false, true);
        check(root.code == 2, "permission commands refuse root");
        check(root.requests.empty(), "root never invokes or requests AX permission");
    }
    auto help = run({"space-observer", "--help"});
    check(help.code == 0 && help.error.empty(), "help succeeds on stdout");
    check(help.requests.empty(), "help never requests permission");
    check(help.output.find("--request-accessibility") != std::string::npos &&
          help.output.find("--check-accessibility") != std::string::npos &&
          help.output.find("Requesting is not a grant") != std::string::npos, "help documents both modes and asynchronous permission semantics");
    for (const char *extra : {"--help", "--request-accessibility"}) {
        auto invalid = run({"space-observer", "--request-accessibility", extra});
        check(invalid.code == 2 && !invalid.error.empty(), "malformed request reports argument failure");
        check(invalid.requests.empty(), "malformed request cannot trigger a prompt");
    }
    for (const auto& invalid : {run({"space-observer", "--bundle", ""}), run({"space-observer", "--unknown"})}) {
        check(invalid.code == 2 && !invalid.error.empty(), "invalid observer arguments report failure");
        check(invalid.requests.empty(), "invalid observer arguments cannot trigger a prompt");
    }
    std::cout << "accessibility_cli.cpp: " << checks << " checks passed\n";
}
