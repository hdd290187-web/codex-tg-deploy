# Measure local service overhead

[简体中文](performance.zh-CN.md) · [Project home](../README.md)

How much CPU and memory do the Python services use on your VPS? [The benchmark](../scripts/benchmark.py) runs the actual Deployment Center, Gateway and on-disk SQLite stores. [In-memory doubles](../tests/gateway/_commander_doubles.py) replace Telegram, model discovery and one coding engine. **The benchmark never starts an agent CLI, contacts a real bot or calls a model API.**

## Reproduce on Linux or Windows

Use a full checkout including `tests/`, with the [Center dependencies](../requirements-center.lock) already installed in an activated Python 3.10 or 3.12 virtual environment. Run from the repository root as an ordinary user.

```sh
python -IB scripts/benchmark.py --runs 3 --idle-seconds 60 --topics 3 > benchmark.json
```

Each round starts fresh interpreters in sequence, using temporary homes, workspaces, keys and databases. The OS assigns temporary `127.0.0.1` ports. Temporary state is removed on exit. Use the JSON only after exit code 0. It contains `environment`, `parameters`, individual `samples` and a `summary` with minimum, median and maximum. For a smoke test use `--runs 1 --idle-seconds 1 --topics 2`.

## What the numbers cover

- **Cold start** begins at process launch. The Center must serve its login form with HTTP 200. The Gateway must enter simulated long polling and pass `/health`. This includes temporary template signing and the probes. OS caches are left intact.
- **Idle CPU** is 100 × process CPU time / elapsed time. Each measurement covers one service and its in-process test code. A zero can mean clock granularity. Try `--idle-seconds 60` for a longer observation. RSS is current Linux resident memory (`/proc/self/statm`) or Windows working set, sampled before and after idle.
- **Task time** starts at encrypted inbox admission. One private message runs first, then one batch in separate Topics of a bound group. A barrier holds simulated turns until all have entered. `all_started_ms` measures this delay. `elapsed_ms` includes a notification to the waiting inbox worker, progress cards, simulated replies and scheduler completion. `rss_at_barrier_mib` is a snapshot. It does not measure peak RAM or model throughput.
- **Recovery** starts a fresh Gateway from a live SQLite snapshot with one running and one queued task. The script resubmits every update ID and checks task states and actual engine calls. This tests restart logic without cutting power.

## Measurements from 18 December 2026

These measurements used 4.0.0 candidate code with event-driven inbox dispatch. Both runs used three rounds with 60 idle seconds per service. The Gateway wakes when a batch arrives and also checks for missed work on a timer. Times are medians across fresh processes. Ranges in parentheses show the minimum and maximum.

| Metric | Windows Center | Windows Gateway | Ubuntu Center | Ubuntu Gateway |
| --- | ---: | ---: | ---: | ---: |
| Ready (ms) | 2188 (2012–2261) | 900 (855–1041) | 4758 (4433–4840) | 2925 (2766–3224) |
| Idle CPU (% of a core) | 0.078 (0.026–0.156) | 0.052 (0–0.156) | 0.742 (0.728–0.908) | 0.259 (0.223–0.260) |
| Memory after idle (MiB) | 72.02 (71.67–72.11) | 48.83 (48.47–50.02) | 65.77 (65.27–65.99) | 44.04 (43.97–44.07) |

| Gateway scenario | Windows (ms) | Ubuntu (ms) |
| --- | ---: | ---: |
| One private message | 233 (216–287) | 499 (480–569) |
| Three Topics, entire batch | 666 (636–711) | 1475 (1410–1703) |

- **Windows** ran on Windows 11 x64 build 26100, AMD Ryzen 9 7945HX, 32 logical CPUs and 16,065 MiB visible RAM, Python 3.12.10 and SQLite 3.49.1.
- **Ubuntu** ran on the same host under QEMU TCG software emulation, Ubuntu 22.04.5 x86-64, 3 virtual CPUs and 1,738 MiB visible RAM, Python 3.10.12 and SQLite 3.37.2. Only the loopback interface was available. Emulated CPU time is sensitive to other host activity. It does not predict native VPS performance.

The three turns overlapped in every round. In each recovery check, six duplicate update IDs inserted zero new rows. The claimed task became `INTERRUPTED` with zero replays. The queued task ran once, reached `DONE` and left the queue empty.

**Measure on the intended VPS before sizing it.** Put `TMPDIR` on the intended SQLite filesystem. Record CPU and memory quotas as well as reported hardware. Budget separately for the OS, real agent processes, projects, testing tools and caches. The optional Center can run on another machine or be omitted entirely.
