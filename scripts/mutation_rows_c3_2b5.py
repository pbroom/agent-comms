"""Ownership C3-2b-5's mutation rows (DESIGN_NOTES "Ownership C3-2b-5: the switch"), in steering-mutation-check.py's
style: (file key, name, the exact text, what replaces it), one row per decision. The script loads them in its main().
Every row runs only the switch's own pins (`ONLY`); the end-to-end group is too slow for a row and is not among them."""

_SWITCH = ["tests/test_supervisor_switch.py", "tests/test_supervised_launch.py"]

FILES = {"DC5": "agent_comms/dispatch.py", "SH5": "agent_comms/session_host.py", "NS5": "agent_comms/node_sessions.py",
         "SC5": "agent_comms/shimchild.py", "N5": "agent_comms/node.py", "ND5": "agent_comms/nodes.py",
         "IL5": "scripts/install-launchagents.py"}

ONLY = {"DC5": _SWITCH, "SH5": _SWITCH, "NS5": _SWITCH, "SC5": ["tests/test_supervisor_switch.py"],
        "N5": ["tests/test_supervisor_switch.py"], "ND5": ["tests/test_supervisor_switch.py"],
        "IL5": ["tests/test_supervisor_layout.py"]}

ROWS = [
    # K1: the key and the one construction point
    ('DC5', 'C3-2b-5 K1 the key is off by default', '    supervisor: bool = False', '    supervisor: bool = True'),
    ('SH5', 'C3-2b-5 K1 off builds nothing',
     '    if getattr(getattr(config, "sessions", None), "supervisor", False) is not True:\n        return None',
     '    if False:\n        return None'),
    ('NS5', 'C3-2b-5 K1 the runner is the production construction point',
     '            host_kw["supervision"] = node_supervision(config, self.log_dir)',
     '            host_kw["supervision"] = None'),
    # K2: no half states
    ('SH5', 'C3-2b-5 K2 a refused machine refuses every supervised start, never unsupervised',
     '                if self.supervision.refusal is not None:', '                if False:'),
    ('NS5', 'C3-2b-5 K2 a refused machine says so at its start',
     '        if sup is not None and sup.refusal is not None:', '        if False:'),
    ('SC5', 'C3-2b-5 K2 the readiness check judges the platform',
     '        if sys.platform != "darwin":\n            return PREFLIGHT_PLATFORM',
     '        if False:\n            return PREFLIGHT_PLATFORM'),
    ('SC5', "C3-2b-5 K2 the readiness check judges this boot's identity",
     '        if groupshim.boot_id() is None:\n            return PREFLIGHT_BOOT',
     '        if False:\n            return PREFLIGHT_BOOT'),
    ('SC5', "C3-2b-5 K2 the readiness check judges the runtime (B2)",
     '        found = shimtrust.writable_runtime(_PACKAGE_ROOT, python or sys.executable)\n        if found is not None:',
     '        found = shimtrust.writable_runtime(_PACKAGE_ROOT, python or sys.executable)\n        if False:'),
    ('SC5', 'C3-2b-5 K2 a readiness check that cannot be made refuses',
     '        return f"the supervisor\'s readiness could not be checked: {type(e).__name__}"', '        return None'),
    ('SH5', 'C3-2b-5 K2 the known checkouts are checked for diagnostics',
     '    diagnostics = tuple(shimlaunch.checkout_diagnostics(known)) if refusal is None else ()',
     '    diagnostics = ()'),
    # K4: status
    ('N5', 'C3-2b-5 K4 the hello carries the capability only with the key on',
     '        if sup is not None and not self._supervisor_refused:', '        if False:'),
    ('N5', "C3-2b-5 K4 an older hub's 422 drops the capability first",
     'optional = [k for k in ("supervisor", "held_launches", "usage", "homes") if k in body]',
     'optional = [k for k in ("held_launches", "usage", "homes") if k in body]'),
    ('ND5', 'C3-2b-5 K4 the hub drops a malformed capability',
     '    if not isinstance(value, dict) or value.get("on") is not True or not set(value) <= {"on", "refused"}:',
     '    if not isinstance(value, dict):'),
    ('ND5', 'C3-2b-5 K4 the hub keeps the capability only when given',
     '    if supervisor is not None:\n        info["supervisor"] = supervisor',
     '    if True:\n        info["supervisor"] = supervisor'),
    ('ND5', 'C3-2b-5 K4 a session is labelled supervised only for a live process on an unrefused node',
     '    if "refused" not in sup and r.get("pid") is not None and r.get("state") not in (None, "ended"):',
     '    if True:'),
    ('NS5', "C3-2b-5 K4 a supervised session reports its CLI's pid",
     '        if pid is None and getattr(s, "supervised", False):', '        if False:'),
    # K6: the layout
    ('IL5', 'C3-2b-5 K6 the installer extracts the snapshot under umask 022',
     '            old_umask = os.umask(0o022)', '            old_umask = os.umask(os.umask(0))'),
]
