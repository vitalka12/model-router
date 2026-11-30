"""Trusted Windows lab bootstrap using pre-authorized primary tokens."""

from dataclasses import dataclass
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import uuid4

ROLES = ("controller", "owner", "executor", "model")
PIN_ACCESS = 0x00101000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
_TRUSTED_WRITERS = {"S-1-5-18", "S-1-5-32-544"}
_WRITE_MASK = 0x500D0156  # generic write/all, delete, write DAC/owner, file writes/delete-child
_BOOTSTRAP = (
    "import os,runpy,sys; root=sys.argv.pop(1); "
    "dll=os.add_dll_directory(root+'/deps/pywin32_system32'); "
    "sys.path[:0]=[root+'/app',root+'/deps',root+'/deps/win32',root+'/deps/win32/lib']; "
    "runpy.run_module('src.trusted_role',run_name='__main__')"
)


def regular_path(path, *, directory=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.anchor.startswith(chr(92) * 2):
        raise ValueError("Path must be absolute and canonical")
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Reparse points are not allowed")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Expected directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Expected ordinary unlinked file")
    return path


def lab_root(path, *, require_marker=True):
    root = regular_path(path, directory=True)
    match = re.fullmatch(r"MODEL-ROUTER-ISO-([0-9a-f]{32})", root.name)
    if not match:
        raise ValueError("Invalid isolated lab directory")
    if require_marker:
        marker = regular_path(root / "lab-id")
        if marker.stat().st_size != 32 or marker.read_text(encoding="ascii") != match[1]:
            raise ValueError("Invalid isolated lab marker")
    return root


def verify_release(root, manifest, *, acl_check=None):
    """Compare every runtime file to an independently approved digest map."""
    root = regular_path(root, directory=True)
    if type(manifest) is not dict or not manifest:
        raise ValueError("Missing release manifest")
    seen = set()
    if acl_check:
        acl_check(root)
    for folder, directories, files in os.walk(root, followlinks=False):
        folder = Path(folder)
        for item in directories:
            directory = regular_path(folder / item, directory=True)
            if acl_check:
                acl_check(directory)
        for item in files:
            path = regular_path(folder / item)
            name = path.relative_to(root).as_posix()
            digest = manifest.get(name)
            if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("Unapproved release file")
            if acl_check:
                acl_check(path)
            with path.open("rb") as f:
                if file_digest(f, "sha256").hexdigest() != digest:
                    raise ValueError("Release file digest mismatch")
            seen.add(name)
    if seen != set(manifest):
        raise ValueError("Release file missing")
    necessary = {"python/python.exe", "python/python312.dll", "python/python312.zip",
                 "app/src/trusted_role.py", "app/config/config.yaml"}
    if not necessary <= seen or any(not (root / p).is_dir()
                                     for p in ("app", "deps", "python", "deps/pywin32_system32")):
        raise ValueError("Incomplete isolated runtime")
    pth = root / "python/python312._pth"
    if pth.is_file():
        if pth.stat().st_size > 256:
            raise ValueError("Invalid interpreter path configuration")
        paths = {line.strip() for line in pth.read_text(encoding="ascii").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")}
        if not paths <= {"python312.zip", "."}:
            raise ValueError("Interpreter path escapes release")
    if "python/pyvenv.cfg" in seen or "pyvenv.cfg" in seen:
        raise ValueError("External interpreter environments are forbidden")
    return root


def protected_acl(path, *, readers=None):
    """Fail closed for broad write grants or unexpected ticket readers."""
    import win32security as security

    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION,
    )
    if security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) not in _TRUSTED_WRITERS:
        raise PermissionError("Protected path has an untrusted owner")
    dacl = descriptor.GetSecurityDescriptorDacl()
    if dacl is None:
        raise PermissionError("Unrestricted protected path")
    for index in range(dacl.GetAceCount()):
        ace = dacl.GetAce(index)
        kind = ace[0][0]
        if kind == 1:  # ACCESS_DENIED_ACE_TYPE
            continue
        if kind != 0:
            raise PermissionError("Unsupported ACL entry")
        sid = security.ConvertSidToStringSid(ace[2])
        if sid in _TRUSTED_WRITERS:
            continue
        if ace[1] & _WRITE_MASK or (readers is not None and sid not in readers):
            raise PermissionError("Unexpected rights on protected path")


def _sid(token):
    import win32security as security
    return security.ConvertSidToStringSid(security.GetTokenInformation(token, security.TokenUser)[0])


def validate_tokens(tokens, expected_sids):
    import win32security as security

    if set(tokens) != set(ROLES) or set(expected_sids) != set(ROLES) or len(set(expected_sids.values())) != 4:
        raise PermissionError("Four distinct role SIDs required")
    privileged = {security.LookupPrivilegeValue(None, name) for name in (
        "SeDebugPrivilege", "SeTcbPrivilege", "SeBackupPrivilege", "SeRestorePrivilege",
        "SeTakeOwnershipPrivilege", "SeAssignPrimaryTokenPrivilege",
    )}
    for role in ROLES:
        token = tokens[role]
        groups = {security.ConvertSidToStringSid(sid) for sid, _ in
                  security.GetTokenInformation(token, security.TokenGroups)}
        if (_sid(token) != expected_sids[role] or _sid(token) in _TRUSTED_WRITERS
                or "S-1-5-32-544" in groups
                or any(luid in privileged for luid, _ in security.GetTokenInformation(token, security.TokenPrivileges))
                or security.GetTokenInformation(token, security.TokenType) != security.TokenPrimary
                or security.GetTokenInformation(token, security.TokenElevation)):
            raise PermissionError("Invalid role token")


def duplicate_controller_pin(controller, child):
    """Transfer just a query/wait handle into the specified child, never inherit it."""
    import win32api

    remote = win32api.DuplicateHandle(win32api.GetCurrentProcess(), controller, child, PIN_ACCESS, False, 0)
    return remote.Detach()  # numeric handle belongs to the destination handle table


def clean_environment(system_directory, python_directory):
    system = regular_path(system_directory, directory=True)
    python = regular_path(python_directory, directory=True)
    return {"SystemRoot": str(system.parent), "WINDIR": str(system.parent),
            "PATH": os.pathsep.join((str(system), str(python)))}


def take_ticket(path, role):
    import win32api
    import win32con
    import win32security
    import win32process

    path = regular_path(path)
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = _sid(token)
    finally:
        token.Close()
    protected_acl(path.parent, readers={sid})
    protected_acl(path, readers={sid})
    with path.open("rb") as f:
        data = f.read(32769)
    if len(data) > 32768:
        raise PermissionError("Oversized launch ticket")
    ticket = json.loads(data)
    expected = {"role", "sid", "pid", "issued", "options", "pin", "controller_pid"}
    if (type(ticket) is not dict or set(ticket) != expected or ticket["role"] != role or ticket["sid"] != sid
            or type(ticket["pid"]) is not int or ticket["pid"] != os.getpid()
            or type(ticket["issued"]) is not int or abs(time.time() - ticket["issued"]) > 120):
        raise PermissionError("Launch ticket does not match this process")
    if role in {"owner", "executor"}:
        if type(ticket["pin"]) is not int or win32process.GetProcessId(ticket["pin"]) != ticket["controller_pid"]:
            raise PermissionError("Controller process pin unavailable")
    elif ticket["pin"] is not None or ticket["controller_pid"] is not None:
        raise PermissionError("Unexpected controller pin")
    return ticket


@dataclass
class LaunchedRole:
    process: object
    thread: object
    pid: int
    ticket: Path
    job: object

    def stop(self, timeout_ms=3000):
        import win32event
        import win32process

        if self.process is not None:
            if self.job is not None:
                self.job.Close()  # Also stop children, including spawned MCP STDIO.
                self.job = None
            else:
                if win32event.WaitForSingleObject(self.process, 0) == win32event.WAIT_TIMEOUT:
                    win32process.TerminateProcess(self.process, 1)
            if win32event.WaitForSingleObject(self.process, timeout_ms) != win32event.WAIT_OBJECT_0:
                raise TimeoutError("Role process did not terminate")
            self.thread.Close()
            self.process.Close()
            self.process = None
        self.ticket.unlink(missing_ok=True)


def _issue_ticket(path, sid, document):
    import pywintypes
    import win32file
    import win32security

    sid = win32security.ConvertSidToStringSid(win32security.ConvertStringSidToSid(sid))
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GR;;;{sid})", win32security.SDDL_REVISION_1
    )
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    data = json.dumps(document, allow_nan=False).encode("utf-8")
    if len(data) > 32768:
        raise ValueError("Launch ticket exceeds limit")
    handle = win32file.CreateFile(str(path), 0x40000000, 0, attributes, 1, 0x80, None)
    try:
        code, written = win32file.WriteFile(handle, data)
        if code or written != len(data):
            raise OSError("Incomplete launch ticket")
        win32file.FlushFileBuffers(handle)
    finally:
        handle.Close()


def launch_role(role, token, sid, release, ticket_directory, options, system_directory, *, controller=None):
    """Create a suspended process, assign its own pin, issue its ticket, then resume."""
    import win32job
    import win32process

    if role not in ROLES or ((controller is not None) != (role in {"owner", "executor"})):
        raise ValueError("Invalid role launch")
    if _sid(token) != sid:
        raise PermissionError("Role SID mismatch")
    ticket_directory = regular_path(ticket_directory, directory=True)
    protected_acl(ticket_directory, readers={sid})
    ticket = ticket_directory / (uuid4().hex + ".json")
    interpreter = release / "python" / "python.exe"
    args = [str(interpreter), "-I", "-S", "-B", "-X", "utf8", "-c", _BOOTSTRAP,
            str(release), role, str(ticket)]
    process, thread, pid, _ = win32process.CreateProcessAsUser(
        token, str(interpreter), subprocess.list2cmdline(args), None, None, False,
        0x00000404,  # CREATE_UNICODE_ENVIRONMENT | CREATE_SUSPENDED
        clean_environment(system_directory, release / "python"),
        str(release / "app"), win32process.STARTUPINFO(),
    )
    result = LaunchedRole(process, thread, pid, ticket, None)
    try:
        job = win32job.CreateJobObject(None, "")
        try:
            limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
            win32job.AssignProcessToJobObject(job, process)
        except BaseException:
            job.Close()
            raise
        result.job = job
        document = dict(role=role, sid=sid, pid=pid, issued=int(time.time()), options=options,
                        controller_pid=controller.pid if controller else None,
                        pin=duplicate_controller_pin(controller.process, process) if controller else None)
        _issue_ticket(ticket, sid, document)
        protected_acl(ticket, readers={sid})
        win32process.ResumeThread(thread)
        return result
    except BaseException:
        result.stop()
        raise


class LabRun:
    def __init__(self):
        self.processes = {}

    def start(self, lab, tokens, sids, manifests, fixture, *, financial_policy=None, free_scope=False):
        import win32api
        import win32event

        if self.processes:
            raise RuntimeError("Lab is already running")
        validate_tokens(tokens, sids)
        import winreg
        for sid in sids.values():
            try:
                with winreg.OpenKey(winreg.HKEY_USERS, sid):
                    pass
            except OSError as error:
                raise PermissionError("A role profile has not been loaded") from error
        system_directory = win32api.GetSystemDirectory()
        lab = lab_root(lab)
        protected_acl(lab)
        protected_acl(lab / "lab-id")
        runtime = verify_release(lab / "runtime", manifests["runtime"], acl_check=protected_acl)
        model_runtime = verify_release(lab / "model-runtime", manifests["model-runtime"], acl_check=protected_acl)
        from router_mcp.config import RouterConfig
        for release in (runtime, model_runtime):
            config = RouterConfig.load(str(release / "app/config/config.yaml"))
            if (config.paid_requests_allowed or not config.required_for_paid or config.panel_host != "127.0.0.1"
                    or config.panel_port != 8765 or config.daily_limit_kopecks != 110000
                    or config.key_storage != "dpapi" or config.unknown_cost_allowed
                    or config.unverified_models_allowed or config.providers or config.models):
                raise PermissionError("Only synthetic offline configuration is supported")
        from src.finance import FinanceController
        FinanceController(financial_policy=financial_policy)
        run_id = uuid4().hex
        owner_pipe = "model-router-owner-" + run_id
        executor_pipe = "model-router-controller-" + run_id
        readiness = lab / "finance" / (run_id + ".ready")
        from src.ipc_protocol import decode_message, encode_message
        if type(free_scope) is not bool or (free_scope and financial_policy is None):
            raise ValueError("Free launch requires trusted financial policy")
        command = "free_prepare" if free_scope else "prepare"
        approved = decode_message(encode_message(command, fixture))["payload"]
        if free_scope:
            from src.ipc_protocol import validate_message_id
            if not approved["request_id"].startswith("free-"):
                raise ValueError("Invalid free operation")
            scope = validate_message_id(approved["request_id"][5:])
        else:
            scope = approved["approval_id"]
        options = {
            "controller": {"owner_pipe": owner_pipe, "executor_pipe": executor_pipe,
                           "owner_sid": sids["owner"], "executor_sid": sids["executor"],
                           "db": str(lab / "finance/router.sqlite"), "ready": str(readiness),
                           "approval": scope, "financial_policy": financial_policy, "free_scope": free_scope},
            "owner": {"pipe": owner_pipe, "password_path": str(lab / "launch-owner/owner.hash")},
            "executor": {"pipe": executor_pipe, "vault": str(lab / "vault"), "fixture": approved, "free_scope": free_scope},
            "model": {"db": str(lab / "model-data/router.sqlite"),
                      "result": str(lab / "model-data" / (run_id + ".json"))},
        }
        # Check all pre-existing paths before starting any process.
        for name in ("finance/router.sqlite", "launch-owner/owner.hash", "model-data/router.sqlite"):
            regular_path(lab / name)
        regular_path(lab / "vault", directory=True)
        protected_acl(lab / "launch-owner/owner.hash", readers={sids["owner"]})
        for role in ROLES:
            protected_acl(regular_path(lab / ("launch-" + role), directory=True), readers={sids[role]})

        try:
            for role in ROLES:
                controller = self.processes.get("controller") if role in {"owner", "executor"} else None
                child = launch_role(role, tokens[role], sids[role], model_runtime if role == "model" else runtime,
                                    lab / ("launch-" + role), options[role], system_directory, controller=controller)
                self.processes[role] = child
                if role == "controller":
                    end = time.monotonic() + 10
                    while not readiness.is_file():
                        if time.monotonic() >= end or win32event.WaitForSingleObject(child.process, 0) != win32event.WAIT_TIMEOUT:
                            raise TimeoutError("Controller readiness not confirmed")
                        time.sleep(0.05)
                    if regular_path(readiness).read_text(encoding="ascii") != "ready":
                        raise PermissionError("Invalid readiness marker")
        except BaseException:
            self.stop()
            raise
        return dict(self.processes)

    def stop(self):
        # No automatic restart or resend. Reconcile only after all old workers stop.
        first_failure = None
        for role in ("model", "owner", "executor", "controller"):
            if role in self.processes:
                try:
                    self.processes[role].stop()
                    del self.processes[role]
                except Exception as error:
                    if first_failure is None:
                        first_failure = error
        if first_failure is not None:
            raise RuntimeError("One or more role processes could not be cleaned up") from first_failure
