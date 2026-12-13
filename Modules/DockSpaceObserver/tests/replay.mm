#import <Foundation/Foundation.h>
#include "SlotPolicy.hpp"

#include <cstdio>
#include <fstream>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

using slots::Decision;
using slots::Instance;
using slots::Kind;
using slots::Policy;
using slots::Result;

namespace {
void require(bool condition, const std::string& why) {
    if (!condition) throw std::runtime_error(why);
}
uint64_t number(id value) {
    require([value isKindOfClass:NSNumber.class] && [value longLongValue] >= 0, "missing/invalid number");
    return [value unsignedLongLongValue];
}
std::string text(id value) {
    require([value isKindOfClass:NSString.class] && [value length] > 0, "missing/empty string");
    return [value UTF8String];
}
Decision oracle(id value) {
    if (value == NSNull.null) return Decision::unknown;
    const auto n = number(value);
    require(n <= 1, "invalid recorded slot count");
    return n == 1 ? Decision::show : Decision::hide;
}
NSArray<NSDictionary *> *cases(const std::string& path) {
    std::ifstream source(path);
    require(source.is_open(), "cannot open " + path);
    NSMutableArray *rows = [NSMutableArray array];
    std::string line;
    while (std::getline(source, line)) {
        NSData *data = [NSData dataWithBytes:line.data() length:line.size()];
        NSError *error = nil;
        id row = [NSJSONSerialization JSONObjectWithData:data options:0 error:&error];
        require(!error && [row isKindOfClass:NSDictionary.class], "invalid JSON object in " + path);
        if (row[@"case"]) [rows addObject:row];
    }
    require(source.eof(), "read error in " + path);
    return rows;
}

// These fixed A/B labels are the experiment driver's independently controlled
// desktop, NOT a live Space API. In particular persistedActiveID lagged switches.
struct Replay {
    Policy policy;
    uint64_t desktop{};
    std::vector<Result> out;
    void enter(const std::string& label) {
        require(label == "A" || label == "B", "unsupported replay label");
        uint64_t next = label == "A" ? 1 : 2;
        if (desktop != next) policy.enter(desktop = next);
    }
    Decision apply(const std::string& label, const std::vector<Instance>& sample, Decision expected) {
        require(policy.apply(policy.generation(), sample, out), label + ": unexpected stale scan");
        require(!sample.empty() && out.size() == 1 && out[0].bundle == sample.front().bundle,
                label + ": expected one application group");
        require(out[0].decision == expected, label + ": unexpected decision: " + out[0].reason);
        return out[0].decision;
    }
};

// AX logged counts, not AX object handles. Anonymous observations get fresh
// occurrence IDs so they cannot accidentally transfer learned home across rows.
struct Counts {
    uint64_t nextAnonymous = uint64_t{1} << 63;
    Instance read(NSDictionary *ax, std::string bundle, uint64_t singleKey = 0) {
        Instance instance{std::move(bundle), number(ax[@"pid"]), ax[@"unknown"] == nil, {}};
        if (!instance.readable) {
            require(ax[@"axError"] != nil && ax[@"windows"] == nil, "malformed unreadable instance");
            return instance;
        }
        uint64_t count = number(ax[@"windows"]), minimized = number(ax[@"minimized"]);
        require(minimized <= count && (!singleKey || count == 1), "invalid singleton/count");
        for (uint64_t i = 0; i < count; ++i)
            instance.windows.push_back({singleKey ? singleKey : nextAnonymous++,
                                        i < minimized ? Kind::minimized : Kind::normal});
        return instance;
    }
};

void current(NSArray<NSDictionary *> *rows) {
    Replay replay;
    Counts counts;
    for (NSDictionary *row in rows) {
        replay.enter(text(row[@"desktop"]));
        NSDictionary *ax = row[@"ax"], *fixture = row[@"windows"];
        // Exactly one fixture window and one AX window: their association is
        // unambiguous. With multiple fixture windows the AX observations here
        // are all normal/empty, so anonymous occurrences suffice. No title join.
        require([fixture isKindOfClass:NSDictionary.class], "missing fixture window census");
        uint64_t key = 0;
        if (fixture.count == 1 && number(ax[@"windows"]) == 1)
            key = number(fixture.allValues.firstObject[@"id"]);
        auto instance = counts.read(ax, text(ax[@"bundleID"]), key);
        replay.apply(text(row[@"case"]), {instance}, oracle(row[@"expectedSlots"]));
    }
}

void failures(NSArray<NSDictionary *> *rows) {
    // Registration metadata for this bounded fixture run. Its cold unreadable
    // AX rows omit bundleID; the same recorded PIDs provide it on readable rows.
    std::map<uint64_t, std::string> bundles;
    for (NSDictionary *row in rows) for (NSDictionary *ax in row[@"instances"]) {
        if (!ax[@"bundleID"]) continue;
        auto [it, added] = bundles.emplace(number(ax[@"pid"]), text(ax[@"bundleID"]));
        require(added || it->second == text(ax[@"bundleID"]), "fixture PID changed bundle");
    }
    Replay replay, countsOnly;
    replay.enter("A"); countsOnly.enter("A"); // one ordinary desktop for this fixture
    Counts counts;
    Decision effective = Decision::unknown;
    uint64_t soleKey = 0, solePID = 0;
    for (NSDictionary *row in rows) {
        const auto label = text(row[@"case"]);
        std::vector<Instance> instances;
        for (NSDictionary *ax in row[@"instances"])
            instances.push_back(counts.read(ax, bundles.at(number(ax[@"pid"]))));
        // The old fixture's command transcript explicitly minimized the sole
        // remaining window after close_one. That action supplies *test-only*
        // continuity. Counts alone would (and must) leave this mini unknown.
        auto expected = oracle(row[@"proposed"]);
        const bool minimizedLast = label == "minimize_last";
        countsOnly.apply(label + " counts only", instances, minimizedLast ? Decision::unknown : expected);
        if (minimizedLast) {
            require(soleKey && instances.size() == 1 && instances[0].instance == solePID &&
                    instances[0].windows.size() == 1 && instances[0].windows[0].kind == Kind::minimized,
                    "missing sole-window minimize transition");
            instances[0].windows[0].key = soleKey;
        }
        soleKey = 0;
        if (label == "close_one") {
            require(instances.size() == 1 && instances[0].windows.size() == 1 &&
                    instances[0].windows[0].kind == Kind::normal, "not a sole normal window");
            soleKey = instances[0].windows[0].key;
            solePID = instances[0].instance;
        }
        Decision d = replay.apply(label, instances, expected);
        if (d != Decision::unknown) effective = d;
        require(effective == oracle(row[@"projectedSlots"]), label + ": held projection mismatch");
    }
}

void cross(NSArray<NSDictionary *> *rows) {
    Replay replay;
    Counts counts;
    for (NSDictionary *row in rows) {
        const std::string label = text(row[@"case"]);
        // This earlier trace encoded the driver's desktop only in its case prefix.
        require(label.size() >= 2 && label[1] == '_', "missing desktop prefix");
        replay.enter(label.substr(0, 1));
        NSDictionary *ax = row[@"ax"], *fixture = row[@"app"];
        require(number(ax[@"windows"]) <= 1, "cross fixture is not a singleton");
        uint64_t key = number(ax[@"windows"]) ? number(fixture[@"windowID"]) : 0;
        auto instance = counts.read(ax, text(ax[@"bundleID"]), key);
        // Only the oracle sees the cooperating app's local/away status.
        bool local = number(fixture[@"open"]) && number(fixture[@"onActiveSpace"]);
        replay.apply(label, {instance}, local ? Decision::show : Decision::hide);
    }
}
}

int main(int argc, char **argv) {
    @autoreleasepool {
        try {
            require(argc <= 2, "usage: replay [fixture-directory]");
            std::string dir = argc == 2 ? argv[1] : "tests/data";
            struct Source { const char *name; unsigned count; void (*run)(NSArray<NSDictionary *> *); };
            for (auto s : {Source{"current.jsonl", 17, current}, Source{"failures.jsonl", 13, failures},
                           Source{"cross.jsonl", 6, cross}}) {
                auto rows = cases(dir + "/" + s.name);
                require(rows.count == s.count, std::string(s.name) + ": incomplete case set");
                s.run(rows);
                std::printf("%s: %u cases passed\n", s.name, s.count);
            }
        } catch (const std::exception& error) {
            std::fprintf(stderr, "replay: %s\n", error.what());
            return 1;
        }
    }
    return 0;
}
