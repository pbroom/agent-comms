"""(Ownership C3-2c-a) A stand-in for a dispatched run's one-shot headless CLI: no model, no network. Its prompt (the
last argument) is a list of words, done in order:
- `out TEXT` / `err TEXT`: TEXT and a newline on stdout / stderr (flushed: the run log's order is the writes' order);
- `sleep S`: sleeps S seconds;
- `stdin`: writes what it reads from stdin (a dispatched run's is closed: nothing) as `stdin:<n bytes>`;
- `member PATH`: starts a member of its own process group that IGNORES SIGTERM and lives until the file PATH exists
  (at most 60 seconds) or a SIGKILL ends it; the member writes its pid to `PATH.pid`, and appends the wall-clock time of
  each SIGTERM it gets to `PATH.term`;
- `ignore-term PATH`: from here a SIGTERM does not end this process (its time appended to PATH);
- `hold PATH`: waits until the file PATH exists (at most 120 seconds);
- `exit N`: exits with code N (else 0 at the end).
"""
import os
import signal
import subprocess
import sys
import time

MEMBER = ("import os, signal, sys, time\n"
          "path = sys.argv[1]\n"
          "signal.signal(signal.SIGTERM, lambda *_: open(path + '.term', 'a').write(f'{time.time()}\\n'))\n"
          "open(path + '.pid', 'w').write(str(os.getpid()))\n"
          "end = time.time() + 60\n"
          "while not os.path.exists(path) and time.time() < end:\n"
          "    time.sleep(0.02)\n")


def main(words: list[str]) -> int:
    i = 0
    while i < len(words):
        w = words[i]
        arg = words[i + 1] if i + 1 < len(words) else ""
        if w == "out":
            sys.stdout.write(arg + "\n")
            sys.stdout.flush()
        elif w == "err":
            sys.stderr.write(arg + "\n")
            sys.stderr.flush()
        elif w == "sleep":
            time.sleep(float(arg))
        elif w == "stdin":
            sys.stdout.write(f"stdin:{len(sys.stdin.buffer.read())}\n")
            sys.stdout.flush()
            i -= 1
        elif w == "member":
            subprocess.Popen([sys.executable, "-c", MEMBER, arg], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            end = time.time() + 10
            while not os.path.exists(arg + ".pid") and time.time() < end:
                time.sleep(0.01)
        elif w == "ignore-term":
            signal.signal(signal.SIGTERM, lambda *_, p=arg: open(p, "a").write(f"{time.time()}\n"))
        elif w == "hold":
            end = time.time() + 120
            while not os.path.exists(arg) and time.time() < end:
                time.sleep(0.02)
        elif w == "exit":
            return int(arg)
        i += 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[-1].split()))
