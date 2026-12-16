#include "SlotPolicy.hpp"

#include <algorithm>

namespace slots {
namespace {
template<class Table> void discardAbsent(Table& table, uint64_t scan) {
    for (auto it = table.begin(); it != table.end();) {
        if (it->second.lastScan != scan) it = table.erase(it);
        else ++it;
    }
}
}

uint64_t Policy::enter(uint64_t space) {
    space_ = space;
    if (!space_) history_.clear(); // Unsupported scope breaks continuity of observations.
    return ++generation_;
}

bool Policy::apply(uint64_t generation, const std::vector<Instance>& instances,
                   std::vector<Result>& out) {
    if (generation != generation_) return false; // Including A -> B -> A.
    ++scan_;
    for (const Instance& instance : instances) {
        Group& group = groups_[instance.bundle];
        if (group.lastScan != scan_) group = {scan_, Finding::empty};
        if (!space_) continue;

        History& h = history_[instance.instance];
        if (h.bundle != instance.bundle) {
            h.windows.clear();
            h.bundle = instance.bundle;
        }
        h.lastScan = scan_;
        if (!instance.readable) {
            // The instance is still alive. A restore/move/re-minimize could go unseen.
            h.windows.clear();
            group.strongest = std::max(group.strongest, Finding::unreadable);
            continue;
        }
        for (const Window& window : instance.windows) {
            Finding finding = Finding::unknownKind;
            if (window.kind == Kind::normal) {
                h.windows.insert_or_assign(window.key, Evidence{space_, generation_, scan_, false});
                finding = Finding::normal;
            } else if (window.kind == Kind::minimized) {
                auto it = h.windows.find(window.key);
                if (it != h.windows.end() && (it->second.confirmedMini ||
                                             it->second.generation == generation_)) {
                    Evidence& e = it->second;
                    e.confirmedMini = true;
                    e.lastScan = scan_;
                    finding = e.space == space_ ? Finding::localMini : Finding::away;
                } else {
                    finding = Finding::coldMini;
                }
            }
            group.strongest = std::max(group.strongest, finding);
        }
        // A missing or unknown-kind window breaks its evidence chain. Absence here
        // is a current-census observation, not a declaration that the process died.
        discardAbsent(h.windows, scan_);
    }
    // Only omission of an instance from the *full process census* retires its history.
    discardAbsent(history_, scan_);
    discardAbsent(groups_, scan_);
    out.resize(groups_.size());
    size_t index = 0;
    for (const auto& [bundle, group] : groups_) {
        Result& result = out[index++];
        result.bundle = bundle;
        result.decision = Decision::unknown;
        if (!space_) {
            result.reason = "desktop_unavailable_or_unsupported";
            continue;
        }
        switch (group.strongest) {
        case Finding::normal:
            result.decision = Decision::show; result.reason = "normal_on_current_desktop"; break;
        case Finding::localMini:
            result.decision = Decision::show; result.reason = "minimized_on_known_home"; break;
        case Finding::unreadable: result.reason = "window_census_unreadable"; break;
        case Finding::unknownKind: result.reason = "window_kind_or_minimization_unconfirmed"; break;
        case Finding::coldMini: result.reason = "minimized_home_unknown"; break;
        case Finding::away:
            result.decision = Decision::hide; result.reason = "minimized_on_other_desktop"; break;
        case Finding::empty:
            result.decision = Decision::hide; result.reason = "no_current_windows"; break;
        }
    }
    return true;
}
}
