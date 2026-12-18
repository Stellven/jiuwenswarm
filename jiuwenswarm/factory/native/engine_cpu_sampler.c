#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <link.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>

enum { sample_limit = 262144, map_limit = 1024 * 1024, thread_limit = 1024 };
static _Atomic unsigned int sample_count;
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "sampler signal handler requires lock-free counters");
static int sample_fd = -1, maps_fd = -1;
static unsigned int interval_us = 5000;
static size_t map_bytes;

struct sample {
    uint64_t timestamp_ns, pc;
    uint32_t tid, overruns;
};

_Static_assert(sizeof(struct sample) == 24, "unexpected CPU sample size");

static uint64_t monotonic_ns(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0)
        return 0;
    return (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
}

static void take_sample(int signum, siginfo_t *info, void *context)
{
    (void)signum;
    if (info->si_code != SI_TIMER || info->si_value.sival_ptr != &sample_fd)
        return;
    if (atomic_load_explicit(&sample_count, memory_order_relaxed) >= sample_limit ||
        atomic_fetch_add_explicit(&sample_count, 1, memory_order_relaxed) >= sample_limit)
        return;

    int saved_errno = errno;
    const ucontext_t *interrupted = context;
#if defined(__x86_64__)
    uintptr_t pc = interrupted->uc_mcontext.gregs[REG_RIP];
#elif defined(__aarch64__)
    uintptr_t pc = interrupted->uc_mcontext.pc;
#else
#error "Unsupported Linux CPU sampling architecture"
#endif
    struct sample record = {
        .timestamp_ns = monotonic_ns(),
        .pc = pc,
        .tid = (uint32_t)syscall(SYS_gettid),
        .overruns = info->si_overrun > 0 ? (uint32_t)info->si_overrun : 0,
    };
    // One O_APPEND write keeps records from different sampled threads contiguous.
    // The file is in the worker's private tmpfs.
    if (write(sample_fd, &record, sizeof(record)) != sizeof(record))
        atomic_store_explicit(&sample_count, sample_limit, memory_order_relaxed);
    errno = saved_errno;
}

static uint64_t map_generation_adds = UINT64_MAX, map_generation_subs = UINT64_MAX;

static void write_map(const char *line, size_t length)
{
    if (map_bytes + length <= map_limit && write(maps_fd, line, length) == (ssize_t)length)
        map_bytes += length;
    else
        map_bytes = map_limit;
}

static int executable_ranges(struct dl_phdr_info *info, size_t size, void *new_snapshot)
{
    (void)size;
    bool *started = new_snapshot;
    if (!*started) {
        if (map_generation_adds == info->dlpi_adds && map_generation_subs == info->dlpi_subs)
            return 1;
        map_generation_adds = info->dlpi_adds;
        map_generation_subs = info->dlpi_subs;
        *started = true;
        char header[48];
        int length = snprintf(header, sizeof(header), "snapshot %" PRIu64 "\n", monotonic_ns());
        write_map(header, (size_t)length);
    }
    char raw_path[PATH_MAX], canonical[PATH_MAX];
    const char *path = info->dlpi_name;
    if (!*path) {
        ssize_t length = readlink("/proc/self/exe", raw_path, sizeof(raw_path) - 1);
        if (length < 0 || (size_t)length == sizeof(raw_path) - 1)
            return 0;
        raw_path[length] = '\0';
        path = raw_path;
    }
    if (realpath(path, canonical) == NULL)
        return 0;
    for (size_t index = 0; index < info->dlpi_phnum; index++) {
        const ElfW(Phdr) *segment = &info->dlpi_phdr[index];
        if (segment->p_type != PT_LOAD || !(segment->p_flags & PF_X))
            continue;
        uint64_t start = info->dlpi_addr + segment->p_vaddr;
        char line[PATH_MAX + 64];
        int length = snprintf(line, sizeof(line), "%" PRIx64 " %" PRIx64 " %" PRIx64 " %s\n",
                              start, start + segment->p_memsz, (uint64_t)info->dlpi_addr, canonical);
        if (length > 0 && (size_t)length < sizeof(line))
            write_map(line, (size_t)length);
    }
    return 0;
}

struct profiled_thread {
    pid_t tid;
    timer_t timer;
    bool seen;
};

static bool arm_timer(pid_t tid, timer_t *timer)
{
    // Linux CPUCLOCK_SCHED | CPUCLOCK_PERTHREAD_MASK on a thread in this
    // process. Build the same clock ID as pthread_getcpuclockid from its TID.
    clockid_t clock = (clockid_t)((~(unsigned int)tid << 3) | 6);
    struct sigevent event = {
        .sigev_notify = SIGEV_THREAD_ID,
        .sigev_signo = SIGPROF,
        .sigev_value.sival_ptr = &sample_fd,
        ._sigev_un._tid = tid,
    };
    if (timer_create(clock, &event, timer) < 0)
        return false;
    long ns = (long)interval_us * 1000;
    struct itimerspec frequency = {
        .it_interval = { .tv_nsec = ns },
        .it_value = { .tv_nsec = ns / 2 + ((long)tid * 104729) % (ns / 2) },
    };
    if (timer_settime(*timer, 0, &frequency, NULL) == 0)
        return true;
    timer_delete(*timer);
    return false;
}

static void *observe_threads(void *unused)
{
    (void)unused;
    struct profiled_thread threads[thread_limit];
    size_t count = 0;
    pid_t observer = (pid_t)syscall(SYS_gettid);
    while (atomic_load_explicit(&sample_count, memory_order_relaxed) < sample_limit) {
        if (map_bytes < map_limit) {
            bool snapshot = false;
            dl_iterate_phdr(executable_ranges, &snapshot);
            if (snapshot)
                write_map("end\n", 4);
        }
        DIR *tasks = opendir("/proc/self/task");
        if (tasks == NULL)
            break;
        for (size_t index = 0; index < count; index++)
            threads[index].seen = false;
        struct dirent *entry;
        while ((entry = readdir(tasks)) != NULL) {
            char *end;
            long value = strtol(entry->d_name, &end, 10);
            if (*end != '\0' || value <= 0 || value > INT_MAX || value == observer)
                continue;
            pid_t tid = (pid_t)value;
            size_t index = 0;
            while (index < count && threads[index].tid != tid)
                index++;
            if (index < count) {
                threads[index].seen = true;
            } else if (count < thread_limit && arm_timer(tid, &threads[count].timer)) {
                threads[count].tid = tid;
                threads[count++].seen = true;
            }
        }
        closedir(tasks);
        for (size_t index = 0; index < count;) {
            if (threads[index].seen) {
                index++;
            } else {
                timer_delete(threads[index].timer);
                threads[index] = threads[--count];
            }
        }
        struct timespec delay = { .tv_nsec = 50000000 };
        nanosleep(&delay, NULL);
    }
    for (size_t index = 0; index < count; index++)
        timer_delete(threads[index].timer);
    return NULL;
}

static int new_profile_file(const char *base, const char *suffix)
{
    char path[PATH_MAX];
    int length = snprintf(path, sizeof(path), "%s.%s", base, suffix);
    if (length < 0 || (size_t)length >= sizeof(path))
        return -1;
    return open(path, O_WRONLY | O_CREAT | O_EXCL | O_APPEND | O_CLOEXEC | O_NOFOLLOW, 0600);
}

__attribute__((constructor))
static void start_cpu_sampler(void)
{
    const char *base = getenv("AI4R_CPU_PROFILE");
    if (base == NULL || *base != '/')
        return;

    struct sigaction previous;
    if (sigaction(SIGPROF, NULL, &previous) != 0 || previous.sa_handler != SIG_DFL)
        return;
    const char *configured = getenv("AI4R_CPU_PROFILE_INTERVAL_US");
    if (configured != NULL) {
        char *end;
        long value = strtol(configured, &end, 10);
        if (*end != '\0' || value < 1000 || value > 100000)
            return;
        interval_us = (unsigned int)value;
    }
    maps_fd = new_profile_file(base, "maps");
    sample_fd = new_profile_file(base, "samples");
    if (maps_fd < 0 || sample_fd < 0)
        return;
    struct {
        char magic[8];
        uint32_t interval, limit;
    } header = { "AI4RCPU1", interval_us, sample_limit };
    if (write(sample_fd, &header, sizeof(header)) != sizeof(header))
        return;

    struct sigaction handler = { .sa_sigaction = take_sample, .sa_flags = SA_SIGINFO | SA_RESTART };
    sigemptyset(&handler.sa_mask);
    if (sigaction(SIGPROF, &handler, NULL) != 0)
        return;
    pthread_t thread;
    if (pthread_create(&thread, NULL, observe_threads, NULL) == 0) {
        // The preload library and descriptors have process lifetime.
        pthread_detach(thread);
    } else {
        sigaction(SIGPROF, &previous, NULL);
    }
}
