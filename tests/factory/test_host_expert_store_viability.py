from tests.factory.test_checkpoint_reader_viability import CAPSULES, replay


def test_host_expert_store_viability(tmp_path):
    replay(tmp_path, "host_expert_store", ['allocation_fallback', 'host_budget_source', 'host_budget_limits', 'oversize_miss', 'teardown_allocation'])


def test_variable_size_pinned_full_is_atomic():
    from jiuwenswarm.factory.ccs.host_expert_store.helpers.replay_policy import Store
    store = Store(100, 20, pinned=[(0, 1)])
    assert store.touch(0, 0, 20) == "admitted"
    assert store.touch(0, 1, 70) == "admitted"
    saved = list(store.resident)
    assert store.touch(1, 4, 40) == "pinned-full"
    assert store.touch(1, 5, 110) == "oversize"
    assert list(store.resident) == saved
    assert store.touch(0, 0, 20) == "hit"
    assert store.bytes() == 90
    assert store.stats()["evictions"] == 0


def test_backend_free_removal_alone_still_leaves_uncapped_host_budget(tmp_path):
    from tests.factory.test_checkpoint_reader_viability import candidate, verify
    cc = "host_expert_store"
    tree = candidate(tmp_path, cc)
    unit = tree / "src/llama-host-expert-store.cpp"
    text = unit.read_text()
    start = text.index("    size_t free =")
    end = text.index("#if defined(__linux__)", start)
    unit.write_text(text[:start] + "    size_t free = SIZE_MAX;\n" + text[end:])
    rows = {r["name"]: r for r in verify(tree, cc)["checks"]}
    assert rows["host_budget_source"]["status"] == "pass"
    assert rows["host_budget_limits"]["status"] == "fail"


def test_advice_uses_native_linux_call_and_propagates_failure(tmp_path):
    import subprocess

    # Use link wrapping to observe the primitive and inject ENOMEM without changing real pages.
    unit = CAPSULES / "host_expert_store/samples/advise_ranges.cpp"
    source = tmp_path / "advice.cpp"
    source.write_text(f'#include "{unit}"\n' + r"""
#include <cerrno>
static int observed;
extern "C" int __wrap_madvise(void *, size_t, int advice) {
    observed = advice;
    errno = ENOMEM;
    return -1;
}
int main() {
    const auto page = sysconf(_SC_PAGESIZE);
    auto * base = mmap(nullptr, page, PROT_READ, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (base == MAP_FAILED) return 2;
    const auto result = advise_range(base, page, 0, page, MADV_DONTNEED);
    return result || observed != MADV_DONTNEED || errno != ENOMEM;
}
""")
    binary = tmp_path / "advice"
    subprocess.run(["g++", "-std=c++17", source, "-Wl,--wrap=madvise", "-o", binary], check=True)
    subprocess.run([binary], check=True)
