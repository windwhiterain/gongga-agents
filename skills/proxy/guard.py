"""Keep the selected node alive, and keep the node list fresh.

The failure these answer is one failure: the core reports nothing wrong while every
node behind the selected one is dead, so a host that times out gets blamed first --
rules edited, a whitelist entry added, a client reconfigured -- and the layer that is
actually broken is never asked.

Three verbs:

    triage(host=None, group=None)   which layer is broken: the node or the host
    watchdog(groups=None)           one pass: move a group off a dead or notice entry
    refresh_nodes(apply=False)      re-fetch the node list, keeping this machine's rules

What differs per machine -- which groups to watch, which country to keep, where the
subscription comes from -- is read from `local.toml` beside the core. Nothing in this
file needs editing to change them.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import time
import tomllib
import urllib.parse
import urllib.request
from typing import Any

import mihomo


LOCAL_CONFIG_PATH = os.path.join(mihomo.PROXY_DIR, "local.toml")
INTENT_PATH = os.path.join(mihomo.PROXY_DIR, "core", "routing-intent.txt")
CANDIDATE_PATH = mihomo.CORE_CONFIG_PATH + ".candidate"
CORE_BINARY = os.path.join(mihomo.PROXY_DIR, "core", "mihomo.exe" if os.name == "nt" else "mihomo")

# Direct options sit in the node list beside real nodes and always look fastest,
# because they are the local line. Ranking them would recommend turning the proxy off.
DIRECT_OPTION = re.compile(r"^(DIRECT|REJECT)$|直连|拒绝")
SECTION_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):")
LOOPBACK = re.compile(r"^(127\.|::1$|localhost$|0\.0\.0\.0$)", re.I)

DEFAULTS = {
    "guard": {
        "groups": [],
        "prefer_country": "",
        "patient_timeout_ms": 8000,
        "patient_tries": 2,
        "scan_timeout_ms": 3000,
        "alternatives": 5,
        "speed_url": mihomo.DEFAULT_SPEED_URL,
        "speed_seconds": 5,
    },
    "refresh": {
        "api": "",
        "token_file": "",
        "token_key": "PROXY_TOKEN",
        "user_agent": "clash-verge/v1",
        "mode_file": "",
        # Only these may come from the provider. `rules` never does: the rule set is
        # this machine's decision, and a vendor render would replace it wholesale.
        "from_subscription": ["proxies", "proxy-groups"],
    },
}


# --- settings ------------------------------------------------------------------


def _settings():
    merged = {name: dict(values) for name, values in DEFAULTS.items()}
    if not os.path.exists(LOCAL_CONFIG_PATH):
        return merged
    with open(LOCAL_CONFIG_PATH, "rb") as handle:
        loaded = tomllib.load(handle)
    for section, values in loaded.items():
        if isinstance(values, dict):
            merged.setdefault(section, {}).update(values)
        else:
            merged[section] = values
    return merged


def _path(value):
    return os.path.expanduser(value) if value else value


# --- core access ---------------------------------------------------------------


def _core():
    discovered = mihomo.discover(None, None)
    if not discovered:
        raise mihomo.CoreError(
            "no controller found; call connect(controller), or set MIHOMO_CONTROLLER"
        )
    return discovered, mihomo.connect_from(discovered)


def _now(core, group):
    answer = core.request("/proxies/" + urllib.parse.quote(group, safe="")) or {}
    return answer.get("now") or ""


def _mode(core):
    return str((core.configs() or {}).get("mode") or "rule").lower()


def _active_group(core, settings):
    """Global bypasses the rules, so the selection that decides anything is GLOBAL.

    Probing the whitelist group there would report on a route nothing takes.
    """
    if _mode(core) == "global":
        return "GLOBAL"
    configured = settings["guard"]["groups"]
    return configured[0] if configured else ""


def _group_delay(core, group, timeout_ms):
    query = "?timeout=%d&url=%s" % (
        timeout_ms,
        urllib.parse.quote(mihomo.DEFAULT_TEST_URL, safe=""),
    )
    path = "/group/" + urllib.parse.quote(group, safe="") + "/delay" + query
    data = core.request(path, timeout=(timeout_ms / 1000.0) + 10) or {}
    return {name: ms for name, ms in data.items() if isinstance(ms, int) and ms > 0}


def _candidate(name):
    return bool(name) and not mihomo.is_notice(name) and not DIRECT_OPTION.match(name)


def _flag(name):
    found = re.match("^([\U0001F1E6-\U0001F1FF]{2})", name or "")
    return found.group(1) if found else ""


def _multiplier(name):
    """The traffic multiplier a vendor writes into the node name; 1 when it is silent."""
    found = re.search(r"\|\s*(\d+)x\s*$", name or "")
    return int(found.group(1)) if found else 1


def _fastest_first(pairs):
    """Order candidates by measured latency.

    Neither the vendor's traffic multiplier nor its tags predict throughput: of the
    nodes measured here a 3x node carried 12 KB/s and another 3x node 731 KB/s, and
    the cheapest carried 22 KB/s. Latency is the only thing actually measured, so it
    is the only thing this orders by -- and when speed is what matters, measure it
    (`bench` with throughput) rather than read it off a name.
    """
    return sorted(pairs, key=lambda pair: pair[1])


def _mixed_port():
    """The core's own HTTP port, so a measurement does not depend on the router."""
    try:
        with open(mihomo.CORE_CONFIG_PATH, encoding="utf-8") as handle:
            found = re.search(r"^mixed-port:\s*(\d+)", handle.read(), re.M)
        if found:
            return int(found.group(1))
    except OSError:
        pass
    return 7897


def _throughput(core, name, settings):
    """Bytes per second a node actually carries, measured, not read off a name.

    A core exposes no per-node throughput, so the only way to measure one is to route
    through it: the group is pointed at the node for the duration and the winner is
    selected at the end. Latency cannot stand in for this -- two nodes measured here
    differed by sixty times while one of them had the better latency.
    """
    core.select("GLOBAL", name)
    seconds = int(settings["guard"]["speed_seconds"])
    result = subprocess.run(
        ["curl", "-s", "-o", os.devnull, "--max-time", str(seconds),
         "-x", "http://127.0.0.1:%d" % _mixed_port(),
         "-w", "%{speed_download}", settings["guard"]["speed_url"]],
        capture_output=True, text=True, **mihomo.console_free()
    )
    try:
        return int(float(result.stdout.strip() or 0))
    except ValueError:
        return 0


def _leaves(core):
    proxies = core.proxies() or {}
    return {
        name
        for name, info in proxies.items()
        if (info or {}).get("type") not in mihomo.GROUP_TYPES
    }


def _patient(core, name, settings):
    """One node, on its own, with a timeout long enough to mean something.

    Deliberately separate from `_rank`: a short sweep of many entries misses live
    nodes routinely, and "this node is dead" is the verdict that costs most when
    wrong.
    """
    tries = int(settings["guard"]["patient_tries"])
    timeout = int(settings["guard"]["patient_timeout_ms"])
    for _ in range(tries):
        try:
            return core.delay(name, timeout_ms=timeout)
        except Exception:
            # Any failure to answer is the answer; the probe has nothing else to say.
            continue
    return None


def _rank(core, group, settings):
    measured = _group_delay(core, group, int(settings["guard"]["scan_timeout_ms"]))
    ordered = sorted(measured.items(), key=lambda pair: pair[1])
    return [(name, ms) for name, ms in ordered if _candidate(name)]


def _move_to_live(core, group, current, settings):
    ranked = _rank(core, group, settings)
    if not ranked:
        return None
    leaves = _leaves(core)
    candidates = [pair for pair in ranked if pair[0] in leaves] or ranked
    declared = (settings["guard"].get("prefer_country") or "").strip()
    fallback = _flag(current)

    def wanted(name):
        if declared:
            return _flag(name) == declared or declared in name
        return bool(fallback) and _flag(name) == fallback

    ordered = _fastest_first([pair for pair in candidates if wanted(pair[0])])
    ordered += _fastest_first([pair for pair in candidates if not wanted(pair[0])])
    for name, _ in ordered[: int(settings["guard"]["alternatives"])]:
        ms = _patient(core, name, settings)
        if ms is None:
            continue
        core.select(group, name)
        if _now(core, group) == name:
            return name, ms
    return None


# --- triage --------------------------------------------------------------------


def _report_intent(core):
    """Say whether the rules this machine decided are still there.

    A subscription cannot reproduce them, so a refresh is the moment they go missing.
    """
    if not os.path.exists(INTENT_PATH):
        return
    entries = []
    with open(INTENT_PATH, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                entries.append((parts[0], parts[1].strip()))
    if not entries:
        return
    targets = {}
    for rule in (core.request("/rules") or {}).get("rules") or []:
        if rule.get("payload"):
            targets[rule["payload"]] = rule.get("proxy")
    drifted = 0
    for host, target in entries:
        actual = targets.get(host)
        if actual == target or (actual is None and target == "DIRECT"):
            continue
        drifted += 1
        mihomo.out(
            "intent      %s should be %s, is %s"
            % (host, target, actual or "no rule of its own")
        )
    mihomo.out(
        "intent      %d/%d applied%s"
        % (len(entries) - drifted, len(entries), "  <-- drifted" if drifted else "")
    )


def triage(host=None, group=None):
    """Which layer is broken: the node, or the host behind it.

    A node layer that answers is the only thing that makes a failing host mean
    anything, so it is asked first and with a timeout long enough to trust.
    """
    settings = _settings()
    discovered, core = _core()
    chosen = group or _active_group(core, settings)
    if not chosen:
        raise mihomo.CoreError("no group known; pass one, or set [guard].groups in local.toml")

    current = _now(core, chosen)
    mihomo.out("controller  %s  (from %s)" % (discovered["origin"], discovered.get("source")))
    mihomo.out("group       %s" % chosen)
    if _mode(core) == "global":
        mihomo.out(
            "mode        global -- rules are bypassed, so the intent below is intact but not in force"
        )
    mihomo.out(
        "selected    %s%s"
        % (current, "   <-- a notice, not a node" if mihomo.is_notice(current) else "")
    )
    _report_intent(core)

    if mihomo.is_notice(current):
        mihomo.out(
            "verdict     NOTICE SELECTED -- this is the provider's notification entry;"
            " every group inheriting it is broken."
        )
        mihomo.out("fix         point %s at a real node, then re-run." % chosen)
        return 1

    ms = _patient(core, chosen, settings)
    if ms is None:
        ranked = _rank(core, chosen, settings)
        if not ranked:
            mihomo.out(
                "verdict     NODE LAYER DEAD -- no node answered. Every host behind this"
                " group fails, so a failing host says nothing yet."
            )
            return 1
        mihomo.out(
            'verdict     SELECTED NODE DEAD -- "%s" did not answer an %ds probe twice.'
            % (current, int(settings["guard"]["patient_timeout_ms"]) // 1000)
        )
        mihomo.out("alternatives")
        for name, delay in ranked[: int(settings["guard"]["alternatives"])]:
            mihomo.out("            %5dms  %s" % (delay, name))
        mihomo.out("fix         point %s at one of the above, then re-run." % chosen)
        return 1

    mihomo.out(
        'verdict     NODE OK -- "%s" answered in %dms. Only now does a failing host'
        " mean something." % (current, ms)
    )
    if not host:
        return 0

    try:
        through = core.delay(chosen, timeout_ms=int(settings["guard"]["patient_timeout_ms"]), url="https://" + host + "/")
    except Exception:
        through = None
    if through is None:
        mihomo.out("host        %s via %s: DEAD" % (host, chosen))
        mihomo.out(
            "verdict     HOST BLOCKED ON THIS NODE -- the node layer is healthy, so this"
            " host needs another node or a direct route."
        )
        return 1
    mihomo.out("host        %s via %s: %dms" % (host, chosen, through))
    mihomo.out(
        "verdict     HOST OK -- if a client still fails, the client is not using this"
        " group, or not using the proxy at all."
    )
    return 0


# --- watchdog ------------------------------------------------------------------


def _note(core, line, changed, log_path):
    mihomo.out(line)
    if changed:
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), line))
        except OSError:
            # The status output already carries the message; a log that cannot be
            # written must not turn a diagnosis into a failure.
            pass


def watchdog(groups=None):
    """One pass: every watched group ends up on a node that answers.

    A switch is one call to the running core and nothing else -- no configuration is
    rewritten, so a wrong choice is undone by switching back.
    """
    settings = _settings()
    _, core = _core()
    watched = list(groups) if groups else list(settings["guard"]["groups"])
    if not groups and _mode(core) == "global":
        watched.append("GLOBAL")
    if not watched:
        raise mihomo.CoreError("no groups to watch; set [guard].groups in local.toml")

    log_path = os.path.join(mihomo.PROXY_DIR, "core", "watchdog.log")
    broken = 0
    for group in watched:
        current = _now(core, group)
        if not current:
            _note(core, "%s: no such group" % group, True, log_path)
            broken += 1
            continue

        notice = mihomo.is_notice(current)
        ms = None if notice else _patient(core, group, settings)
        if ms is not None:
            _note(core, "%s: ok  %s  %dms" % (group, current, ms), False, log_path)
            continue

        reason = "NOTICE selected" if notice else "DEAD"
        moved = _move_to_live(core, group, current, settings)
        if moved:
            _note(
                core,
                "%s: %s  %s  ->  %s  %dms" % (group, reason, current, moved[0], moved[1]),
                True,
                log_path,
            )
        else:
            _note(core, "%s: %s  %s  and nothing else answers" % (group, reason, current), True, log_path)
            broken += 1
    return 0 if broken == 0 else 1


# --- refresh -------------------------------------------------------------------


def _read_token(settings):
    path = _path(settings["refresh"]["token_file"])
    if not path or not os.path.exists(path):
        raise mihomo.CoreError("no token file at %s; set [refresh].token_file" % path)
    key = settings["refresh"]["token_key"]
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            found = re.match(r"^\s*%s:\s*(\S+)\s*$" % re.escape(key), raw)
            if found:
                return found.group(1)
    raise mihomo.CoreError("no %s in %s" % (key, path))


def _fresh_link(settings, token):
    # The account API answers to the token alone. urllib honours the proxy variables,
    # and this call must not go through the proxy -- the account host is reachable
    # directly, and a node in between is what breaks the next step.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        settings["refresh"]["api"],
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
    )
    with opener.open(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    link = (payload.get("data") or payload).get("clash_url")
    if not isinstance(link, str) or not link.startswith("https://"):
        raise mihomo.CoreError("the account returned no clash_url")
    return link


def _download(link, settings):
    """Fetch the subscription body with the proxy explicitly bypassed.

    The provider's CDN aborts through a node (schannel: server closed abruptly), and
    a throttled fetch answers with a decoy payload rather than an error, so a body
    that is not a configuration is waited out once and never rendered.
    """
    result = subprocess.run(
        ["curl", "--silent", "--show-error", "--location", "--fail", "--noproxy", "*",
         "--max-time", "60", "--user-agent", settings["refresh"]["user_agent"], link],
        capture_output=True, text=True, encoding="utf-8", **mihomo.console_free()
    )
    if result.returncode != 0:
        raise mihomo.CoreError("could not download the subscription: %s" % (result.stderr or "").strip())
    return result.stdout.replace("\r\n", "\n")


def _looks_like_config(body):
    return bool(re.search(r"^proxies:", body, re.M) and re.search(r"^proxy-groups:", body, re.M))


def _throttle_reason(body):
    """A throttled body is base64 carrying `STATUS:<why>`; say why."""
    status = re.search(r"^STATUS:(.*)$", _maybe_base64(body), re.M)
    return status.group(1).strip() if status else (body.strip()[:80] or "empty")


def _maybe_base64(body):
    try:
        return base64.b64decode(body.strip(), validate=True).decode("utf-8", "replace")
    except Exception:
        return ""


def _split_sections(text):
    lead, sections = [], []
    current: dict[str, Any] | None = None
    for line in text.split("\n"):
        key = SECTION_KEY.match(line)
        if key:
            current = {"key": key.group(1), "lines": [line]}
            sections.append(current)
        elif current is not None:
            current["lines"].append(line)
        else:
            lead.append(line)
    return lead, sections


def _names(section):
    """Names inside a proxies or proxy-groups section, in either YAML style.

    A subscription mixes them on neighbouring lines -- `- {name: "quoted", server:
    ...}` and `- name: unquoted with spaces, server: ...` -- and an unquoted name ends
    at the comma before the next key, not at the end of the line.
    """
    names = set()
    for line in section["lines"]:
        found = re.search(r"name:\s*(\"(?:[^\"\\\\]|\\\\.)*\"|[^,}\\n]*)", line)
        if not found:
            continue
        name = found.group(1).strip().strip('"').strip()
        if name:
            names.add(name)
    return names


def _loopback_servers(section):
    found = set()
    for line in section["lines"]:
        server = re.search(r'server:\s*"?([^",}]+)"?', line)
        if server and LOOPBACK.match(server.group(1).strip()):
            found.add(server.group(1).strip())
    return sorted(found)


def _declared_mode(settings, core):
    path = _path(settings["refresh"]["mode_file"])
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            declared = handle.read().strip().lower()
        if declared:
            return declared
    return _mode(core)


def _compose(live_text, vendor_text, settings, mode):
    from_subscription = set(settings["refresh"]["from_subscription"])
    live_lead, live_sections = _split_sections(live_text)
    _, vendor_sections = _split_sections(vendor_text)
    vendor_by_key = {section["key"]: section for section in vendor_sections}

    composed = list(live_lead)
    for section in live_sections:
        if section["key"] in from_subscription:
            replacement = vendor_by_key.get(section["key"])
            if replacement is None:
                raise mihomo.CoreError("the provider sent no %s section" % section["key"])
            composed.extend(replacement["lines"])
        else:
            composed.extend(section["lines"])
    text = "\n".join(composed)

    # The mode is declared in a file this machine owns; the core's own mode can lag it
    # (a restart comes up in whatever the configuration said), so the declaration wins.
    found = re.search(r"^mode:\s*(\S+)", text, re.M)
    if found and found.group(1).lower() != mode:
        text = re.sub(r"^mode:\s*\S+$", "mode: " + mode, text, count=1, flags=re.M)
        mihomo.out("mode        file says %s, declared %s -- writing the declaration" % (found.group(1), mode))
    return text, vendor_by_key


def _validate(candidate):
    result = subprocess.run(
        [CORE_BINARY, "-t", "-f", candidate, "-d", os.path.dirname(mihomo.CORE_CONFIG_PATH)],
        capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode != 0:
        detail = ((result.stdout or "") + (result.stderr or "")).strip().splitlines()
        raise mihomo.CoreError("mihomo -t failed: %s" % (" ".join(detail[-3:]) or "no output"))


def refresh_nodes(apply=False):
    """Re-fetch the node list and keep this machine's rules exactly as they are.

    A dry run says what would change and writes only a candidate file. `apply` backs
    up, swaps, reloads, and puts the old file back if the core refuses the new one.
    """
    settings = _settings()
    _, core = _core()
    mode = _declared_mode(settings, core)

    token = _read_token(settings)
    link = _fresh_link(settings, token)
    mihomo.out("provider    %s" % urllib.parse.urlsplit(link).hostname)

    body = _download(link, settings)
    if not _looks_like_config(body):
        mihomo.out('throttled   provider said "%s"; waiting a minute before one more try' % _throttle_reason(body))
        time.sleep(60)
        link = _fresh_link(settings, token)
        body = _download(link, settings)
        if not _looks_like_config(body):
            raise mihomo.CoreError(
                'the provider kept answering "%s" -- a rate limit; try again in a few minutes'
                % _throttle_reason(body)
            )

    _, vendor_sections = _split_sections(body)
    vendor_by_key = {section["key"]: section for section in vendor_sections}
    decoys = _loopback_servers(vendor_by_key["proxies"]) if "proxies" in vendor_by_key else []
    if decoys:
        mihomo.out("refused     the provider sent nodes pointing at this machine (%s)" % ", ".join(decoys[:3]))
        mihomo.out("            that is the throttled-decoy payload, not a node list; nothing was written")
        return 1

    with open(mihomo.CORE_CONFIG_PATH, encoding="utf-8") as handle:
        live_text = handle.read()
    live_lead, live_sections = _split_sections(live_text)
    live_by_key = {section["key"]: section for section in live_sections}

    text, vendor_by_key = _compose(live_text, body, settings, mode)

    # Every target the local rules name has to survive the swap, or the reload leaves
    # them pointing at nothing.
    groups = _names(vendor_by_key["proxy-groups"])
    missing = []
    for line in live_by_key["rules"]["lines"]:
        rule = re.match(r"^\s+-\s*([A-Z][A-Z0-9-]*),(.*)$", line)
        if not rule:
            continue
        parts = rule.group(2).split(",")
        target = parts[0].strip() if rule.group(1) == "MATCH" else parts[-1].strip()
        if target and not DIRECT_OPTION.match(target) and target not in groups:
            missing.append((target, line.strip()))
    if missing:
        mihomo.out("refused     the new group list has no target for these local rules:")
        for target, line in missing:
            mihomo.out("              %s   (%s)" % (target, line))
        return 1

    before = len(_names(live_by_key["proxies"])) if "proxies" in live_by_key else 0
    after = len(_names(vendor_by_key["proxies"]))
    rule_count = sum(1 for line in live_by_key["rules"]["lines"] if re.match(r"^\s+-\s*[A-Z]", line))
    mihomo.out("nodes       %d -> %d" % (before, after))
    mihomo.out("groups      %d" % len(groups))
    mihomo.out("rules       %d kept from this machine, targets all present" % rule_count)

    with open(CANDIDATE_PATH, "w", encoding="utf-8") as handle:
        handle.write(text)
    _validate(CANDIDATE_PATH)
    mihomo.out("validate    mihomo -t passed")

    chosen = _active_group(core, settings)
    current = _now(core, chosen)
    survives = current in _names(vendor_by_key["proxies"])
    mihomo.out(
        "selection   %s  %s" % (current or "(none)", "still present" if survives else "GONE from the new list")
    )

    if not apply:
        mihomo.out("candidate   %s" % CANDIDATE_PATH)
        mihomo.out("dry run     nothing changed; re-run with apply=True to swap and reload")
        return 0

    backup = "%s.bak-%s" % (mihomo.CORE_CONFIG_PATH, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    shutil.copyfile(mihomo.CORE_CONFIG_PATH, backup)
    shutil.copyfile(CANDIDATE_PATH, mihomo.CORE_CONFIG_PATH)
    mihomo.out("backup      %s" % os.path.basename(backup))

    try:
        core.reload(mihomo.CORE_CONFIG_PATH)
        rules = (core.request("/rules") or {}).get("rules") or []
        mihomo.out("reloaded    rules=%d" % len(rules))
    except Exception as error:
        shutil.copyfile(backup, mihomo.CORE_CONFIG_PATH)
        try:
            core.reload(mihomo.CORE_CONFIG_PATH)
        except Exception:
            pass
        mihomo.out("reload failed: %s" % error)
        mihomo.out("rolled back from %s" % os.path.basename(backup))
        return 1

    if not survives:
        mihomo.out("selection   gone; the core resolved the group itself -- run triage and pick one")
    mihomo.out("done        run: triage()")
    return 0


# --- switching what the machine does -------------------------------------------


def _write_mode_file(settings, mode):
    """Declare the mode where the follow watcher reads it.

    A mode set through the API alone is undone by the next reload or restart, so the
    declaration is the half that survives.
    """
    path = _path(settings["refresh"]["mode_file"])
    if not path:
        raise mihomo.CoreError(
            "no [refresh].mode_file in local.toml; nothing would keep this mode"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(mode + "\n")


def _write_country(country):
    """Set [guard].prefer_country in the local file, leaving every other line alone."""
    if not os.path.exists(LOCAL_CONFIG_PATH):
        raise mihomo.CoreError("no local file at %s" % LOCAL_CONFIG_PATH)
    with open(LOCAL_CONFIG_PATH, encoding="utf-8") as handle:
        text = handle.read()
    line = 'prefer_country = "%s"' % country
    if re.search(r"^prefer_country\s*=.*$", text, re.M):
        text = re.sub(r"^prefer_country\s*=.*$", line, text, count=1, flags=re.M)
    elif re.search(r"^\[guard\]\s*$", text, re.M):
        text = re.sub(r"^\[guard\]\s*$", "[guard]\n" + line, text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n\n[guard]\n" + line + "\n"
    with open(LOCAL_CONFIG_PATH, "w", encoding="utf-8") as handle:
        handle.write(text)


def _write_config_mode(mode):
    """Write the mode the core starts from. Returns the value it replaced, or None."""
    with open(mihomo.CORE_CONFIG_PATH, encoding="utf-8") as handle:
        text = handle.read()
    found = re.search(r"^mode:\s*(\S+)", text, re.M)
    if found and found.group(1).lower() == mode.lower():
        return None
    text = re.sub(r"^mode:\s*\S+$", "mode: " + mode, text, count=1, flags=re.M)
    with open(mihomo.CORE_CONFIG_PATH, "w", encoding="utf-8") as handle:
        handle.write(text)
    return found.group(1) if found else "(none)"


def global_to(country=None):
    """Run everything through one live node of one country, and make it stick.

    Four things have to agree or the switch quietly comes apart: the mode file the
    follow watcher enforces, the country the watchdog keeps, the mode the core starts
    from, and the selection itself. Written one at a time, a machine ends up global in
    memory and rule on disk.
    """
    settings = _settings()
    _, core = _core()
    wanted = (country or settings["guard"].get("prefer_country") or "").strip()
    if not wanted:
        raise mihomo.CoreError(
            "no country given; pass one, or set [guard].prefer_country in local.toml"
        )

    ranked = _rank(core, "GLOBAL", settings)
    matching = _fastest_first(
        [pair for pair in ranked if _flag(pair[0]) == wanted or wanted in pair[0]]
    )
    if not matching:
        live = sorted({_flag(name) for name, _ in ranked if _flag(name)})
        raise mihomo.CoreError(
            "no live node for %s; countries that answered: %s" % (wanted, " ".join(live) or "none")
        )

    # Rank by latency, then measure the shortlist. Latency only orders the work: on
    # this machine two 3x nodes differed by sixty times, and the cheaper one was the
    # slower. Anything chosen from a name or a price is a guess.
    shortlist = matching[: int(settings["guard"]["alternatives"])]
    alive = []
    for name, _ in shortlist:
        ms = _patient(core, name, settings)
        if ms is not None:
            alive.append((name, ms))
    if not alive:
        raise mihomo.CoreError(
            "every %s node that answered the scan failed its own probe" % wanted
        )

    measured = []
    for name, ms in alive:
        rate = _throughput(core, name, settings)
        measured.append((rate, ms, name))
        mihomo.out("measure     %7d KB/s  %5dms  %s" % (rate // 1024, ms, name))
    measured.sort(key=lambda row: (-row[0], row[1]))
    pick = (measured[0][2], measured[0][1])
    picked_rate = measured[0][0]

    before = str((core.configs() or {}).get("mode") or "?")
    _write_mode_file(settings, "global")
    _write_country(wanted)
    core.set_mode("global")
    core.select("GLOBAL", pick[0])
    was = _write_config_mode("global")

    mihomo.out("country     %s" % wanted)
    mihomo.out(
        "node        %s  (%dms, %d KB/s, %dx)"
        % (pick[0], pick[1], picked_rate // 1024, _multiplier(pick[0]))
    )
    mihomo.out("mode        %s -> global   (declared in the mode file, enforced by the watcher)" % before)
    if was is not None:
        mihomo.out("config.yaml %s -> global   (a restart now comes up already global)" % was)
    mihomo.out(
        "watchdog    keep %s; a dead node is replaced by another %s one, not by whatever is fastest"
        % (wanted, wanted)
    )
    return 0


def back_to_rules():
    """Return to rule mode and drop the country pin.

    The pin is dropped with it on purpose: in rule mode the watched groups route by
    the rule set, and a country pin left behind would drag them somewhere else the
    first time one of them fails.
    """
    settings = _settings()
    _, core = _core()
    before = str((core.configs() or {}).get("mode") or "?")
    _write_mode_file(settings, "rule")
    _write_country("")
    core.set_mode("rule")
    was = _write_config_mode("Rule")
    mihomo.out("mode        %s -> rule" % before)
    if was is not None:
        mihomo.out("config.yaml %s -> Rule" % was)
    mihomo.out("watchdog    country pin cleared; groups now move to whatever is closest")
    return 0
