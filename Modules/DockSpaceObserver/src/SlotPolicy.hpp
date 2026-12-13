#pragma once
#include <cstdint>
#include <map>
#include <string>
#include <unordered_map>
#include <vector>

namespace slots {
enum class Kind { normal, minimized, unknown };
enum class Decision { unknown, hide, show };
struct Window { uint64_t key; Kind kind; }; // Session-local AX object identity, not a title.
struct Instance { std::string bundle; uint64_t instance; bool readable; std::vector<Window> windows; };
struct Result { std::string bundle; Decision decision; const char *reason; };

class Policy {
public:
    // Invalidates outstanding scans even when a switch returns to the same Space.
    uint64_t enter(uint64_t space);
    uint64_t generation() const { return generation_; }
    // Full census. Unreadable living instances must be included. False means stale, with no mutations.
    bool apply(uint64_t generation, const std::vector<Instance>& instances, std::vector<Result>& out);
private:
    struct Evidence { uint64_t space, generation, lastScan; bool confirmedMini; };
    struct History {
        std::string bundle;
        uint64_t lastScan{};
        std::unordered_map<uint64_t, Evidence> windows;
    };
    // Strongest finding wins within a bundle: positive > uncertain > negative.
    enum class Finding { empty, away, coldMini, unknownKind, unreadable, localMini, normal };
    struct Group { uint64_t lastScan{}; Finding strongest{}; };
    std::unordered_map<uint64_t, History> history_;
    std::map<std::string, Group> groups_;
    uint64_t scan_{0};
    uint64_t generation_{0};
    uint64_t space_{0}; // 0 = no independently validated current desktop
};
}
