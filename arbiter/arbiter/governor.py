"""Keeps Unmanic inside the profile's limits.

`decide()` is a pure function (easy to test): given the readings, the
workers and what Arbiter did before, it returns the actions to take now.

Order of escalation when a limit is crossed:
  1. no new tasks: idle worker slots are removed (busy workers keep going)
  2. after `over_grace_seconds`: pause the newest busy worker, one at a time
  3. VRAM still over for `vram_terminate_after_seconds` with workers paused:
     terminate the newest paused worker (pausing keeps its VRAM); its file is
     queued again later
When every reading is `calm_margin` points under its limit for
`calm_seconds`, it undoes this one step at a time: resume the oldest worker
it paused, then add slots back up to `max_workers`.

A worker stays in `paused` until Unmanic itself shows it no longer paused,
so a resume or terminate that fails is tried again instead of forgotten
(forgetting left workers paused for good: nothing would ever resume them).
"""
from dataclasses import dataclass, field


@dataclass
class GovState:
    over_since: float = None
    vram_over_since: float = None
    calm_since: float = None
    last_action: float = 0.0
    paused: set = field(default_factory=set)      # worker ids Arbiter paused
    note: str = ""


def readings_over(m, lim):
    """Which limits are crossed, e.g. ['cpu', 'vram']."""
    out = []
    if m.get("cpu") is not None and m["cpu"] > lim["cpu_percent"]:
        out.append("cpu")
    if m.get("gpu") is not None and m["gpu"] > lim["gpu_percent"]:
        out.append("gpu")
    if m.get("vram") is not None and m["vram"] > lim["vram_percent"]:
        out.append("vram")
    return out


def readings_calm(m, lim):
    margin = lim["calm_margin"]
    checks = [("cpu", "cpu_percent"), ("gpu", "gpu_percent"), ("vram", "vram_percent")]
    return all(m.get(k) is None or m[k] < lim[l] - margin for k, l in checks)


def decide(now, m, workers, slots, st, lim):
    """Returns a list of actions: ('slots', n) | ('pause', id) | ('resume', id) | ('terminate', id)."""
    acts = []
    maxw = lim["max_workers"]
    st.paused &= {w["id"] for w in workers if w.get("paused")}   # forget workers resumed by hand
    busy = sorted((w for w in workers if not w.get("idle") and not w.get("paused")),
                  key=lambda w: float(w.get("start_time") or 0))
    ours = sorted((w for w in workers if w["id"] in st.paused),
                  key=lambda w: float(w.get("start_time") or 0))
    nonidle = sum(1 for w in workers if not w.get("idle"))

    if slots > maxw:
        acts.append(("slots", maxw))
        slots = maxw

    over = readings_over(m, lim)
    if over:
        st.calm_since = None
        if st.over_since is None:
            st.over_since = now
        if "vram" not in over:
            st.vram_over_since = None
        elif st.vram_over_since is None:
            st.vram_over_since = now
        st.note = "over limit: " + ", ".join(over)
        if slots > nonidle:
            acts.append(("slots", nonidle))
        if busy and now - st.over_since >= lim["over_grace_seconds"] \
                and now - st.last_action >= lim["over_grace_seconds"]:
            newest = busy[-1]["id"]
            acts.append(("pause", newest))
            st.paused.add(newest)
            st.last_action = now
        elif not busy and ours and "vram" in over and st.vram_over_since is not None \
                and now - st.vram_over_since >= lim["vram_terminate_after_seconds"] \
                and now - st.last_action >= lim["over_grace_seconds"]:
            victim = ours[-1]["id"]
            acts.append(("terminate", victim))
            st.last_action = now
        return acts

    st.over_since = None
    st.vram_over_since = None
    if not readings_calm(m, lim):
        st.calm_since = None
        st.note = "near limit: holding"
        return acts
    if st.calm_since is None:
        st.calm_since = now
    st.note = "within limits"
    if now - st.calm_since >= lim["calm_seconds"] and now - st.last_action >= lim["calm_seconds"]:
        if ours:
            acts.append(("resume", ours[0]["id"]))
            st.last_action = now
        elif slots < maxw:
            acts.append(("slots", slots + 1))
            st.last_action = now
    return acts


def scanning_allowed(m, lim):
    """The scanner works only while the server has room to spare."""
    return not readings_over(m, lim) and readings_calm(m, lim)
