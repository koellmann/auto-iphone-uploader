"""Pin this PC's time zone to New York so slot tests read the same on every machine.

Tests that need another zone patch video_drop.timezones.pc_zone_name themselves.
"""

import atexit
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

# Before any app module is imported: the suite never reads the owner's real .env (it holds the
# phone passcode). Tests that need .env values set them in the process environment.
os.environ["VIDEO_DROP_ENV_FILE"] = str(Path(tempfile.gettempdir()) / "video-drop-tests-no.env")
TEST_STATE = tempfile.mkdtemp(prefix="video-drop-tests-state-")
os.environ["VIDEO_DROP_STATE"] = TEST_STATE
atexit.register(shutil.rmtree, TEST_STATE, ignore_errors=True)

TESTS = Path(__file__).resolve().parent
# pytest would create this in a fresh checkout after the write guard below is on, and be refused.
(TESTS.parent / ".pytest_cache").mkdir(exist_ok=True)
WRITABLE = tuple(os.path.normcase(os.path.realpath(folder)) + os.sep
                 for folder in (tempfile.gettempdir(), TESTS.parent / ".pytest_cache"))
MEDIA_PROGRAMS = {"ffmpeg", "ffprobe", "git"}
TEST_PROGRAMS = {"python", "pythonw", "powershell"}  # only when the test file itself starts them
CHANGING_CALLS = re.compile(
    r"CM_(Disable|Enable|Request|Reenumerate|Set|Query_And_Remove|Uninstall)|SetupDi|ShellExecute|WinExec|"
    r"(Create|Terminate|Suspend)Process|OpenSCManager|(Control|Start|Change|Delete)Service|Power(Write|Set)|"
    r"Reg(Set|Delete|Create)|DeviceIoControl|SendInput|keybd_event|SetThreadExecutionState")
MEMORY_DATABASES = ("", ":memory:")
live_calls: list[str] = []


class LiveCall(BaseException):
    """A test reached for the real phone, PC or state folder. Not an Exception: app code must not swallow it."""


def refuse(what: str):
    live_calls.append(what)
    raise LiveCall(f"a test may not {what}: mock it")


def _program(command) -> str:
    command = command if isinstance(command, str) else os.fsdecode(command[0]) if command else ""
    first = command[1:].split('"')[0] if command.startswith('"') else command.split(" ")[0]
    return re.split(r"[\\/]", first)[-1].lower().removesuffix(".exe")


def _started_by_a_test() -> bool:
    frame = sys._getframe(1)
    while frame and os.path.basename(frame.f_code.co_filename) in ("conftest.py", "subprocess.py"):
        frame = frame.f_back
    return bool(frame) and Path(frame.f_code.co_filename).resolve().parent == TESTS


def _check_process(command) -> None:
    program = _program(command)
    if program in MEDIA_PROGRAMS or program in TEST_PROGRAMS and _started_by_a_test():
        return
    refuse(f"start {program or 'a program'}")


def _check_address(address) -> None:
    """Loopback servers a test opens itself get a port from the system's own range; every live port is outside it.
    Port 1 is the tests' address where nothing listens."""
    if isinstance(address, tuple) and not (
            address[0] in ("127.0.0.1", "::1", "localhost")
            and (address[1] == 1 or address[1] >= 32768 and address[1] != 49151)):
        refuse(f"reach {address[0]}:{address[1]}")


def _check_write(path, dir_fd: int = -1) -> None:
    if isinstance(path, int) or path is None:
        return
    if dir_fd >= 0:  # Linux: shutil.rmtree names each file relative to an open folder
        path = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), os.fsdecode(path))
    text = os.path.normcase(os.path.realpath(os.fsdecode(path).removeprefix("\\\\?\\")))
    if text.startswith(WRITABLE) or "__pycache__" in text or re.split(r"[\\/]", text)[-1] in ("nul", "null") or \
            text + os.sep in WRITABLE or "\\$extend\\$deleted\\" in text:  # Windows: a file another test run is deleting
        return
    refuse(f"write {text}")


def _watch_live_calls(event: str, args: tuple) -> None:
    if event == "open":
        path, mode, flags = args
        if (mode and set(mode) & set("wax+")) or (
                not mode and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
            _check_write(path)
    elif event == "sqlite3.connect":
        database = os.fsdecode(args[0])
        if database not in MEMORY_DATABASES and "mode=ro" not in database and "mode=memory" not in database:
            _check_write(re.sub(r"^file:/*(?=[A-Za-z]:|/)", "", database).split("?")[0])
    elif event in ("os.remove", "os.mkdir", "os.rmdir"):
        _check_write(args[0], args[-1])
    elif event in ("os.truncate", "shutil.rmtree"):
        _check_write(args[0])
    elif event in ("os.rename", "shutil.move"):
        _check_write(args[0])
        _check_write(args[1])
    elif event in ("os.link", "os.symlink", "shutil.copyfile", "shutil.copytree"):
        _check_write(args[1])
    elif event in ("socket.connect", "socket.sendto"):
        _check_address(args[1])
    elif event == "socket.bind":
        if isinstance(args[1], tuple) and args[1][1] in (4748, 8100, 9100, 27015, 28100):
            refuse(f"open port {args[1][1]}")
    elif event == "subprocess.Popen":
        _check_process(args[1])
    elif event == "_winapi.CreateProcess":
        # Python garbles the command line in this event; subprocess already reported it properly.
        if os.path.basename(sys._getframe(1).f_code.co_filename) != "subprocess.py":
            refuse("start a program")
    elif event in ("os.posix_spawn", "os.kill") and \
            os.path.basename(sys._getframe(1).f_code.co_filename) == "subprocess.py":
        return  # subprocess starting or ending its own child, whose start was checked above
    elif event in ("os.system", "os.startfile", "os.startfile/2", "os.exec", "os.spawn", "os.posix_spawn"):
        refuse(f"start {args[0]}")
    elif event == "os.kill":
        refuse(f"end process {args[0]}")
    elif event in ("winreg.CreateKey", "winreg.SetValue", "winreg.DeleteKey", "winreg.DeleteValue",
                   "winreg.LoadKey", "winreg.SaveKey"):
        refuse("change the Windows registry")
    elif event == "ctypes.dlsym" and isinstance(args[1], str) and CHANGING_CALLS.match(args[1]):
        refuse(f"call {args[1]}")


# An audit hook, not a mock: it also sees threads, code that kept its own reference to a function, and a
# test that undoes its monkeypatches. It stays for the life of this test process.
sys.addaudithook(_watch_live_calls)

if sys.platform == "win32":  # asyncio connects through Windows directly, which raises no audit event
    import asyncio

    _proactor_connect = asyncio.IocpProactor.connect

    def _checked_connect(self, conn, address):
        _check_address(address)
        return _proactor_connect(self, conn, address)

    asyncio.IocpProactor.connect = _checked_connect

import pytest  # noqa: E402

from video_drop import timezones  # noqa: E402


@pytest.fixture(autouse=True)
def pc_in_new_york(monkeypatch):
    monkeypatch.setattr(timezones, "pc_zone_name", lambda: "America/New_York")


@pytest.fixture(autouse=True)
def phone_link_ready(monkeypatch):
    """No test waits on (or probes) the real phone link: the supervisor reports ready.

    Tests of the waiting itself put server.wait_for_link back (see test_release_run_routes).
    """
    from video_drop import server

    monkeypatch.setattr(server, "wait_for_link",
                        lambda on_wait=None, timeout=0.0: {"state": "ready", "message": "Phone link ready"})


@pytest.fixture(autouse=True)
def timings_off_the_real_state(monkeypatch, tmp_path):
    """Flow tests mark steps; those marks belong in a temp file, never in .state/run-timings.jsonl."""
    from scripts import phone_youtube

    monkeypatch.setattr(phone_youtube, "TIMINGS", tmp_path / "run-timings.jsonl")


@pytest.fixture(autouse=True)
def no_usb_copy(monkeypatch):
    """No test asks the real phone whether its driver shares files: the cloud route is used.

    tests/test_usb_copy.py drives the USB copy itself with a fake go-ios.
    """
    from video_drop import usb_copy

    monkeypatch.setattr(usb_copy, "driver", lambda: None)


@pytest.fixture(autouse=True)
def no_pause_between_space_reads(monkeypatch):
    """A test that makes the free-space read fail does not sit through the real retries' pauses."""
    from video_drop import server

    monkeypatch.setattr(server, "SPACE_READ_PAUSE", 0.0)


@pytest.fixture(autouse=True)
def own_state_folder(monkeypatch, tmp_path_factory):
    """Each test has its own state folder: upload notes, busy windows and link requests stay in it."""
    from video_drop import server

    state = tmp_path_factory.mktemp("state")
    monkeypatch.setenv("VIDEO_DROP_STATE", str(state))
    monkeypatch.setattr(server, "STATE", state)


@pytest.fixture(autouse=True)
def no_repair_on_a_real_phone(request, monkeypatch):
    """A flow that fails in a test starts over without quitting apps, healing the link, waiting for
    an idle phone or photographing one that happens to be connected."""
    from scripts import phone_receipts, phone_youtube
    from video_drop import phone_owner, repair, youtube_nav
    from video_drop.phone import capture

    def no_picture():
        raise capture.CaptureError("no phone in a test")

    if request.path.name != "test_phone_driver_capture.py":  # it tests these two themselves, on stubs
        monkeypatch.setattr(capture, "_go_ios_dead_until", 0.0)
        monkeypatch.setattr(capture, "_go_ios_screenshot", no_picture)
        monkeypatch.setattr(capture, "_wda_screenshot", lambda: None)
    monkeypatch.setattr(phone_receipts, "release_frozen_app", lambda ios: False)
    monkeypatch.setattr(phone_youtube, "recover_link", lambda: True)
    monkeypatch.setattr(repair, "quit_apps", lambda bundles: None)
    monkeypatch.setattr(repair, "close_floating_video", lambda: None)
    monkeypatch.setattr(repair, "keep_evidence", lambda exc, **_: None)
    monkeypatch.setattr(youtube_nav, "exit_by_icon", lambda phone: False)
    monkeypatch.setattr(phone_owner, "taken", lambda: False)
    monkeypatch.setattr(phone_owner.IdleWatch, "free", lambda self: True)
    monkeypatch.setattr(phone_owner, "ensure", lambda: None)
    monkeypatch.setattr(phone_owner, "wait_until_free", lambda timeout=0.0: True)


@pytest.fixture(autouse=True)
def hands_off_the_live_phone_link():
    """A live call fails its test even when a thread made it or the code under test swallowed the error."""
    live_calls.clear()
    yield
    if live_calls:
        pytest.fail("this test tried to " + "; ".join(live_calls))
