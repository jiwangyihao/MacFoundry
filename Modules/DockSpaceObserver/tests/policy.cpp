#include "SlotPolicy.hpp"

#include <cstdlib>
#include <iostream>
#include <string_view>

using namespace slots;
namespace {
constexpr Window normal{42, Kind::normal}, mini{42, Kind::minimized}, opaque{42, Kind::unknown};
Instance app(std::initializer_list<Window> windows = {}, uint64_t instance = 1) {
    return {"fixture", instance, true, windows};
}
Instance blocked(uint64_t instance = 1) { return {"fixture", instance, false, {}}; }
unsigned checks;
void check(bool ok, const char *label) {
    ++checks;
    if (!ok) { std::cerr << "policy: failed: " << label << '\n'; std::exit(1); }
}
struct Driver {
    Policy p;
    std::vector<Result> out;
    void apply(const char *label, std::vector<Instance> instances, Decision d, const char *why) {
        check(p.apply(p.generation(), instances, out) && out.size() == 1 &&
              out[0].bundle == instances[0].bundle && out[0].decision == d &&
              std::string_view(out[0].reason) == why, label);
    }
};
constexpr Decision show = Decision::show, hide = Decision::hide, unknown = Decision::unknown;
constexpr auto cold = "minimized_home_unknown";
constexpr auto local = "normal_on_current_desktop";
constexpr auto home = "minimized_on_known_home";
constexpr auto away = "minimized_on_other_desktop";
constexpr auto zero = "no_current_windows";
constexpr auto gap = "window_census_unreadable";
constexpr auto scope = "desktop_unavailable_or_unsupported";

void transitions() {
    Driver t;
    t.apply("uninitialized scope", {app()}, unknown, scope);
    auto first = t.p.enter(101);
    t.apply("cold minimized", {app({mini})}, unknown, cold);
    t.apply("restored", {app({normal})}, show, local);
    t.apply("confirmed minimized", {app({mini})}, show, home);
    auto other = t.p.enter(202);
    check(!t.p.apply(first, {}, t.out), "stale census refused");
    check(t.out.size() == 1 && t.out[0].decision == show && std::string_view(t.out[0].reason) == home,
          "stale census left output intact");
    t.apply("known away survived stale empty census", {app({mini})}, hide, away);
    t.p.enter(101);
    check(!t.p.apply(first, {blocked()}, t.out), "ABA refused stale same-desktop unreadable");
    check(!t.p.apply(other, {app({normal})}, t.out), "refused stale other-desktop normal");
    t.apply("home survived ABA and stale mutations", {app({mini})}, show, home);
    t.p.enter(202);
    t.apply("restored on different desktop", {app({normal})}, show, local);
    t.apply("new home established", {app({mini})}, show, home);
    t.p.enter(101);
    t.apply("old home no longer positive", {app({mini})}, hide, away);
    t.p.enter(0);
    t.apply("known mini in unsupported scope", {app({mini})}, unknown, scope);
    t.apply("empty in unsupported scope", {app()}, unknown, scope);
    t.apply("normal in unsupported scope", {app({normal})}, unknown, scope);
    t.p.enter(101);
    t.apply("unsupported interval broke continuity", {app({mini})}, unknown, cold);
}
void gapsAndLifetime() {
    Driver t;
    t.p.enter(101);
    t.apply("initial normal", {app({normal})}, show, local);
    t.p.enter(202); t.p.enter(101);
    t.apply("tentative home not carried over ABA", {app({mini})}, unknown, cold);
    t.apply("normal before stall", {app({normal})}, show, local);
    t.apply("unreadable living instance", {blocked()}, unknown, gap);
    t.apply("mini after an unreadable observation", {app({mini})}, unknown, cold);
    t.apply("normal before disappearance", {app({normal})}, show, local);
    t.apply("empty current census but still running", {app()}, hide, zero);
    t.apply("mini after absence not a proven transition", {app({mini})}, unknown, cold);
    t.apply("normal before attribute failure", {app({normal})}, show, local);
    t.apply("unknown window or minimization evidence alone", {app({opaque})}, unknown, "window_kind_or_minimization_unconfirmed");
    t.apply("attribute failure breaks tentative evidence", {app({mini})}, unknown, cold);
    t.apply("normal before termination", {app({normal})}, show, local);
    t.apply("mini before termination", {app({mini})}, show, home);
    check(t.p.apply(t.p.generation(), {}, t.out) && t.out.empty(), "terminated group retired");
    t.apply("reused numeric process/window key", {app({mini})}, unknown, cold);
    t.apply("replacement normal", {app({normal})}, show, local);
    t.apply("same numeric keys different bundle", {{"different", 1, true, {mini}}}, unknown, cold);
}
void grouping() {
    Driver t;
    t.p.enter(101);
    t.apply("same key different process not same window", {app({normal}, 1), app({mini}, 2)}, show, local);
    t.apply("first process empty, second still cold", {app({}, 1), app({mini}, 2)}, unknown, cold);
    t.apply("positive dominates unreadable", {blocked(1), app({normal}, 2)}, show, local);
    t.apply("confirm second instance home", {app({}, 1), app({mini}, 2)}, show, home);
    t.p.enter(202);
    t.apply("away plus unknown is uncertain", {app({mini}, 2), blocked(1)}, unknown, gap);
    t.apply("away plus zero is determinate", {app({mini}, 2), app({}, 1)}, hide, away);
    t.apply("known normal dominates unknown same instance", {app({opaque, {23, Kind::normal}})}, show, local);
    auto named = app(); named.bundle = "another"; named.instance = 3;
    check(t.p.apply(t.p.generation(), {app({normal}), named}, t.out) && t.out.size() == 2 &&
          t.out[0].bundle == "another" && t.out[0].decision == hide &&
          t.out[1].bundle == "fixture" && t.out[1].decision == show, "independent bundle decisions");
}
}
int main() {
    transitions(); gapsAndLifetime(); grouping();
    std::cout << "policy.cpp: " << checks << " checks passed\n";
}
