"""The scheduler as a pure function.

schedule(inp) -> out. No I/O, no clock reads: `now`, leases, machine measurements, holds, usage blocks,
learned peaks and learned durations all come in through `inp`, so every incident is a unit-test fixture.

inp = {
  "now": float,
  "cfg": loaded config dict (see config.py),
  "leases": [lease dict, ...],        # any state; terminal ones are only read for `after` chains
  "machines": {name: {"reachable": bool, "unreach_note": str, "cap_mem": GB, "used_gb": GB (whole machine),
                      "measured": {lease_id: GB}, "disks": {gate_key: free GB}, "ext_gpus_busy": [names],
                      "gpu_vram_gb": {gpu_name: GB}, "psi": {"some10": %, "full10": %}|None,
                      "occupancy": {"slots": {name: count}, "worktrees_locked": [paths]}}},
  "holds": {name: [{"kind": "game|manual|window", "reason": str, "blocks_resume": bool}]},
  "usage": {"claude_blocked_until": ts|None, "claude_note": str, "codex": {"primary_pct", "secondary_pct"}},
  "peaks": {kind: GB},                # legacy flat peak map (still respected)
  "learned": {                        # hierarchical time-decayed peaks & durations
      "by_sig": {(machine, kind, sig): (gb, count)},
      "by_mk": {(machine, kind): (gb, count)},
      "dur_by_sig": {(machine, kind, sig): (min, count)},
      "dur_by_mk": {(machine, kind): (min, count)},
  },
}
out = {"grants": [{"id", "op": "launch|relaunch_resume", ...}], "resumes": [id], "waiting": {id: reason},
       "fail": {id: reason}, "expire": [id], "expire_why": {id: reason}, "cpu_rebalance": {id: cpu},
       "ledger": {machine: {...}}}
"""
import math

from .config import cpu_cap as resolve_cpu_cap
from .util import fmt_dur, fmt_time, lease_num, norm_path

ACTIVE = ("granted", "running", "paused_suspended", "stopping")
CANDIDATE = ("queued", "paused_stopped")
TERMINAL = ("done", "failed", "cancelled", "expired", "lost")
EPS = 1e-6


NO_SUCH_LEASE_S = 24 * 3600


def _weighted_quantile(pairs, q, now=None, halflife_s=0.0):
    """Weighted quantile over [(val, ts|None), ...]. Plain nearest-rank when timestamps/halflife are absent."""
    if not pairs:
        return None
    if now is None or not halflife_s or halflife_s <= 0 or any(ts is None for _, ts in pairs):
        vals = sorted(v for v, _ in pairs)
        return vals[max(0, math.ceil(q * len(vals)) - 1)]
    items = []
    for v, ts in pairs:
        age = max(0.0, now - ts)
        w = 0.5 ** (age / halflife_s)
        items.append((v, w))
    items.sort(key=lambda x: x[0])
    total_w = sum(w for _, w in items)
    target = q * total_w
    acc = 0.0
    for v, w in items:
        acc += w
        if acc >= target - EPS:
            return v
    return items[-1][0]


def learned_peak(samples, cfg_sched, now=None):
    """Weighted p90 of the last N measured peaks x mult, with optional age cutoff & exponential decay.
    `samples` accepts either plain floats [1.2, 2.3] or (val, ts) tuples."""
    max_age_s = (cfg_sched.get("peak_max_age_days") or 0) * 86400.0
    halflife_s = (cfg_sched.get("peak_halflife_days") or 0) * 86400.0
    pairs = []
    for x in samples:
        if isinstance(x, (tuple, list)):
            val, ts = float(x[0]), x[1]
        else:
            val, ts = float(x), None
        if val <= 0:
            continue
        if now is not None and ts is not None and max_age_s > 0 and (now - ts) > max_age_s:
            continue
        pairs.append((val, ts))
    pairs = pairs[-cfg_sched["peak_samples"]:]
    if len(pairs) < cfg_sched["peak_min_samples"]:
        return None
    p90 = _weighted_quantile(pairs, 0.9, now=now, halflife_s=halflife_s)
    return round(p90 * cfg_sched["peak_mult"], 2)


def learned_dur_min(samples, cfg_sched, now=None):
    """Weighted p80 runtime in minutes x dur_mult from recent (dur_s, ts) samples."""
    max_age_s = (cfg_sched.get("peak_max_age_days") or 0) * 86400.0
    halflife_s = (cfg_sched.get("peak_halflife_days") or 0) * 86400.0
    n_keep = cfg_sched.get("dur_samples", 12)
    min_n = cfg_sched.get("dur_min_samples", 3)
    mult = cfg_sched.get("dur_mult", 1.15)
    pairs = []
    for x in samples:
        if isinstance(x, (tuple, list)):
            val, ts = float(x[0]), x[1]
        else:
            val, ts = float(x), None
        if val <= 0:
            continue
        if now is not None and ts is not None and max_age_s > 0 and (now - ts) > max_age_s:
            continue
        pairs.append((val, ts))
    pairs = pairs[-n_keep:]
    if len(pairs) < min_n:
        return None
    p80_s = _weighted_quantile(pairs, 0.8, now=now, halflife_s=halflife_s)
    return round(max(0.25, (p80_s * mult) / 60.0), 2)


def eff_prio(l, now, cfg_sched):
    q = l.get("queued_at") or now
    aged = int(max(0, now - q) // (cfg_sched["aging_minutes"] * 60))
    return l["prio"] + min(cfg_sched["aging_cap"], aged)


def _res(l):
    r = l.get("res") or {}
    cpu = float(r.get("cpu") or 0)
    cpu_min = float(r.get("cpu_min") or 0)
    if cpu_min > cpu > 0:
        cpu_min = cpu
    vram_share = float(r.get("vram_share") or 0)
    gpu = r.get("gpu")
    if vram_share > 0 and not gpu:
        gpu = "any"
    return {"mem": float(r.get("mem_gb") or 0), "cpu": cpu, "cpu_min": cpu_min,
            "gpu": gpu, "vram_gb": float(r.get("vram_gb") or 0), "vram_share": vram_share,
            "slots": list(r.get("slots") or []), "worktree": r.get("worktree"),
            "claude": int(r.get("claude") or 0), "codex": int(r.get("codex") or 0)}


def _lookup_peak(l, peaks, learned, cfg_sched, machine=None):
    """-> (learned_gb|None, sample_count, source) with hierarchical (machine, kind, sig) -> (machine, kind) -> flat peaks."""
    m = machine or l.get("machine")
    k = l.get("kind")
    sig = l.get("sig")
    if learned is not None:
        by_sig = learned.get("by_sig") or {}
        by_mk = learned.get("by_mk") or {}
        if sig and (m, k, sig) in by_sig:
            gb, cnt = by_sig[(m, k, sig)]
            return gb, cnt, "sig"
        generic = set((cfg_sched or {}).get("generic_kinds") or ("script", "python", "adhoc"))
        # Catch-all generic kinds mix wildly different workloads (e.g. 0.1 GB check vs 22 GB ML run),
        # so never fall back to machine/kind aggregates that cross-poison unrelated jobs.
        if k in generic:
            return None, 0, "none"
        if (m, k) in by_mk:
            gb, cnt = by_mk[(m, k)]
            return gb, cnt, "mk"
        by_legacy = learned.get("by_legacy") or {}
        if k in by_legacy:
            gb, cnt = by_legacy[k]
            return gb, cnt, "legacy_db"
        return None, 0, "none"
    if peaks and k in peaks:
        return peaks[k], 0, "legacy"
    return None, 0, "none"


def reserve_mem(l, peaks, measured_now=0.0, learned=None, cfg_sched=None, machine=None):
    """Smart memory reservation:
    - If --mem-exact: max(declared, measured_now)
    - Hierarchical lookup: (machine, kind, sig) -> (machine, kind) -> legacy peaks[kind]
    - Upward: spikes raise the reservation immediately
    - Downward: when mem came from a static kind default and we have enough real samples, trust learned peak down to a safe floor."""
    decl = _res(l)["mem"]
    if l.get("mem_exact"):
        return round(max(decl, measured_now), 2)
    lp, cnt, src = _lookup_peak(l, peaks, learned, cfg_sched, machine=machine)
    if lp is None:
        return round(max(decl, measured_now), 2)
    if lp >= decl:
        eff = lp
    elif (l.get("mem_from_default") or l.get("mem_soft")) and lp >= 0.2 and cnt >= (cfg_sched or {}).get("peak_down_min_samples", 6):
        # Safe floor prevents bogus stub readings (like 0.07 GB) from collapsing reservations to zero
        eff = max(lp, decl * 0.25, 0.5)
    else:
        eff = decl
    return round(max(eff, measured_now), 2)


def est_min_eff(l, learned, cfg_sched, machine=None):
    """Effective runtime estimate in minutes: prefers learned duration when est_min came from kind default."""
    m = machine or l.get("machine")
    k = l.get("kind")
    sig = l.get("sig")
    raw = l.get("est_min") or cfg_sched["default_est_min"]
    if learned is not None and l.get("est_from_default"):
        dur_sig = learned.get("dur_by_sig") or {}
        dur_mk = learned.get("dur_by_mk") or {}
        if sig and (m, k, sig) in dur_sig:
            return dur_sig[(m, k, sig)][0]
        if (m, k) in dur_mk:
            return dur_mk[(m, k)][0]
    return raw


class Ledger:
    """What is reserved on one machine."""

    def __init__(self, machine, cap_mem, cpu_cap, slot_caps, unmanaged, gpus=(), gpu_vram=None, gpu_stats=None, vram_margin=0.5, case_insensitive=False):
        self.machine = machine
        self.case_insensitive = case_insensitive
        self.cap_mem = cap_mem
        self.cpu_cap = cpu_cap
        self.slot_caps = dict(slot_caps)
        self.unmanaged = unmanaged
        self.all_gpus = list(gpus)
        self.gpu_vram = dict(gpu_vram or {})
        self.gpu_stats = dict(gpu_stats or {})
        self.vram_margin = float(vram_margin or 0.0)
        self.mem = 0.0
        self.cpu = 0.0
        self.holders = []                 # (label, mem)
        self.slots = {}                   # name -> [labels]
        self.gpus = {}                    # name -> summary string (exclusive label or shared list)
        self.gpu_exclusive = {}           # name -> label
        self.gpu_shared = {}              # name -> [(label, vram_gb)]
        self.worktrees = {}               # normalised path -> label
        self.lanes = {"claude": [], "codex": []}

    def add(self, o):
        self.mem += o["mem"]
        self.cpu += o["cpu"]
        if o["mem"] > 0:
            self.holders.append((o["label"], o["mem"]))
        for s in o["slots"]:
            self.slots.setdefault(s, []).append(o["label"])
        g = o["gpu"]
        if g and g != "any":
            share = float(o.get("vram_share") or 0.0)
            if share > 0:
                self.gpu_shared.setdefault(g, []).append((o["label"], share))
                self.gpus[g] = ", ".join(f"{lbl} ({v:g}G)" for lbl, v in self.gpu_shared[g])
            else:
                self.gpu_exclusive[g] = o["label"]
                self.gpus[g] = o["label"]
        if o["worktree"]:
            self.worktrees[norm_path(o["worktree"], self.case_insensitive)] = o["label"]
        for lane in ("claude", "codex"):
            if o[lane]:
                self.lanes[lane].append(o["label"])

    @property
    def free_mem(self):
        return self.cap_mem - self.unmanaged - self.mem

    @property
    def free_cpu(self):
        return max(0.0, self.cpu_cap - self.cpu) if self.cpu_cap else 0.0


def _label(l):
    return f'{l["name"]} {l["id"]}'


def _occupant(l, peaks, measured_now, learned=None, cfg_sched=None, machine=None, gpu_override=None, cpu_override=None):
    r = _res(l)
    r["mem"] = reserve_mem(l, peaks, measured_now, learned=learned, cfg_sched=cfg_sched, machine=machine)
    if cpu_override is not None:
        r["cpu"] = float(cpu_override)
    elif l.get("cpu_alloc") and l["state"] in ACTIVE:
        r["cpu"] = float(l["cpu_alloc"])
    if gpu_override is not None:
        r["gpu"] = gpu_override
    elif l.get("gpu_assigned"):
        r["gpu"] = l["gpu_assigned"]
    r["label"] = _label(l)
    r["id"] = l["id"]
    return r


def _mem_detail(need, led):
    top = sorted(led.holders, key=lambda h: -h[1])[:3]
    parts = [f"{n} reserves {g:.1f}" for n, g in top]
    if led.unmanaged > 0.05:
        parts.append(f"unmanaged {led.unmanaged:.1f}")
    return (f"mem needs {need:.1f} GB, free after reservations {max(0.0, led.free_mem):.1f} GB"
            + (f" ({'; '.join(parts)})" if parts else ""))


def _gpu_avail_vram(g, led):
    """Live free VRAM in GB on `g`, accounting for unmanaged GPU usage (e.g. desktop/Substance Painter) + shared leases."""
    st = led.gpu_stats.get(g)
    leased = sum(v for _, v in led.gpu_shared.get(g, []))
    if st and st.get("total_gb"):
        total = float(st["total_gb"])
        live_used = float(st.get("used_gb") or 0.0)
        if g not in led.gpu_exclusive and not led.gpu_shared.get(g):
            used_eff = live_used
        else:
            base = float(st.get("baseline_used_gb", live_used))
            used_eff = max(live_used, base + leased)
        return max(0.0, total - used_eff - led.vram_margin)
    total = led.gpu_vram.get(g)
    if total is None:
        return None
    return max(0.0, float(total) - leased)


def _gpu_fits_on(g, res, led, ext_gpus):
    """Check whether `res` can be admitted onto GPU `g` -> (ok, reason|None)."""
    if g in ext_gpus:
        return False, f"gpu {g} busy (held by a process outside Bouncer)"
    if g in led.gpu_exclusive:
        return False, f"gpu {g} held by {led.gpu_exclusive[g]}"
    share = float(res.get("vram_share") or 0.0)
    vram_need = max(float(res.get("vram_gb") or 0.0), share)
    if share <= 0:
        if led.gpu_shared.get(g):
            return False, f"gpu {g} held by {led.gpus[g]}"
        if vram_need > 0:
            avail = _gpu_avail_vram(g, led)
            if avail is not None and avail + EPS < vram_need:
                return False, f"gpu {g} free vram {avail:.1f} GB < {vram_need:g} GB"
        return True, None
    avail = _gpu_avail_vram(g, led)
    if avail is not None and avail + EPS < vram_need:
        holders = f" ({led.gpus[g]})" if g in led.gpus else ""
        return False, f"gpu {g} free vram {avail:.1f} GB < {vram_need:g} GB{holders}"
    return True, None


def _eligible_gpus(res, led):
    """GPUs on `led.machine` whose total VRAM can hold `res`, ordered smallest-VRAM first to pack tightly."""
    vram_need = max(float(res.get("vram_gb") or 0.0), float(res.get("vram_share") or 0.0))
    share = float(res.get("vram_share") or 0.0)
    cands = []
    for idx, g in enumerate(led.all_gpus):
        st = led.gpu_stats.get(g)
        vg = float(st["total_gb"]) if (st and st.get("total_gb")) else led.gpu_vram.get(g)
        if vram_need > 0 and vg is not None and vg + EPS < vram_need:
            continue
        # For shared GPU jobs, prefer co-locating on an already-shared GPU with room so other GPUs stay clean for exclusive jobs
        prefer_coloc = 0 if (share > 0 and led.gpu_shared.get(g)) else 1
        cands.append((prefer_coloc, vg if vg is not None else 1e9, idx, g))
    cands.sort()
    return [g for _, _, _, g in cands]


def _pick_gpu(res, led, ext_gpus):
    """For gpu=='any', pick the best eligible GPU -> (gpu_name|None, blocker_tuple|None)."""
    elig = _eligible_gpus(res, led)
    vram_need = max(float(res.get("vram_gb") or 0.0), float(res.get("vram_share") or 0.0))
    if not elig:
        return None, ("gpu:any", f"no gpu on {led.machine} meets vram {vram_need:g} GB")
    reasons = []
    for g in elig:
        ok, why = _gpu_fits_on(g, res, led, ext_gpus)
        if ok:
            return g, None
        reasons.append(why)
    return None, ("gpu:any", f"all eligible gpus busy ({'; '.join(reasons)})")


def _elastic_cpu_plan(occs, extra_req, cpu_cap):
    """Check if `occs` (active occupants) plus `extra_req` can fit in `cpu_cap` by flexing elastic leases
    (those with 0 < cpu_min < cpu_max). Returns (alloc_for_extra, {active_id: new_cpu}) or (None, None)."""
    if not cpu_cap:
        return extra_req["cpu"], {}
    fixed = 0.0
    elastic = []
    for o in occs:
        c = o.get("cpu") or 0.0
        if c <= 0:
            continue
        cmin = o.get("cpu_min") or 0.0
        cmax = o.get("cpu_max", c)
        if 0 < cmin < cmax:
            elastic.append({"id": o["id"], "min": cmin, "max": cmax, "cur": c})
        else:
            fixed += c
    ex_max = extra_req["cpu"]
    ex_min = extra_req.get("cpu_min") or 0.0
    if not (0 < ex_min < ex_max):
        # Extra job is fixed CPU; check if flexing active elastic jobs frees enough room
        min_sum = fixed + ex_max + sum(e["min"] for e in elastic)
        if min_sum > cpu_cap + EPS:
            return None, None
        rem = cpu_cap - fixed - ex_max
        alloc = _distribute_cpu(elastic, rem)
        return ex_max, alloc
    all_el = elastic + [{"id": "__new__", "min": ex_min, "max": ex_max, "cur": ex_max}]
    if fixed + sum(e["min"] for e in all_el) > cpu_cap + EPS:
        return None, None
    alloc = _distribute_cpu(all_el, cpu_cap - fixed)
    new_cpu = alloc.pop("__new__")
    return new_cpu, alloc


def _distribute_cpu(elastic, budget):
    """Fair max-min integer CPU distribution within [min, max] summing <= budget."""
    if not elastic:
        return {}
    alloc = {e["id"]: int(e["min"]) for e in elastic}
    rem = int(math.floor(budget + EPS)) - sum(alloc.values())
    # Give +1 core round-robin to jobs still below their max (preserving existing order)
    while rem > 0:
        progressed = False
        for e in elastic:
            if rem <= 0:
                break
            if alloc[e["id"]] < int(e["max"]):
                alloc[e["id"]] += 1
                rem -= 1
                progressed = True
        if not progressed:
            break
    return {k: float(v) for k, v in alloc.items()}


def _fit(res, led, ext_gpus, caps_lanes, occs_for_elastic=None):
    """-> (blockers, chosen_gpu, cpu_alloc, rebalance_map). blockers empty = fits now."""
    b = []
    chosen_gpu = res["gpu"]
    cpu_alloc = res["cpu"]
    rebal = {}
    if res["mem"] > led.free_mem + EPS:
        b.append(("mem", _mem_detail(res["mem"], led)))
    if led.cpu_cap and res["cpu"] > 0:
        if led.cpu + res["cpu"] <= led.cpu_cap + EPS:
            cpu_alloc = res["cpu"]
        else:
            can_flex = (0 < res.get("cpu_min", 0) < res["cpu"]) or (
                occs_for_elastic is not None and any(0 < (o.get("cpu_min") or 0) < o.get("cpu_max", o.get("cpu") or 0) for o in occs_for_elastic)
            )
            if can_flex and occs_for_elastic is not None:
                c_new, rmap = _elastic_cpu_plan(occs_for_elastic, res, led.cpu_cap)
                if c_new is not None:
                    cpu_alloc = c_new
                    rebal = rmap
                else:
                    need = res["cpu_min"] if 0 < res.get("cpu_min", 0) < res["cpu"] else res["cpu"]
                    b.append(("cpu", f"cpu needs {need:g}, {max(0.0, led.cpu_cap - led.cpu):g} of {led.cpu_cap:g} free"))
            else:
                b.append(("cpu", f"cpu needs {res['cpu']:g}, {max(0.0, led.cpu_cap - led.cpu):g} of {led.cpu_cap:g} free"))
    g = res["gpu"]
    if g == "any":
        chosen_gpu, gblk = _pick_gpu(res, led, ext_gpus)
        if gblk:
            b.append(gblk)
    elif g:
        ok, gwhy = _gpu_fits_on(g, res, led, ext_gpus)
        if not ok:
            b.append((f"gpu:{g}", gwhy))
    for s in res["slots"]:
        cap = led.slot_caps.get(s, 1)
        have = led.slots.get(s, [])
        if len(have) >= cap:
            b.append((f"slot:{s}", f"slot {s} full ({len(have)}/{cap}: {', '.join(have)})"))
    wt = norm_path(res["worktree"], led.case_insensitive)
    if wt and wt in led.worktrees:
        b.append((f"worktree:{wt}", f"worktree {res['worktree']} held by {led.worktrees[wt]}"))
    for lane in ("claude", "codex"):
        if res[lane] and len(led.lanes[lane]) >= caps_lanes.get(lane, 99):
            b.append((f"lane:{lane}", f"{lane} lane cap {caps_lanes.get(lane)} reached ({', '.join(led.lanes[lane])})"))
    return b, chosen_gpu, cpu_alloc, rebal


def _uses(res, case_insensitive=False):
    k = set()
    if res["mem"] > 0:
        k.add("mem")
    if res["cpu"] > 0:
        k.add("cpu")
    if res["gpu"]:
        k.add(f"gpu:{res['gpu']}")
    for s in res["slots"]:
        k.add(f"slot:{s}")
    if res["worktree"]:
        k.add("worktree:" + norm_path(res["worktree"], case_insensitive))
    for lane in ("claude", "codex"):
        if res[lane]:
            k.add(f"lane:{lane}")
    return k


def _keys_match(blocker_keys, uses):
    out = set()
    for k in blocker_keys:
        if k.startswith("worktree:"):
            if any(u.startswith("worktree:") and u == k for u in uses):
                out.add(k)
        elif k == "gpu:any":
            if any(u.startswith("gpu:") for u in uses):
                out.add(k)
        elif k.startswith("gpu:") and "gpu:any" in uses:
            out.add(k)
        elif k in uses:
            out.add(k)
    return out


def _hard_block(c, m, mc, ms, now, reachable, launch_hold, claude_until, codex, sc, dep_lease, done_names):
    """-> hard waiting reason string, or None when eligible to try admission."""
    res = _res(c)
    if c["state"] == "queued":
        for a in c.get("after") or []:
            d = dep_lease(a)
            if d is None and a in done_names:
                continue
            if d is None:
                return f"waiting for {a} (no such lease yet; expires after 24 h)"
            if d["state"] != "done":
                return f"waiting for {a} ({d['state']})"
    if c.get("not_before") and now < c["not_before"]:
        return f"not before {fmt_time(c['not_before'], True)}"
    if (c.get("launch") or {}).get("type") not in (None, "foreground") and ms.get("detached") is False:
        return f"{m} has no detached node runtime"
    if (c.get("launch") or {}).get("type") == "powershell" and ms.get("os") not in (None, "windows"):
        return f"{m} does not support powershell launches"
    if not reachable:
        return f"{m} unreachable ({ms.get('unreach_note', 'no sync')}); nothing is granted there"
    if launch_hold:
        return f"{m} on hold: {launch_hold['reason']}"
    for key, free in (ms.get("disks") or {}).items():
        gate = mc.get("disk_gates", {}).get(key)
        if gate is not None and free < gate:
            return f"disk {key}: {free:.1f} GB free < gate {gate} GB"
    if ms.get("psi"):
        psi = ms.get("psi") or {}
        s_max = mc.get("psi_mem_some_max", 25.0)
        f_max = mc.get("psi_mem_full_max", 10.0)
        if (psi.get("some10") or 0) > s_max or (psi.get("full10") or 0) > f_max:
            return f"{m} memory pressure high (PSI some {psi.get('some10', 0):.1f}%/{s_max:g}%, full {psi.get('full10', 0):.1f}%/{f_max:g}%)"
    if res["claude"] and claude_until and now < claude_until + sc["claude_resume_margin_min"] * 60:
        return (f"usage: claude blocked until {fmt_time(claude_until + sc['claude_resume_margin_min'] * 60, True)}"
                + (f" ({ms.get('_claude_note')})" if ms.get("_claude_note") else ""))
    if res["codex"]:
        p, s2 = codex.get("primary_pct"), codex.get("secondary_pct")
        if (p is not None and p >= sc["codex_primary_block_pct"]) or (s2 is not None and s2 >= sc["codex_secondary_block_pct"]):
            return f"usage: codex blocked (primary {p}%, secondary {s2}%)"
    return None


def _machine_state_setup(m, inp, leases_all, gone):
    now = inp["now"]
    cfg = inp["cfg"]
    sc = cfg["sched"] | cfg.get("usage", {})
    peaks = inp.get("peaks", {})
    learned = inp.get("learned")
    mc = cfg["machines"][m]
    ms = inp["machines"].get(m) or {}
    reachable = ms.get("reachable", False)
    occupancy = ms.get("occupancy") or {}
    measured = ms.get("measured") or {}
    mine = [l for l in leases_all if l["machine"] == m and l["id"] not in gone]
    active = [l for l in mine if l["state"] in ACTIVE]
    slot_caps = mc.get("slots", {})
    sum_measured = sum(measured.get(l["id"], 0.0) for l in active)
    unmanaged = max(0.0, (ms.get("used_gb") or 0.0) - sum_measured)
    cap_mem = ms.get("cap_mem") or 0.0
    cpu_cap = resolve_cpu_cap(mc.get("cpu", 0), ms.get("cpu_count"))
    cpu_base = cpu_cap
    elastic = cpu_cap > 0 and bool(ms.get("load") or ms.get("psi"))
    if cpu_cap > 0 and ms.get("load"):
        running_cpu = sum(float(l.get("cpu_alloc") or (l.get("res") or {}).get("cpu") or 0)
                          for l in active if l["state"] == "running")
        unm_load = max(0.0, float(ms["load"][0]) - running_cpu)
        psi = ms.get("psi") or {}
        c_burst = float(mc.get("cpu_burst", cpu_cap))
        c_floor = float(mc.get("cpu_floor", cpu_cap))
        if unm_load <= float(mc.get("burst_load_max", 1.5)) and (psi.get("some10") or 0) < 5.0 and (psi.get("full10") or 0) < 1.0:
            cpu_cap = max(cpu_cap, c_burst)
        elif unm_load >= float(mc.get("throttle_load_min", 6.5)):
            cpu_cap = min(cpu_cap, c_floor)
    gpus = list(ms.get("gpu_vram_gb") or {}) if mc.get("gpus") == "auto" else list(mc.get("gpus") or ())
    gpu_vram = dict(mc.get("gpu_vram_gb") or {})
    gpu_vram.update(ms.get("gpu_vram_gb") or {})
    gpu_stats = dict(ms.get("gpu_stats") or {})
    vram_margin = float(mc.get("vram_margin_gb", 0.5))

    outside_lanes = [l for l in leases_all if l["machine"] != m and l["state"] in ACTIVE and l["id"] not in gone]

    def build(occs_):
        led = Ledger(m, cap_mem, cpu_cap, slot_caps, unmanaged, gpus=gpus, gpu_vram=gpu_vram,
                     gpu_stats=gpu_stats, vram_margin=vram_margin,
                     case_insensitive=ms.get("os") in ("windows", "macos"))
        for o in occs_:
            led.add(o)
        for lease in outside_lanes:
            for lane in ("claude", "codex"):
                if (lease.get("res") or {}).get(lane):
                    led.lanes[lane].append(_label(lease))
        return led

    occs = []
    for l in active:
        o = _occupant(l, peaks, measured.get(l["id"], 0.0), learned=learned, cfg_sched=sc, machine=m)
        o["cpu_max"] = float((l.get("res") or {}).get("cpu") or o["cpu"])
        if l["state"] == "stopping":
            o["cpu_min"] = o["cpu_max"] = o["cpu"]
        occs.append(o)
    base_cpu = dict(mem=0.0, cpu=0.0, cpu_min=0.0, cpu_max=0.0, gpu=None, vram_gb=0.0, vram_share=0.0, claude=0, codex=0)
    for slot, count in (occupancy.get("slots") or {}).items():
        for _ in range(count):
            occs.append(dict(base_cpu, label="unmanaged process", id=None, slots=[slot], worktree=None))
    for path in occupancy.get("worktrees_locked") or []:
        occs.append(dict(base_cpu, label="unmanaged lock", id=None, slots=[], worktree=path))
    for l in mine:
        if l["state"] == "paused_stopped":
            r = _res(l)
            if r["worktree"] or r["slots"]:
                occs.append(dict(base_cpu, label=f"{_label(l)} (stopped)", id=l["id"], slots=r["slots"], worktree=r["worktree"], held=True))
    return dict(mc=mc, ms=ms, reachable=reachable, mine=mine, active=active, occs=occs,
                build=build, ext_gpus=set(ms.get("ext_gpus_busy") or []),
                cap_mem=cap_mem, cpu_cap=cpu_cap, cpu_base=cpu_base, elastic=elastic, unmanaged=unmanaged)


def estimate_eta(m, l, inp, dep_lease=None, done_names=()):
    """Estimate completion time for placing lease `l` on machine `m`.
    -> {"eligible": bool, "fits_now": bool, "wait_s": float, "run_s": float, "total_s": float, "free_mem": float, "reason": str|None}"""
    now = inp["now"]
    cfg = inp["cfg"]
    sc = cfg["sched"] | cfg.get("usage", {})
    peaks = inp.get("peaks", {})
    learned = inp.get("learned")
    usage = inp.get("usage") or {}
    st = _machine_state_setup(m, inp, inp["leases"], set())
    holds = inp.get("holds", {}).get(m, [])
    launch_hold = holds[0] if holds else None
    ms_copy = dict(st["ms"], _claude_note=usage.get("claude_note"))
    hard = _hard_block(l, m, st["mc"], ms_copy, now, st["reachable"], launch_hold,
                       usage.get("claude_blocked_until"), (usage.get("codex_by_machine") or {}).get(m, usage.get("codex") or {}), sc,
                       dep_lease or (lambda _a: None), set(done_names))
    if hard:
        return {"eligible": False, "fits_now": False, "wait_s": 1e9, "run_s": 1e9, "total_s": 1e9,
                "free_mem": round(st["cap_mem"] - st["unmanaged"], 2), "reason": hard}
    res = _res(l)
    empty_led = st["build"]([])
    if res["gpu"] and res["gpu"] != "any" and res["gpu"] not in empty_led.all_gpus:
        return {"eligible": False, "fits_now": False, "wait_s": 1e9, "run_s": 1e9, "total_s": 1e9,
                "free_mem": round(empty_led.free_mem, 2), "reason": f"gpu {res['gpu']} not on {m}"}
    if res["gpu"] == "any" and not _eligible_gpus(res, empty_led):
        return {"eligible": False, "fits_now": False, "wait_s": 1e9, "run_s": 1e9, "total_s": 1e9,
                "free_mem": round(empty_led.free_mem, 2), "reason": f"no gpu on {m} meets vram {res.get('vram_gb'):g} GB"}
    mem_res = reserve_mem(l, peaks, 0.0, learned=learned, cfg_sched=sc, machine=m)
    res_r = dict(res, mem=mem_res)
    # Impossible if even an empty machine can't fit it
    if mem_res > empty_led.free_mem + EPS:
        return {"eligible": False, "fits_now": False, "wait_s": 1e9, "run_s": 1e9, "total_s": 1e9,
                "free_mem": round(empty_led.free_mem, 2), "reason": _mem_detail(mem_res, empty_led)}
    st["occs"] = [o for o in st["occs"] if l.get("id") is None or o["id"] != l["id"]]
    led = st["build"](st["occs"])
    run_s = est_min_eff(l, learned, sc, machine=m) * 60.0
    blockers, _, _, _ = _fit(res_r, led, st["ext_gpus"], cfg["lanes"], occs_for_elastic=st["occs"] if st["elastic"] else None)
    impossible_cfg = {lane: cap if cap == 0 else 10 ** 9 for lane, cap in cfg["lanes"].items()}
    impossible, _, _, _ = _fit(res_r, empty_led, set(), impossible_cfg,
                                occs_for_elastic=[] if st["elastic"] else None)
    if impossible:
        return {"eligible": False, "fits_now": False, "wait_s": 1e9, "run_s": 1e9, "total_s": 1e9,
                "free_mem": round(empty_led.free_mem, 2), "reason": "; ".join(d for _, d in impossible)}
    if not blockers:
        return {"eligible": True, "fits_now": True, "wait_s": 0.0, "run_s": round(run_s, 1),
                "total_s": round(run_s, 1), "free_mem": round(led.free_mem, 2), "reason": None}
    # Shadow wait: earliest time running jobs end so it fits, plus any queued work ahead
    occ_leases = {x["id"]: x for x in st["mine"]}
    ends = []
    for i, o in enumerate(st["occs"]):
        ol = occ_leases.get(o["id"])
        if ol is not None and o["id"] is not None and not o.get("held"):
            et = _end_time(ol, now, learned, sc, machine=m)
            ends.append((et, i, o))
    ends.sort(key=lambda e: (e[0], e[1]))
    rem = list(st["occs"])
    wait_s = 300.0
    for et, _i, o in ends:
        rem = [r for r in rem if r is not o]
        blk, _, _, _ = _fit(res_r, st["build"](rem), st["ext_gpus"], cfg["lanes"], occs_for_elastic=rem if st["elastic"] else None)
        if not blk:
            wait_s = max(0.0, et - now)
            break
    else:
        wait_s = None
    # Add queued jobs ahead on this machine (rough serial penalty)
    ahead = [x for x in st["mine"] if x["state"] in CANDIDATE and x["id"] != l.get("id")
             and eff_prio(x, now, sc) >= eff_prio(l, now, sc)]
    if wait_s is not None:
        wait_s += sum(est_min_eff(x, learned, sc, machine=m) * 60.0 * 0.5 for x in ahead)
    return {"eligible": True, "fits_now": False, "wait_s": round(wait_s, 1) if wait_s is not None else None,
            "run_s": round(run_s, 1), "total_s": round((wait_s if wait_s is not None else 3600) + run_s, 1), "free_mem": round(led.free_mem, 2),
            "reason": "; ".join(d for _, d in blockers)}


def _end_time(o_lease, now, learned, sc, machine=None):
    if o_lease is None:
        return None
    st = o_lease.get("started_at") or o_lease.get("granted_at") or now
    est = est_min_eff(o_lease, learned, sc, machine=machine or o_lease.get("machine"))
    cushion = min(300.0, max(30.0, est * 60.0 * 0.25))
    return max(st + est * 60.0, now + cushion)


def _dag_priority_maps(leases, gone, now, sc):
    """DAG critical-path priority inheritance + transitive downstream fan-out count over queued leases.
    Prevents priority inversion (e.g. prio-90 render waiting `after` prio-50 fit) and unblocks pipelines first."""
    active_by_name = {}
    children = {}
    base_prio = {}
    for l in leases:
        if l["id"] in gone or l["state"] in TERMINAL:
            continue
        active_by_name[l["name"]] = l
        base_prio[l["id"]] = eff_prio(l, now, sc)
    for l in leases:
        if l["id"] in gone or l["state"] not in CANDIDATE:
            continue
        for a in l.get("after") or []:
            parent = active_by_name.get(a)
            if parent is not None:
                children.setdefault(parent["id"], []).append(l["id"])

    memo_p = {}
    memo_d = {}

    def dfs(lid, stack):
        if lid in memo_p:
            return memo_p[lid], memo_d[lid]
        if lid in stack:
            return base_prio.get(lid, 50), set()
        stack.add(lid)
        best = base_prio.get(lid, 50)
        desc = set()
        for ch in children.get(lid, ()):
            cp, cd = dfs(ch, stack)
            if cp > best:
                best = cp
            desc.add(ch)
            desc.update(cd)
        stack.remove(lid)
        memo_p[lid] = best
        memo_d[lid] = desc
        return best, desc

    for lid in list(base_prio):
        dfs(lid, set())
    return memo_p, {lid: len(s) for lid, s in memo_d.items()}


def schedule(inp):
    now = inp["now"]
    cfg = inp["cfg"]
    sc = cfg["sched"] | cfg.get("usage", {})
    peaks = inp.get("peaks", {})
    learned = inp.get("learned")
    leases = inp["leases"]
    usage = inp.get("usage") or {}
    out = {"grants": [], "resumes": [], "waiting": {}, "fail": {}, "expire": [], "expire_why": {},
           "cpu_rebalance": {}, "ledger": {}, "eta": {}, "priority": {}}
    done_names = set(inp.get("done_names") or ())          # `after` targets pruned from the ledger that finished ok

    by_name = {}
    for l in leases:
        by_name.setdefault(l["name"], []).append(l)

    def dep_lease(name):
        c = by_name.get(name)
        if not c:
            return None
        act = [x for x in c if x["state"] not in TERMINAL]
        return act[0] if act else sorted(c, key=lambda x: lease_num(x["id"]))[-1]

    gone = set()
    for l in leases:
        if l["state"] != "queued":
            continue
        if l.get("give_up_at") and now >= l["give_up_at"]:
            out["expire"].append(l["id"])
            gone.add(l["id"])
            continue
        for a in l.get("after") or []:
            d = dep_lease(a)
            if d and d["state"] in ("failed", "cancelled", "expired", "lost"):
                out["fail"][l["id"]] = f"dependency failed: {a} {d['state']}"
                gone.add(l["id"])
                break
            if d is None and a not in done_names and l.get("queued_at") and now - l["queued_at"] >= NO_SUCH_LEASE_S:
                out["expire"].append(l["id"])
                out["expire_why"][l["id"]] = f"no such lease: {a} (waited 24 h for it to appear)"
                gone.add(l["id"])
                break

    dag_prio, dag_desc = _dag_priority_maps(leases, gone, now, sc)

    out["priority"] = dag_prio
    out["downstream"] = dag_desc
    # Resolve machine=="auto" queued leases onto the fastest eligible machine for this tick
    routed_leases = [l for l in leases if not (l["machine"] == "auto" and l["state"] == "queued" and l["id"] not in gone)]
    tentative_leases = list(routed_leases)
    auto_cands = [l for l in leases if l["machine"] == "auto" and l["state"] == "queued" and l["id"] not in gone]
    auto_cands.sort(key=lambda l: (-dag_prio.get(l["id"], eff_prio(l, now, sc)), -dag_desc.get(l["id"], 0),
                                   l.get("queued_at") or 0, lease_num(l["id"])))
    auto_assigned = {}
    for l in auto_cands:
        # Check machine-independent blocks (after / not_before) before evaluating machines
        dep_wait = None
        for a in l.get("after") or []:
            d = dep_lease(a)
            if d is None and a in done_names:
                continue
            if d is None:
                dep_wait = f"waiting for {a} (no such lease yet; expires after 24 h)"
                break
            if d["state"] != "done":
                dep_wait = f"waiting for {a} ({d['state']})"
                break
        if dep_wait:
            out["waiting"][l["id"]] = "waiting: " + dep_wait
            routed_leases.append(l)
            continue
        if l.get("not_before") and now < l["not_before"]:
            out["waiting"][l["id"]] = f"waiting: not before {fmt_time(l['not_before'], True)}"
            routed_leases.append(l)
            continue
        cur_inp = dict(inp, leases=tentative_leases)
        scores = {m: estimate_eta(m, l, cur_inp, dep_lease=dep_lease, done_names=done_names) for m in cfg["machines"]}
        elig = [(s["total_s"], not s["fits_now"], -s["free_mem"], m) for m, s in scores.items() if s["eligible"]]
        if elig:
            elig.sort()
            chosen = elig[0][3]
            auto_assigned[l["id"]] = chosen
            wait = scores[chosen]["wait_s"]
            if wait is not None:
                out["eta"][l["id"]] = round(now + wait, 1)
            routed_leases.append(dict(l, machine=chosen))
            tentative_leases.append(dict(l, machine=chosen, state="granted" if scores[chosen]["fits_now"] else "queued"))
        else:
            why = "; ".join(f"{m}: {scores[m]['reason']}" for m in cfg["machines"])
            out["waiting"][l["id"]] = f"waiting: no eligible machine ({why})"
            routed_leases.append(l)

    claude_until = usage.get("claude_blocked_until")
    placed = list(routed_leases)
    for m in cfg["machines"]:
        codex = (usage.get("codex_by_machine") or {}).get(m, usage.get("codex") or {})
        st = _machine_state_setup(m, inp, placed, gone)
        mc, ms, reachable = st["mc"], st["ms"], st["reachable"]
        mine, occs, build, ext_gpus = st["mine"], st["occs"], st["build"], st["ext_gpus"]
        cap_mem, cpu_cap = st["cap_mem"], st["cpu_cap"]
        led = build(occs)
        holds = inp.get("holds", {}).get(m, [])
        launch_hold = holds[0] if holds else None
        resume_holds = [h for h in holds if h.get("blocks_resume", True)]
        ms_note = dict(ms, _claude_note=usage.get("claude_note"))

        def end_time(o_lease):
            return _end_time(o_lease, now, learned, sc, machine=m)

        def ledger_summary(final):
            return {"cap_mem": cap_mem, "cpu_base": st["cpu_base"], "reserved": round(final.mem, 2), "unmanaged": round(final.unmanaged, 2),
                    "free": round(final.free_mem, 2), "cpu_reserved": final.cpu, "cpu_cap": cpu_cap,
                    "holders": [(n, round(g, 2)) for n, g in final.holders],
                    "slots": {k: list(v) for k, v in final.slots.items()},
                    "gpus": dict(final.gpus), "gpu_exclusive": dict(final.gpu_exclusive),
                    "gpu_shared": dict(final.gpu_shared), "lanes": {k: list(v) for k, v in final.lanes.items()}}

        # --- paused leases: suspended ones resume (no new reservation needed); highest priority first
        susp = [l for l in mine if l["state"] == "paused_suspended"]
        for l in susp:
            if resume_holds:
                out["waiting"][l["id"]] = "paused: " + resume_holds[0]["reason"]
            elif not reachable:
                out["waiting"][l["id"]] = f"paused: {m} unreachable ({ms.get('unreach_note', '')})"
            elif l.get("pending_cmd"):
                out["waiting"][l["id"]] = "resuming"
        if not resume_holds and reachable:
            ready = [l for l in susp if not l.get("pending_cmd")]
            ready.sort(key=lambda l: (-eff_prio(l, now, sc), l.get("queued_at") or 0, lease_num(l["id"])))
            out["resumes"] += [l["id"] for l in ready]

        # --- candidates (queued + stopped-for-pause), DAG-inherited priority order with aging and downstream fan-out
        cands = [l for l in mine if l["state"] in CANDIDATE]
        cands.sort(key=lambda l: (-dag_prio.get(l["id"], eff_prio(l, now, sc)), -dag_desc.get(l["id"], 0),
                                  l.get("queued_at") or 0, lease_num(l["id"])))
        occ_leases = {l["id"]: l for l in mine}
        heads = {}                                  # blocking resource key -> head record (first blocked lease per class)
        head_recs = []

        def make_head(c, res_r, blockers):
            """shadow = earliest moment enough running leases end for c to fit; rem = what still runs then"""
            base = [o for o in occs if o["id"] != c["id"]]
            ends = sorted(((end_time(occ_leases.get(o["id"])), i, o) for i, o in enumerate(base)
                           if o["id"] is not None and not o.get("held") and occ_leases.get(o["id"]) is not None),
                          key=lambda e: (e[0], e[1]))
            remaining, shadow, rem_at = list(base), None, None
            for et, _i, o in ends:
                remaining = [r for r in remaining if r is not o]
                blk, _, _, _ = _fit(res_r, build(remaining), ext_gpus, cfg["lanes"],
                                    occs_for_elastic=remaining if st["elastic"] else None)
                if not blk:
                    shadow = et
                    rem_at = [r for r in base if not (r["id"] is not None and not r.get("held") and occ_leases.get(r["id"]) is not None
                                                      and end_time(occ_leases[r["id"]]) <= shadow + EPS)]
                    break
            return {"lease": c, "res": res_r, "shadow": shadow, "rem": rem_at, "bf": [], "keys": set()}

        rebal_applied = {}
        for c in cands:
            res = _res(c)
            hard = _hard_block(c, m, mc, ms_note, now, reachable, launch_hold,
                               claude_until, codex, sc, dep_lease, done_names)
            if hard:
                out["waiting"][c["id"]] = "waiting: " + hard
                continue

            mem_res = reserve_mem(c, peaks, 0.0, learned=learned, cfg_sched=sc, machine=m)
            res_r = dict(res, mem=mem_res)
            base_occs = [o for o in occs if o["id"] != c["id"]]          # a stopped lease doesn't block itself
            led_c = build(base_occs)
            blockers, chosen_gpu, cpu_alloc, rebal = _fit(res_r, led_c, ext_gpus, cfg["lanes"],
                                                          occs_for_elastic=base_occs if st["elastic"] else None)
            if blockers:
                estimate = estimate_eta(m, c, dict(inp, leases=placed), dep_lease, done_names)
                if estimate["eligible"] and estimate["wait_s"] is not None:
                    out["eta"][c["id"]] = round(now + estimate["wait_s"], 1)
                out["waiting"][c["id"]] = f"waiting: {m} " + "; ".join(d for _, d in blockers)
                rec = None
                for k, _ in blockers:
                    if k not in heads:
                        if rec is None:
                            rec = make_head(c, res_r, blockers)
                            head_recs.append(rec)
                        rec["keys"].add(k)
                        heads[k] = rec
                continue

            est = est_min_eff(c, learned, sc, machine=m)
            c_end = now + est * 60.0
            o_new = _occupant(c, peaks, 0.0, learned=learned, cfg_sched=sc, machine=m,
                              gpu_override=chosen_gpu, cpu_override=cpu_alloc)
            o_new["cpu_max"] = res["cpu"]
            delay = None
            for rec in head_recs:
                sh = rec["shadow"]
                if sh is None or c_end <= sh + EPS:
                    continue                    # nothing could help that head, or this job is gone before its shadow start
                hl = rec["lease"]
                overlap = _keys_match(rec["keys"], _uses(dict(res_r, gpu=chosen_gpu), led.case_insensitive))
                if overlap:
                    delay = (f"waiting: fits now, but backfill would delay {_label(hl)} "
                             f"(blocked on {', '.join(sorted(rec['keys']))}; its shadow start is in {fmt_dur(sh - now)}, "
                             f"this job runs ~{est:g}m)")
                    break
                # no shared blocker, but the job is still running when the head's shadow arrives: the head must still fit
                at_shadow = [o for o in (list(rec["rem"]) + [o for o, e_ in rec["bf"] if e_ > sh + EPS] + [o_new])
                             if o["id"] != hl["id"]]
                short, _, _, _ = _fit(rec["res"], build(at_shadow),
                                      ext_gpus, cfg["lanes"], occs_for_elastic=at_shadow if st["elastic"] else None)
                if short:
                    delay = (f"waiting: fits now, but running ~{est:g}m it would leave {_label(hl)} short on "
                             f"{', '.join(sorted(k for k, _ in short))} when its shadow start arrives in {fmt_dur(sh - now)}")
                    break
            if delay:
                out["eta"][c["id"]] = round(sh, 1)
                out["waiting"][c["id"]] = delay
                continue

            # Apply any elastic CPU rebalancing on existing occupants
            if rebal:
                for o in base_occs:
                    if o["id"] in rebal:
                        o["cpu"] = rebal[o["id"]]
                        rebal_applied[o["id"]] = rebal[o["id"]]
            occs = base_occs + [o_new]
            led = build(occs)
            for rec in head_recs:
                rec["bf"].append((o_new, c_end))
            grant = {"id": c["id"], "op": "relaunch_resume" if c["state"] == "paused_stopped" else "launch"}
            if chosen_gpu and chosen_gpu != res["gpu"]:
                grant["gpu"] = chosen_gpu
            if st["elastic"] and (cpu_alloc != res["cpu"] or res.get("cpu_min")):
                grant["cpu"] = cpu_alloc
            if c["id"] in auto_assigned:
                grant["machine"] = auto_assigned[c["id"]]
            out["grants"].append(grant)
            placed = [item for item in placed if item["id"] != c["id"]]
            placed.append(dict(c, state="granted", granted_at=now, gpu_assigned=chosen_gpu, cpu_alloc=cpu_alloc))
            out["waiting"].pop(c["id"], None)
            out["eta"].pop(c["id"], None)

        # Elastic scale-up: if running elastic leases are currently below their max and CPU is now free, scale them back up!
        if st["elastic"] and cpu_cap > 0:
            fixed_cpu = 0.0
            el = []
            for o in occs:
                if o["id"] is None or o.get("held"):
                    continue
                c_ = o.get("cpu") or 0.0
                cmin = o.get("cpu_min") or 0.0
                cmax = o.get("cpu_max", c_)
                if 0 < cmin < cmax:
                    el.append({"id": o["id"], "min": cmin, "max": cmax, "cur": c_})
                else:
                    fixed_cpu += c_
            if el:
                target = _distribute_cpu(el, max(0.0, cpu_cap - fixed_cpu))
                granted_ids_set = {g["id"] for g in out["grants"]}
                for o in occs:
                    if o["id"] in target and abs(target[o["id"]] - o["cpu"]) > EPS:
                        o["cpu"] = target[o["id"]]
                        if o["id"] in granted_ids_set:
                            for g in out["grants"]:
                                if g["id"] == o["id"]:
                                    g["cpu"] = target[o["id"]]
                        else:
                            rebal_applied[o["id"]] = target[o["id"]]
                led = build(occs)

        for lid, new_cpu in rebal_applied.items():
            # Only report actual changes for already-active leases
            orig = occ_leases.get(lid)
            if orig and orig["state"] in ACTIVE:
                old_cpu = float(orig.get("cpu_alloc") or (orig.get("res") or {}).get("cpu") or 0)
                if abs(new_cpu - old_cpu) > EPS:
                    out["cpu_rebalance"][lid] = new_cpu

        out["ledger"][m] = ledger_summary(led)

    return out
